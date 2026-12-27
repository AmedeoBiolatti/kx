"""Large files live outside Git. Only verified, content-addressed objects have entries in kx_files.

Kaggle data is still downloaded by kx data. Pin a run output or a derived data directory explicitly. On kx push,
also preserve the exact submitted files and the finished runs' own logs, curves and tables when storage is set up.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from kx import sandbox
from kx.guard import actors, rules
from kx.kaggle.artifacts import sha256
from kx.ledger.config import KxError
from kx.ledger.records import artifact_path

RECORDS = ("metrics.jsonl", "progress.json", "objects.jsonl", "stdout.log", "stderr.log", "packages.txt", "provenance.json")
RESERVED = {".remote", "remote.json", "job.json", "run.sh", ".kx", ".kx-manifest.json", ".kx-complete", ".git"}
HEX = re.compile("[0-9a-f]{64}")


def location(comp, *, required=True):
    machine = sandbox.machine()
    root = os.getenv("KX_STORAGE") or machine.get("storage") or machine.get("share") or comp.storage.get("remote")
    if isinstance(root, dict):
        root = root.get("remote")
    if not root:
        if not required:
            return None
        raise KxError("no shared file storage configured",
                      fix=f"set storage: gdrive:kx (an rclone remote or absolute directory) in {sandbox.MACHINE_FILE}")
    if not isinstance(root, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", comp.slug) or comp.slug in (".", ".."):
        raise KxError("invalid storage location or competition slug")
    root = os.path.expanduser(root)
    if not Path(root).is_absolute() and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*:.*", root):
        raise KxError("storage must be an rclone remote:path or an absolute directory")
    sep = "" if root.endswith(":") else "/"
    return f"{root.rstrip('/')}{sep}{comp.slug}/blobs/sha256"


def relative(path):
    if (not isinstance(path, str) or not path or path in (".", "..") or "\\" in path or "\x00" in path
            or path.startswith("/") or Path(path).as_posix() != path or ".." in Path(path).parts
            or any(part.lower() in RESERVED for part in Path(path).parts)
            or re.match("^[a-zA-Z]:", path) or any(ord(c) < 32 for c in path)):
        raise KxError(f"unsafe or reserved file path {path!r}", fix="use a relative path such as ckpt/model.pt", code=2)
    return path


def safe(root, rel):
    """Reject symlinks in any path component, including a symlink standing in for the run directory."""
    p = Path(root)
    if p.is_symlink():
        raise KxError(f"refusing symlink {p}")
    for part in Path(relative(rel)).parts:
        p = p / part
        if p.is_symlink():
            raise KxError(f"refusing symlink {p}")
    return p


def validate(d):
    role = d["role"]
    if (role not in ("data", "record", "output", "submission") or (role == "data") != (d["owner"] == "data")
            or not HEX.fullmatch(d["sha256"]) or type(d["size"]) is not int or d["size"] < 0):
        raise KxError("invalid kx file manifest")
    rel = relative(d["path"])
    if role == "submission" and (rel != f"{d['sha256']}/{Path(rel).name}" or Path(rel).name == "manifest.json"):
        raise KxError("invalid submitted file name")
    if role == "output" and (rel in RECORDS or rel.startswith("objects/")):
        raise KxError("this path is reserved for kx run records")
    if role == "record" and rel not in RECORDS and not re.fullmatch(r"objects/[a-f0-9]{64}\.json", rel):
        raise KxError("invalid run record path")


def _remote_path(sha):
    if not HEX.fullmatch(sha):
        raise KxError("invalid file digest")
    return f"{sha[:2]}/{sha}"


def rclone(*args, check=True, timeout=24 * 3600):
    try:
        p = subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise KxError(f"rclone {args[0]}: {e}", fix="install rclone and configure the storage remote") from None
    if check and p.returncode:
        raise KxError(f"rclone {args[0]}: {(p.stderr or p.stdout).strip()[-800:]}",
                      fix="check the storage remote and rclone config, then retry")
    return p


def _check(path, digest, size):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size or sha256(path) != digest:
        raise KxError(f"size or SHA-256 mismatch for {digest[:12]} at {path}",
                      fix="keep the original file and check the storage location")


def _install(dest, sha, size, source):
    """Download beside the destination, validate, then install without overwriting local work."""
    if dest.exists():
        _check(dest, sha, size)
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".kx-fetch-") as temp:
        p = Path(temp) / "download"
        if callable(source):
            source(p)
        else:
            shutil.copyfile(source, p)
        _check(p, sha, size)
        try:
            os.link(p, dest)  # atomic including for simultaneous fetches of the same output
        except FileExistsError:
            _check(dest, sha, size)
            return False
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.ENOSYS):
                raise
            # Some mounted shares cannot make hard links. Reserve the name exclusively
            # and copy the already verified file, cleaning up if that copy is interrupted.
            try:
                stream = dest.open("xb")
            except FileExistsError:
                _check(dest, sha, size)
                return False
            try:
                with stream, p.open("rb") as src:
                    shutil.copyfileobj(src, stream, length=1024**2)
            except BaseException:
                dest.unlink(missing_ok=True)
                raise
    return True


def _upload(st, remote, files):
    if not files:
        return
    if remote.startswith("/"):
        for digest, src in files.items():
            _install(safe(remote, _remote_path(digest)), digest, src.stat().st_size, src)
        return
    # Stage by hard-linking on the same volume. rclone batches the whole transfer, including duplicate checks.
    with tempfile.TemporaryDirectory(dir=st.comp.store, prefix=".kx-upload-") as temp:
        for digest, src in files.items():
            dest = Path(temp) / _remote_path(digest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(src, dest)
            except OSError:
                shutil.copyfile(src, dest)
        rclone("copy", temp, remote, "--immutable", "--checksum")


def _stamp(p):
    s = p.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _prepare(entries):
    """Hash local files without touching storage. Validate the entire selection before taking any action."""
    files, rows, stamps = {}, [], {}
    for owner, role, path, src, known in entries:
        if src.is_symlink() or not src.is_file():
            raise KxError(f"not a regular file: {src}", fix="restore the file or remove the pending pin with kx pin --remove")
        stamps[src] = _stamp(src)
        size, digest = stamps[src][2], sha256(src)
        if known and known != digest:
            raise KxError(f"file changed since it was recorded: {src}",
                          fix="restore the original file or run kx pin again to select the new contents")
        d = {"owner": owner, "role": role, "path": path, "sha256": digest, "size": size}
        validate(d)
        files[digest] = src
        rows.append(d)
    return rows, files, stamps


def _unchanged(stamps):
    for src, original in stamps.items():
        if _stamp(src) != original:
            raise KxError(f"{src} changed while sharing", fix="wait for the writer to finish and pin it again")


def pending(st):
    return st.one("SELECT count(*) FROM kx_pins")[0]


def _owner(st, ref):
    if ref == "data":
        return "data", st.comp.store / "data", "data"
    n = st.resolve(ref)
    return st.get_run(n)["uid"], st.run_dir(n), n


def pin(st, ref, paths, *, remove=False):
    """Record the exact local bytes selected for the next push. No network, even for an SSH run."""
    actors.not_worker("selecting files to publish")
    owner, root, name = _owner(st, ref)
    paths = [relative(p) for p in paths]
    if not paths:
        raise KxError("choose a file or directory to pin", fix=f"kx pin {name} PATH ...", code=2)
    if remove:
        with st.transaction():
            removed = sum(st.x("DELETE FROM kx_pins WHERE owner=? AND (path=? OR instr(path, ? || '/')=1)",
                               (owner, p, p)).rowcount for p in paths)
        return {"run": name, "removed": removed}
    entries = {}
    try:
        for arg in paths:
            p = safe(root, arg)
            if not p.exists():
                raise KxError(f"no local file or directory {arg} in {name}", fix=f"kx fetch {name} {arg}")
            for f in sorted(p.rglob("*")) if p.is_dir() else [p]:
                rel = f.relative_to(root).as_posix()
                safe(root, rel)
                if not f.is_dir():
                    role = "data" if owner == "data" else "record" if rel in RECORDS or rel.startswith("objects/") else "output"
                    entries[rel] = owner, role, rel, f, None
        if not entries:
            raise KxError("no files to pin")
        rows, _, stamps = _prepare(entries.values())
        with st.transaction():
            _unchanged(stamps)
            count = 0
            for d in rows:
                base = st.one("SELECT sha256 FROM kx_files WHERE owner=:owner AND role=:role AND path=:path", d)
                if base and base[0] == d["sha256"]:
                    st.x("DELETE FROM kx_pins WHERE owner=:owner AND role=:role AND path=:path", d)
                    continue
                st.x("INSERT OR REPLACE INTO kx_pins VALUES (:owner,:role,:path,:sha256,:size,:base)",
                     {**d, "base": base[0] if base else None})
                count += 1
        return {"run": name, "files": rows, "pending": count, "bytes": sum(d["size"] for d in rows)}
    except OSError as e:
        raise KxError(f"cannot pin {name}: {e}") from None


def _key(row):
    return row["owner"], row["role"], row["path"]


def publish_records(st):
    """Upload before committing the manifests. A failed transfer leaves all selections pending."""
    pins = {_key(r): r for r in st.all("SELECT * FROM kx_pins")}
    remote = location(st.comp, required=bool(pins))
    if not remote:
        return 0
    known = {_key(r): r["sha256"] for r in st.all("SELECT * FROM kx_files")}
    entries = []
    for key, pin in pins.items():
        if known.get(key) not in (pin["base_sha"], pin["sha256"]):
            raise KxError(f"{pin['path']} changed on another machine after you pinned it",
                          fix="review both versions, then run kx pin again or kx pin --remove to keep theirs")
        entries.append((*key, _dest(st, pin), pin["sha256"]))
    present = known.keys() | pins.keys()
    for r in st.all("SELECT uid,id,origin FROM runs WHERE status!='running'"):
        if not st.local_origin(r["origin"]):
            continue
        root, owner = st.run_dir(r["id"]), r["uid"]
        if not root.is_dir() or root.is_symlink():
            continue
        paths = list(RECORDS)
        if not (root / "objects").is_symlink():
            paths += [f"objects/{p.name}" for p in (root / "objects").glob("*.json") if HEX.fullmatch(p.stem)]
        for path in paths:
            src = root / path
            if (owner, "record", path) not in present and src.is_file() and not src.is_symlink():
                entries.append((owner, "record", path, src, None))
    for r in st.all("SELECT DISTINCT a.*, r.uid AS owner, s.origin AS submitter FROM artifacts a "
                    "JOIN submissions s ON s.artifact=a.sha JOIN runs r ON r.id=coalesce(s.run_id,a.run_id)"):
        # A run can submit two versions of the same filename. Keep both immutable snapshots addressable.
        k = (r["owner"], "submission", f"{r['sha']}/{r['name']}", r["sha"])
        if k[:3] not in present:
            src = artifact_path(st.comp, r["sha"], r["name"])
            if src.is_file():
                entries.append((*k[:3], safe(st.comp.store, src.relative_to(st.comp.store).as_posix()), r["sha"]))
            elif st.local_origin(r["submitter"]):
                raise KxError(f"submitted artifact missing: {src}", fix="restore the file before publishing its manifest")
    try:
        rows, files, stamps = _prepare(entries)
        _upload(st, remote, files)
        with st.transaction():
            _unchanged(stamps)
            for d in rows:
                key = _key(d)
                current = st.one("SELECT sha256 FROM kx_files WHERE owner=? AND role=? AND path=?", key)
                if (current[0] if current else None) not in (known.get(key), d["sha256"]):
                    raise KxError(f"{d['path']} changed during upload", fix="review the new version and retry kx push")
                if key in pins:
                    # An unpin or replacement during the transfer wins over this older selection.
                    if not st.x("DELETE FROM kx_pins WHERE owner=? AND role=? AND path=? AND sha256=?",
                                (*key, d["sha256"])).rowcount:
                        continue
                st.insert("kx_files", d, on="replace")
        return len(rows)
    except OSError as e:
        raise KxError(f"cannot publish files: {e}") from None


def _dest(st, row):
    validate(row)
    if row["role"] == "submission":
        path = artifact_path(st.comp, row["sha256"], Path(row["path"]).name)
        return safe(st.comp.store, path.relative_to(st.comp.store).as_posix())
    if row["owner"] == "data":
        root = st.comp.store / "data"
    else:
        if "run_id" in row.keys():
            n = row["run_id"]
        else:
            r = st.one("SELECT id FROM runs WHERE uid=?", (row["owner"],))
            n = r[0] if r else None
        if n is None:
            raise KxError("manifest points to a missing run")
        root = st.run_dir(n)
    return safe(root, row["path"])


def _manifests(st, *, owner=None, sha=None):
    """Pending selections shadow published paths only on the machine that selected them."""
    condition, args = ("owner=?", (owner,)) if owner else ("sha256=?", (sha,)) if sha else ("1", ())
    return st.all(f"""SELECT f.*, r.id AS run_id FROM (
        SELECT *, 0 AS pending FROM kx_files f WHERE {condition} AND NOT EXISTS
            (SELECT 1 FROM kx_pins p WHERE (p.owner,p.role,p.path)=(f.owner,f.role,f.path))
        UNION ALL SELECT owner,role,path,sha256,size,1 FROM kx_pins WHERE {condition}
        ) f LEFT JOIN runs r ON r.uid=f.owner ORDER BY f.path""", args + args)


def recorded_file(st, owner, root, item):
    """Resolve the recorded bytes, including a submitted snapshot known by its original filename."""
    path, digest = item["path"], item.get("sha256")
    local = safe(root, path)
    shared = st.one("SELECT * FROM kx_files WHERE owner=? AND path=? AND role!='submission'", (owner, path))
    pin = st.one("SELECT sha256 FROM kx_pins WHERE owner=? AND path=?", (owner, path))
    if owner != "data" and digest:
        frozen = st.one("SELECT * FROM kx_files WHERE owner=? AND role='submission' AND sha256=? AND path IN (?,?)",
                        (owner, digest, path, f"{digest}/{path}"))
        if frozen:
            # A pin at the original name doesn't shadow the separately addressed submission.
            saved = _dest(st, frozen)
            if (saved.exists() or not local.is_file() or local.stat().st_size != frozen["size"]
                    or sha256(local) != digest):
                local = saved
            return local, frozen, None
    return local, shared, pin


def listing(st, owner=None):
    out = []
    rows = _manifests(st, owner=owner)
    # A fresh clone usually has no run directories. Skip per-file stats for absent runs.
    roots = None
    if owner is None and rows:
        try:
            roots = set(os.listdir(st.comp.runs_dir))
        except OSError:
            pass
    for row in rows:
        try:
            if roots is not None and row["role"] in ("record", "output") and row["run_id"] not in roots:
                here = False
            else:
                info = _dest(st, row).stat()
                here = stat.S_ISREG(info.st_mode) and info.st_size == row["size"]
        except (OSError, KxError):
            here = False
        d = dict(row)
        d.pop("run_id")
        out.append({**d, "pending": bool(row["pending"]), "local": here})
    return out


def status(st):
    files = listing(st)
    unique = {d["sha256"]: d["size"] for d in files}
    try:
        storage = {"remote": location(st.comp, required=False)}
    except KxError as e:
        storage = {"remote": None, "error": str(e)}
    return {**storage, "files": len(files), "objects": len(unique),
            "pending": sum(d["pending"] for d in files), "pending_bytes": sum(d["size"] for d in files if d["pending"]),
            "bytes": sum(unique.values()), "missing": sum(not d["local"] for d in files),
            "missing_bytes": sum(d["size"] for d in files if not d["local"]), "unshared_submissions": unshared(st)}


def unshared(st):
    return st.one("SELECT count(DISTINCT s.artifact) FROM submissions s WHERE s.artifact IS NOT NULL AND "
                  "NOT EXISTS (SELECT 1 FROM kx_files f WHERE f.role='submission' AND f.sha256=s.artifact)")[0]


def _inside(path, parent):
    return path == parent or path.startswith(parent + "/")


def _download(st, row, host, temp):
    """Try storage first. If unavailable, the original executor must supply the same verified bytes."""
    remote = location(st.comp, required=False)
    fallback = host and host.get("path") and host.get("host_copy") not in ("removed", "lost") and row["role"] != "submission"
    if remote:
        rel = _remote_path(row["sha256"])
        src = safe(remote, rel) if remote.startswith("/") else f"{remote}/{rel}"
        try:
            if isinstance(src, Path):
                shutil.copyfile(src, temp)
            else:
                rclone("copyto", src, str(temp))
            return
        except (FileNotFoundError, KxError):
            if not fallback:
                raise
    if not fallback:
        raise KxError(f"no storage configured for {row['path']}", fix="set KX_STORAGE or storage in machine.yaml")
    from kx.remote import execute
    execute.download(host, row["path"], temp)


def _obtain(st, row, dest, host, cache):
    sha, size = row["sha256"], row["size"]
    if dest.exists():
        _check(dest, sha, size)
        cache[sha] = dest
        return False
    source = cache.get(sha)
    if source is None:
        for alt in _manifests(st, sha=sha):
            local = _dest(st, alt)
            if local.is_file() and local.stat().st_size == size and sha256(local) == sha:
                source = local
                break
    installed = _install(dest, sha, size, source or (lambda temp: _download(st, row, host, temp)))
    if row["role"] == "submission":
        dest.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    cache[sha] = dest
    return installed


def fetch(st, ref, paths=(), *, records=False, single=False):
    """Resolve local, shared and executor files together. No caller decides which backend to use."""
    from kx.remote import execute
    owner, root, name = _owner(st, ref)
    paths = [relative(str(p)) for p in paths]
    run_id = None if owner == "data" else st.resolve(name)
    host = execute.info(st, run_id) if run_id is not None and not records else None
    if host and (not host.get("path") or not execute.ours(st, st.get_run(run_id), host)):
        host = None  # old folder shares could copy another machine's connection file
    manifests = [r for r in _manifests(st, owner=owner) if not records or r["role"] == "record"]
    if not paths and not manifests and host:
        return execute.fetch(st, run_id, host)
    selected, remaining, here = {}, [], []
    target = None
    for path in paths:
        local = safe(root, path)
        matches = [r for r in manifests if _inside(r["path"], path)]
        if single:
            matches = [r for r in matches if r["path"] == path]
        if not matches and not local.exists():
            matches = [r for r in manifests if r["role"] == "submission" and Path(r["path"]).name == path]
            if len(matches) > 1:
                raise KxError(f"{name} has multiple submissions called {path}",
                              fix="use " + " or ".join(r["path"] for r in matches))
        if matches:
            selected.update({_key(r): r for r in matches})
            if single:
                target = _dest(st, matches[0])
        elif not records and local.exists():
            here.append(path)
            target = local
        elif host:
            remaining.append(path)
            target = local
        else:
            raise KxError(f"no file {path!r} in {name}", fix="pin it on the machine that has it, then kx push and kx pull")
    rows = list(selected.values()) if paths else manifests
    if not paths and not rows:
        raise KxError(f"no matching shared files for {name}", fix="kx pull or pin the files on their original machine")
    if host and not single:
        # A requested directory may span both storage and the executor. Never re-copy a shared child from SSH.
        shared = {r["path"] for r in rows}
        for item in host.get("on_host") or []:
            child = relative(item["path"])
            if child not in shared and (not paths or any(_inside(child, p) for p in paths)):
                if not any(_inside(child, p) for p in remaining) and not safe(root, child).is_file():
                    remaining.append(child)
    fetched, cache = [], {}
    result = {"run": name, "fetched": fetched, "present": here, "shared": bool(rows),
              "host": "storage" if rows else None, "on_host": []}
    try:
        choices = [(r, _dest(st, r)) for r in rows]
        need = sum(r["size"] for r, p in choices if not p.exists())
        if need:
            rules.check_room(st.comp, need, f"fetch {name}")
        for row, dest in choices:
            changed = _obtain(st, row, dest, host, cache)
            (fetched if changed else here).append(row["path"])
        if remaining:
            remote = execute.fetch(st, run_id, host, remaining)
            result.update(host=remote["host"], on_host=remote["on_host"])
            fetched.extend(remote["fetched"])
        if single:
            if not target.is_file() or target.is_symlink():
                raise KxError(f"no file {paths[0]!r} in {name}", fix=f"kx show {name}")
            result["path"] = str(target)
    except OSError as e:
        raise KxError(f"could not fetch {name}: {e}") from None
    finally:
        if fetched:
            rules.forget_size(st.comp)
    return result


def resolve(st, ref, path: str) -> Path:
    return Path(fetch(st, ref, [path], single=True)["path"])


def _staged(run_ref, path):
    """Look up only explicitly staged job inputs. The host has neither a workspace ledger nor a storage login."""
    rel = relative(str(path))
    if run_ref == "data":
        if os.environ.get("KX_DATA_DIR"):
            p = safe(Path(os.environ["KX_DATA_DIR"]), rel)
            if p.is_file():
                return p
        raise KxError(f"no staged data file {rel}", fix=f"kx exec --on HOST --needs {rel} -- ...")
    root = Path(os.environ["KX_RUN_DIR"]).parent / "inputs"
    index = root / "index.json"

    from kx.runs.inputs import matches
    if index.is_file():
        try:
            for entry in json.loads(index.read_text()):
                if matches(entry, run_ref, rel):
                    p = safe(root, f"{entry['uid']}/{rel}")
                    if sha256(p) != entry["sha256"]:
                        raise KxError(f"SHA-256 mismatch for staged input {rel}")
                    return p
        except (OSError, KeyError, TypeError, ValueError) as e:
            raise KxError(f"cannot read staged input {rel}: {e}") from None
    raise KxError(f"{run_ref}:{rel} is not staged", fix=f"kx exec --on HOST --needs {run_ref}:{rel} -- ...")


def output(run_ref, path: str) -> Path:
    """Return one local output. Download it on first use and verify pinned bytes even on cache hits."""
    from kx.ledger.store import open_store
    from kx.runs.tracking import remote
    if remote():
        return _staged(run_ref, path)
    from kx.runs import inputs
    with open_store() as st:
        return inputs.output(st, run_ref, str(path))
