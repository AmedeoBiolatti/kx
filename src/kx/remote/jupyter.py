"""Direct transport through a Colab runtime's Jupyter proxy.

The same job layout, run.sh and process control as on an SSH host. Files go through the authenticated proxy in
bounded chunks. Only this process holds the credentials. No shared job folders, inboxes, or remote agent.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

from kx.ledger.config import KxError
from kx.remote import colab, hosts

CHUNK = 512 * 1024
PREAMBLE = """import base64, hashlib, json, os, shutil, subprocess, tarfile
from pathlib import Path
def path(p):
    return Path.home() / Path(p).expanduser()
def reply(value):
    print('KX_RESULT ' + json.dumps(value, separators=(',', ':')), flush=True)
"""


class RuntimeGone(KxError):
    """The API confirmed that the runtime no longer exists."""


class Transport(hosts.Transport):
    def __init__(self, host):
        self.host = host
        self.api = colab.Api(host)
        self.conn = None

    def _cell(self, code, timeout=600):
        try:
            if self.conn is None or time.time() > colab._expires(self.conn) - 60:
                rt = self.api.runtime(f"runtimes/{colab.runtime_id(self.host)}")
                if rt is None:
                    raise RuntimeGone(f"{self.host.name}: Colab runtime is gone")
                conn = rt["connectionInfo"]
                self.conn = {**conn, "kernel": colab.kernel(conn)}
            # Each request gets a fresh namespace, including when sharing a kernel with the keeper.
            raw = colab.execute(self.conn, f"exec({(PREAMBLE + code)!r}, {{}})", timeout=timeout or 3600)
            for line in raw.splitlines():
                if line.startswith("KX_RESULT "):
                    return json.loads(line[10:])
            raise KxError(f"{self.host.name}: Colab cell did not return a result")
        except KxError:
            self.conn = None
            raise
        except (OSError, EOFError, ValueError, KeyError) as e:
            self.conn = None
            raise KxError(f"{self.host.name}: Colab proxy: {e}") from None

    def run(self, script, *, check=True, timeout=600, input=None):
        code = (f"p = subprocess.run(['bash','-c',{script!r}], cwd=Path.home(), capture_output=True, "
                f"text=True, timeout={timeout!r}, input={input!r})\nreply([p.returncode, p.stdout, p.stderr])")
        rc, stdout, stderr = self._cell(code, timeout=timeout + 10 if timeout else None)
        if check and rc:
            raise KxError(f"{self.host.name}: {(stderr or stdout).strip()[-1500:] or f'exit {rc}'}",
                          fix=f"kx remote check {self.host.name}")
        return subprocess.CompletedProcess(["bash"], rc, stdout, stderr)

    def push(self, local, remote_path, *, files=None, delete=False, excludes=()):
        """Send a directory as one archive, or send an individual file. Verify the bytes before installing."""
        if not local.is_dir():
            self._send(local, remote_path)
            return
        with tempfile.TemporaryDirectory(prefix="kx-colab-") as tmp:
            archive = Path(tmp) / "upload.tar.gz"
            with tarfile.open(archive, "w:gz", compresslevel=1) as tf:
                for name in files or ["."]:
                    src = local / name
                    if not src.exists() or src.is_symlink() or not src.resolve().is_relative_to(local.resolve()):
                        raise KxError(f"invalid Colab upload path {name!r}")
                    for p in (src.rglob("*") if src.is_dir() else [src]):
                        rel = p.relative_to(local)
                        if not set(rel.parts).intersection(excludes) and p.is_file() and not p.is_symlink():
                            tf.add(p, arcname=rel.as_posix(), recursive=False)
            self._send(archive, remote_path, archive=True, delete=delete)

    def _send(self, local, target, *, archive=False, delete=False):
        token = f".kx-transfer-{uuid.uuid4().hex}"
        loc = f"p = path({token!r})\n"
        digest = hashlib.sha256()
        with local.open("rb") as f:
            offset = 0
            while True:
                block = f.read(CHUNK)
                if not block and offset:
                    break
                digest.update(block)
                encoded = base64.b64encode(block).decode("ascii")
                size = self._cell(loc + f"""with p.open({'ab' if offset else 'xb'!r}) as f:
    f.write(base64.b64decode({encoded!r}))
reply(p.stat().st_size)""")
                offset += len(block)
                if size != offset:
                    raise KxError(f"{self.host.name}: truncated Colab upload")
                if not block:
                    break
        ok = self._cell(loc + f"""dest = path({target!r})
try:
    h = hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda: f.read(1024**2), b''):
            h.update(chunk)
    if h.hexdigest() != {digest.hexdigest()!r}:
        raise ValueError('bad upload digest')
    if {archive!r}:
        if {delete!r} and dest.is_dir():
            if dest.name not in ('setup', 'src') or dest.resolve() in (Path('/'), Path.home()):
                raise ValueError('invalid replacement directory')
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(p) as tf:
            tf.extractall(dest, filter='data')
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(p, dest)
    reply(True)
finally:
    p.unlink(missing_ok=True)
""", timeout=3600)
        if not ok:
            raise KxError(f"{self.host.name}: failed upload to {target}")

    def pull(self, remote_path, local, *, excludes=(), max_size=None, only=()):
        """Copy the regular files of a live directory. The exit marker arrives last."""
        from kx.ledger.blobs import safe
        local.mkdir(parents=True, exist_ok=True)
        limit = int(max_size[:-1]) * {"K": 2**10, "M": 2**20, "G": 2**30}[max_size[-1]] if max_size else None
        rows = self._cell(f"""root = path({remote_path!r})
out = []
for p in root.rglob('*'):
    if p.is_symlink() or not p.is_file() or root.resolve() not in p.resolve().parents:
        continue
    info = p.stat()
    out.append([p.relative_to(root).as_posix(), info.st_size, info.st_mtime_ns])
reply(out)""")
        for rel, size, stamp in sorted(rows, key=lambda x: x[0] == ".remote/exit"):
            if only and not any(rel == p or rel.startswith(p + "/") for p in only):
                continue
            if (limit is not None and size > limit) or any(("/" + rel).startswith(p) for p in excludes):
                continue
            if rel.startswith(".remote/"):
                if rel not in (".remote/exit", ".remote/pid", ".remote/started", ".remote/ended",
                               ".remote/process", ".remote/cancelled"):
                    continue
                dest = safe(local / ".remote", rel[8:])
            else:
                dest = safe(local, rel)
            if dest.is_file() and dest.stat().st_mtime_ns == stamp and dest.stat().st_size == size:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".kx-download-") as tmp:
                partial = Path(tmp) / "download"
                with partial.open("wb") as stream:
                    for offset in range(0, size, CHUNK):
                        count = min(CHUNK, size - offset)
                        encoded, digest = self._cell(f"""with (path({remote_path!r}) / {rel!r}).open('rb') as f:
    f.seek({offset})
    data = f.read({count})
reply([base64.b64encode(data).decode('ascii'), hashlib.sha256(data).hexdigest()])""")
                        try:
                            block = base64.b64decode(encoded, validate=True)
                        except (ValueError, TypeError):
                            raise KxError(f"{self.host.name}: invalid data for {rel}") from None
                        if len(block) != count or hashlib.sha256(block).hexdigest() != digest:
                            raise KxError(f"{self.host.name}: truncated transfer of {rel}")
                        stream.write(block)
                os.utime(partial, ns=(stamp, stamp))
                partial.replace(dest)
