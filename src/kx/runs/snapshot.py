"""A probe's tracked diff and untracked files. Preserve the v3 patch ID and verify archives before use."""

from __future__ import annotations

import gzip
import hashlib
import stat
import subprocess
import tarfile
from pathlib import Path

from kx.kaggle.artifacts import sha256
from kx.ledger import blobs
from kx.ledger.config import KxError

PATCH = "code/uncommitted.patch"
ARCHIVE = "code/untracked.tar.gz"


def _file(root, name):
    """Only ordinary files within the worktree. Never follow a link to a different file or into Git."""
    path = Path(name)
    if (path.is_absolute() or not path.parts or path.as_posix() != name or "\\" in name
            or any(ord(c) < 32 for c in name)
            or any(s.lower() in {"..", ".git", ".kx"} for s in path.parts)):
        raise KxError(f"unsafe probe path {name!r}")
    if root is None:
        return
    p = root
    for part in path.parts:
        p = p / part
        if p.is_symlink():
            raise KxError(f"symlink in probe path {name!r}", fix="commit the link or exclude it from the probe")
    return p


def _digest(h, name, stream, out=None):
    h.update(name.encode() + b"\0")
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(block)
        if out is not None:
            out.write(block)


def save(root, run_dir):
    """Use deterministic tar/gzip headers so repeated captures share the same storage object."""
    def git(*args):
        p = subprocess.run(["git", *args], cwd=root, capture_output=True)
        if p.returncode:
            raise KxError(f"cannot save probe: {p.stderr.decode(errors='replace')[-500:]}")
        return p.stdout

    diff = git("diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")
    files = sorted(s.decode() for s in git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0") if s)
    dest = run_dir / PATCH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(diff)
    h = hashlib.sha256(diff)
    paths = [PATCH]
    if files:
        paths.append(ARCHIVE)
        with gzip.GzipFile(filename=str(run_dir / ARCHIVE), mode="wb", mtime=0) as gz, \
                tarfile.open(fileobj=gz, mode="w", dereference=True) as tf:
            for name in files:
                p = _file(root, name)
                if not p.is_file():
                    raise KxError(f"cannot save non-file {name!r} in a probe")
                info = tf.gettarinfo(str(p), arcname=name)
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ""
                with p.open("rb") as f:
                    tf.addfile(info, f)
                    f.seek(0)
                    _digest(h, name, f)
    if not diff and not files:
        raise KxError("Git reports changes but there is no restorable diff", fix="check submodules and git status")
    return h.hexdigest()[:16], [{"path": s, "sha256": sha256(run_dir / s), "size": (run_dir / s).stat().st_size}
                               for s in paths]


def inspect(run_dir, patch, *, restore=None):
    """Verify the combined ID, including any untracked files. A v3.2 run may have only this ID."""
    h = hashlib.sha256()
    diff = blobs.safe(run_dir, PATCH)
    with diff.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    archive = blobs.safe(run_dir, ARCHIVE)
    names = set()
    if archive.exists():
        with tarfile.open(archive, "r:gz") as tf:
            for info in tf:
                name = info.name
                if not info.isfile() or name in names:
                    raise KxError(f"unsafe or duplicate entry in probe archive: {name!r}")
                names.add(name)
                dest = _file(restore, name)
                # Read each member once. Seeking backwards inside gzip would reinflate the whole prefix.
                if restore:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with tf.extractfile(info) as f, dest.open("xb") as out:
                        _digest(h, name, f, out)
                    dest.chmod(0o755 if info.mode & stat.S_IXUSR else 0o644)
                else:
                    with tf.extractfile(info) as f:
                        _digest(h, name, f)
    if h.hexdigest()[:16] != patch:
        raise KxError("probe patch ID mismatch", fix="restore both the original patch and its untracked archive")
    return sorted(names)
