"""Read-only preflight for a local replay or a handoff, using the last fetched Git refs."""

from __future__ import annotations

import re
import shlex
import sys
import tarfile
import tempfile
from pathlib import Path

from kx.kaggle import data
from kx.ledger import blobs, refs
from kx.ledger.config import KxError
from kx.ledger.gitlog import GitLog
from kx.ledger.records import compact
from kx.ledger.store import loads
from kx.runs import inputs, snapshot


def _command(row, recipe):
    try:
        cmd = loads(row["command"])
    except ValueError:
        cmd = None
    if not isinstance(cmd, list) or not cmd or not all(isinstance(s, str) and "\0" not in s for s in cmd) or not cmd[0]:
        raise KxError("no recorded argument list", fix="run the original command with kx exec")
    # kx.run records sys.argv. Stdin, notebooks and Python -c do not contain the source.
    if recipe.get("launch") == "python" or (not recipe and cmd[0].endswith(".py")):
        if not cmd[0].endswith(".py") or Path(cmd[0]).is_absolute():
            raise KxError("no portable Python script recorded", fix="use kx exec -- python path/to/train.py")
        cmd.insert(0, "python")
    if cmd[0] == sys.executable or re.fullmatch(r"/.*/bin/python(?:3(?:\.\d+)?)?", cmd[0]):
        cmd[0] = "python"
    return cmd


def _validate(recipe):
    if (not isinstance(recipe, dict) or recipe.get("version") != 1
            or recipe.get("launch") not in ("exec", "python")
            or not isinstance(recipe.get("inputs"), list) or not isinstance(recipe.get("code"), list)
            or not isinstance(recipe.get("cwd"), str)
            or recipe.get("data") is not None and not isinstance(recipe["data"], str)):
        raise KxError("unknown or invalid replay metadata", fix="check the kx version and original run")
    if recipe["cwd"] != ".":
        blobs.relative(recipe["cwd"])
    names = [entry.get("path") for entry in recipe["code"] if isinstance(entry, dict)]
    if names not in ([], [snapshot.PATCH], [snapshot.PATCH, snapshot.ARCHIVE]):
        raise KxError("invalid probe file list")
    for item in recipe["inputs"] + recipe["code"]:
        if (not isinstance(item, dict) or not isinstance(item.get("sha256"), str)
                or not blobs.HEX.fullmatch(item["sha256"]) or type(item.get("size")) is not int or item["size"] < 0):
            raise KxError("invalid input digest or size")
        blobs.relative(item.get("path"))
        if "uid" in item and (not isinstance(item["uid"], str) or not re.fullmatch("[A-Za-z0-9_-]{1,128}", item["uid"])
                              or not isinstance(item.get("run"), str) or not refs.REF.fullmatch(item["run"])
                              or not isinstance(item.get("aliases"), list) or not item["aliases"]
                              or not all(isinstance(s, str) for s in item["aliases"])):
            raise KxError("invalid run input identity")


def _git(st, row, add):
    sha, log = row["git_sha"], GitLog(st)
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        add("commit", "blocked", "no valid Git commit recorded", "check the original workspace")
    elif log.git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
        add("commit", "blocked", f"{sha[:12]} is missing here", f"git fetch {log.remote} after publishing the code")
    else:
        matches = log.git("for-each-ref", "--contains", sha, "--format=%(refname:short)", f"refs/remotes/{log.remote}/")
        branches = [s for s in matches.stdout.decode(errors="replace").splitlines() if s != f"{log.remote}/kx/log"]
        if branches:
            add("commit", "ok", f"{sha[:12]} on {branches[0]} (last fetched)")
        else:
            add("commit", "local", f"{sha[:12]} is absent from fetched {log.remote} branches",
                f"push the branch containing {sha[:12]} to {log.remote}, then git fetch {log.remote}")
    key = compact([row["uid"]])
    base = st.one("SELECT value FROM kx_base WHERE entity='runs' AND key=?", (key,))
    published = loads(base[0]) if base else {}
    if st.one("SELECT 1 FROM kx_conflicts WHERE entity='runs' AND key=?", (key,)):
        add("ledger", "local", "unresolved conflict", "kx history conflicts")
    elif published and all(published.get(k) == row[k] for k in
                           ("git_sha", "patch", "env", "command", "config", "seed", "status")):
        add("ledger", "ok", "run published to kx/log")
    else:
        add("ledger", "local", "run has unpublished changes", "kx push")


def _patch_applies(st, row):
    """Check against the recorded tree. The user's current branch and staging area can differ completely."""
    patch = blobs.safe(st.run_dir(row["id"]), snapshot.PATCH)
    if not patch.stat().st_size:
        return
    log = GitLog(st)
    with tempfile.TemporaryDirectory(prefix="kx-check-") as tmp:
        index = Path(tmp) / "index"
        log.git("read-tree", row["git_sha"], index=index)
        log.git("apply", "--cached", "--check", "--whitespace=nowarn", str(patch), index=index)


def _files(st, ref, items, add, downloads, *, code=False):
    """Report one repair per group. Pin only the recorded paths even if the directory has grown."""
    if ref == "data":
        owner, root, permanent = "data", data.data_dir(st.comp), "data"
    else:
        row = st.get_run(ref)
        owner, root, permanent = row["uid"], st.run_dir(ref), refs.portable("runs", row)
    groups = {}
    for item in items:
        path = item["path"]
        local, shared, pin = blobs.recorded_file(st, owner, root, item)
        published = shared and shared["sha256"] == item.get("sha256", shared["sha256"])
        if local.exists():
            if "sha256" in item:
                inputs.verify(local, item)
            elif shared:
                blobs._check(local, shared["sha256"], shared["size"])
            if published:
                status = "ok"
            elif pin and pin[0] == item.get("sha256", pin[0]):
                status = "pending"
            elif shared or pin:
                status = "changed"
            else:
                status = "local"
        elif published and not pin:
            path = shared["path"]
            downloads.append({"ref": ref, "path": path})
            status = "fetch"
        else:
            status = "blocked"
        groups.setdefault(status, []).append(path)

    for status, paths in groups.items():
        fix = None
        if status == "ok":
            message = "verified here and published"
        elif status == "pending":
            status, message, fix = "local", "pinned for publication", "kx push"
        elif status == "changed":
            status, message = "local", "recorded bytes here, different version pinned"
            fix = "review both versions before sharing the original file"
        elif status == "local":
            message = "available here only"
            fix = shlex.join(["kx", "pin", "--", permanent, *paths]) + " && kx push"
        elif status == "fetch":
            message = "published, missing here"
            fix = shlex.join(["kx", "fetch", "--", permanent, *paths])
        else:
            message = "original file missing"
            fix = "restore the original files or pin them on the machine that has them"
        add("probe files" if code else permanent, status, f"{', '.join(paths)} · {message}", fix)
    return not ({"fetch", "blocked"} & groups.keys())


def check(st, ref):
    """Report separate local, fetchable and published states. This never runs project code or contacts storage."""
    row = st.get_run(st.resolve(ref))
    permanent = refs.portable("runs", row)
    rows, downloads = [], []

    def add(name, state, detail, fix=None):
        rows.append({"name": name, "state": state, "detail": detail, "fix": fix})

    env = loads(row["env"]) or {}
    if not isinstance(env, dict):
        raise KxError("invalid run environment")
    recipe = env.get("replay")
    legacy = recipe is None
    if legacy:
        recipe = {}
        add("capture", "warning", "legacy run, assuming repo root and no declared inputs")
    else:
        _validate(recipe)
    if row["status"] == "running":
        add("run", "blocked", "run still in progress", f"kx wait {permanent}")
    _git(st, row, add)
    cmd = None
    try:
        cmd = _command(row, recipe)
        add("command", "ok", shlex.join(cmd))
    except KxError as e:
        add("command", "blocked", str(e), e.fix)
    code, names = recipe.get("code", []), []
    if row["git_dirty"] or row["patch"] or code:
        run_dir = st.run_dir(row["id"])
        if legacy:
            code = [{"path": snapshot.PATCH}]
            if (run_dir / snapshot.ARCHIVE).exists() or st.one(
                    "SELECT 1 FROM kx_files WHERE owner=? AND path=?", (row["uid"], snapshot.ARCHIVE)):
                code.append({"path": snapshot.ARCHIVE})
        if not row["patch"] or not code or not row["git_dirty"]:
            add("patch", "blocked", "incomplete probe identity", "inspect the original run")
        else:
            try:
                if _files(st, row["id"], code, add, downloads, code=True):
                    names = snapshot.inspect(run_dir, row["patch"])
                    if not any(c["name"] == "commit" and c["state"] == "blocked" for c in rows):
                        _patch_applies(st, row)
                    add("patch", "ok", f"{row['patch']} · {len(names)} untracked files")
            except (KxError, OSError, tarfile.TarError, EOFError) as e:
                add("patch", "blocked", str(e), "restore the original probe files")
    if recipe.get("data"):
        files = data.manifest(st.comp)["files"]
        if not files or data.version_of(files) != recipe["data"]:
            add("data", "blocked", f"needs {recipe['data']}", "restore the matching Kaggle data version")
        elif any(not (f := data.data_dir(st.comp) / path).is_file()
                 or isinstance(meta.get("size"), int) and f.stat().st_size != meta["size"]
                 for path, meta in files.items()):
            add("data", "blocked", "missing or truncated Kaggle files", "restore the original data files with kx data")
        else:
            add("data", "ok", recipe["data"] + " (Kaggle manifest and sizes)")
    for item in recipe.get("inputs", []):
        try:
            _files(st, inputs.local_ref(st, item), [item], add, downloads)
        except (KxError, OSError) as e:
            add(item["path"], "blocked", str(e), getattr(e, "fix", None))
    lock = env.get("uv_lock")
    runtime = env["runtime"] if isinstance(env.get("runtime"), dict) else env
    if lock:
        add("environment", "ok", f"uv.lock {lock} · recorded Python {runtime.get('python', '?')}")
    else:
        add("environment", "warning", "no uv.lock recorded, dependencies may differ")
    states = {c["state"] for c in rows}
    return {"run": row["id"], "permanent": permanent, "kind": row["kind"], "git_sha": row["git_sha"],
            "patch": row["patch"], "cwd": recipe.get("cwd", "."), "command": cmd, "legacy": legacy,
            "seed": row["seed"], "config": loads(row["config"]), "data": recipe.get("data"),
            "protocols": [r["protocol_id"] for r in st.scores_for(row["id"])],
            "inputs": recipe.get("inputs", []), "untracked": names, "downloads": downloads, "checks": rows,
            "ready": not states.intersection({"fetch", "blocked"}), "fetchable": "blocked" not in states,
            "shared": not states.intersection({"local", "blocked"})}
