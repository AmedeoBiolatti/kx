"""Reconstruct a run in a disposable Git worktree. Only an explicit promotion creates a branch."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
import tempfile
from contextlib import chdir, contextmanager
from pathlib import Path

from kx.guard import rules
from kx.ledger import blobs
from kx.ledger.config import KxError
from kx.ledger.store import loads
from kx.runs import checks, inputs, snapshot


def _git(root, *args, check=True):
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    p = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=root,
                       env=env, capture_output=True, text=True, errors="replace")
    if p.returncode and check:
        raise KxError(f"git {args[0]}: {p.stderr.strip()[-600:]}")
    return p


def branch_name(st, row, name):
    if row["kind"] != "probe":
        raise KxError("only a probe can be promoted", fix=f"kx rerun {row['id']}")
    name = name or f"kx/promote/{row['id']}"
    if name.startswith("-") or name == "HEAD" or _git(
            st.comp.root, "check-ref-format", f"refs/heads/{name}", check=False).returncode:
        raise KxError(f"invalid promotion branch {name!r}", code=2)
    if name == "kx/log" or not _git(st.comp.root, "show-ref", "--verify", "--quiet",
                                    f"refs/heads/{name}", check=False).returncode:
        raise KxError(f"branch {name} is reserved or already exists", fix="choose another name with --branch")
    return name


@contextmanager
def _tree(comp, sha):
    with tempfile.TemporaryDirectory(prefix="kx-replay-") as tmp:
        root = Path(tmp) / "tree"
        _git(comp.root, "worktree", "add", "--detach", str(root), sha)
        try:
            yield root
        finally:
            _git(comp.root, "worktree", "remove", "--force", str(root))


def _restore(root, run_dir, plan):
    if plan["patch"]:
        diff = blobs.safe(run_dir, snapshot.PATCH)
        if diff.stat().st_size:
            _git(root, "apply", "--index", "--whitespace=nowarn", str(diff))
        return snapshot.inspect(run_dir, plan["patch"], restore=root)
    return []


def _promote(root, names, plan, branch):
    if names:
        _git(root, "--literal-pathspecs", "add", "-f", "--", *names)
    if plan["patch"]:
        _git(root, "commit", "-m", f"Promote kx probe {plan['permanent']}")
    _git(root, "switch", "--no-track", "-c", branch)


def _environment(root, row, local):
    """Use the restored project's lock. Never sync into the active project's environment."""
    from kx.setup import source
    for name in (".kx", ".venv", "uv.lock", "pyproject.toml"):
        if (root / name).is_symlink():
            raise KxError(f"refusing a symlink at {name} in a replay")
    lock = root / "uv.lock"
    expected = (loads(row["env"]) or {}).get("uv_lock")
    if expected and (not lock.is_file() or hashlib.sha256(lock.read_bytes()).hexdigest()[:12] != expected):
        raise KxError("restored uv.lock differs from the original run")
    if not local:
        return
    source.link(root)
    lib = root.parent / "python"
    lib.mkdir()
    (lib / "kx").symlink_to(source.files()[0], target_is_directory=True)
    if lock.is_file() and (root / "pyproject.toml").is_file():
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(root / ".venv")}
        env.pop("VIRTUAL_ENV", None)
        p = subprocess.run(["uv", "sync", "--frozen", "--all-extras", "--no-install-project",
                            "--no-install-package", "kx"], cwd=root, env=env, capture_output=True, text=True)
        if p.returncode:
            raise KxError(f"cannot restore the locked environment: {p.stderr.strip()[-800:]}",
                          fix="check uv, package access and the recorded Python version")


@contextmanager
def _project(comp, cwd):
    """Use today's rules, host definitions and ledger even if the historical comp.yaml points elsewhere."""
    old = os.environ.get("KX_ROOT")
    os.environ["KX_ROOT"] = str(comp.root)
    try:
        with chdir(cwd):
            yield
    finally:
        if old is None:
            os.environ.pop("KX_ROOT", None)
        else:
            os.environ["KX_ROOT"] = old


def execute(st, plan, *, branch=None, host=None, detach=False, started=None, echo=True, timeout=None):
    """Called after confirmation. Fetch only recorded files, then recheck before creating a run."""
    from kx.runs.execute import run_command
    from kx.remote.execute import run_remote
    row = st.get_run(plan["run"])
    rules.check_host(st.comp, host)
    rules.check_room(st.comp, what="a replay")
    for item in plan["downloads"]:
        blobs.resolve(st, item["ref"], item["path"])
    if plan["downloads"]:
        plan = checks.check(st, row["id"])
    if not plan["ready"]:
        issue = next(e for e in plan["checks"] if e["state"] in ("blocked", "fetch"))
        raise KxError(f"{issue['name']}: {issue['detail']}", fix=issue["fix"], data={"check": plan})
    try:
        items = [(inputs.recorded(st, item), item) for item in plan["inputs"]]
        with _tree(st.comp, row["git_sha"]) as root:
            names = _restore(root, st.run_dir(row["id"]), plan)
            cwd = root if plan["cwd"] == "." else blobs.safe(root, plan["cwd"])
            if not cwd.is_dir():
                raise KxError(f"working directory {plan['cwd']} is missing in the recorded code")
            _environment(root, row, local=not host)
            if branch:
                _promote(root, names, plan, branch)
            replay = {"root": root, "items": items, "source": row["uid"], "action": "promote" if branch else "rerun"}
            options = dict(parent=row["id"], kind="experiment" if branch else row["kind"], config=plan["config"],
                           hypothesis=row["hypothesis"], seed=row["seed"], group=row["grp"], gpus=row["gpus"] or 0,
                           echo=echo, timeout=timeout, replay=replay)
            with _project(st.comp, cwd):
                if host:
                    return run_remote(plan["command"], host, detach=detach, **options)
                return run_command(plan["command"], started=started, **options)
    except (OSError, tarfile.TarError, EOFError) as e:
        raise KxError(f"could not replay {plan['permanent']}: {e}") from None
