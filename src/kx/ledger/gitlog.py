"""Append-only Git transport for kx/log. Never check out a branch or touch a user's index.

One linear log per competition. Each commit adds immutable JSONL batches. A non-fast-forward push is retried
against the new parent after applying it, so even two simultaneous first pushes are safe.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from kx.ledger.config import KxError
from kx.ledger.records import Codec, compact, invalid, key
from kx.ledger.refs import WRITER
from kx.ledger.store import now

BRANCH = "refs/heads/kx/log"
VERSION = 1
BATCH_BYTES = 8 * 2**20
PATH = re.compile(r"events/([^/]+)/([0-9]{12})-([0-9a-f]{64})\.jsonl")


class GitLog:
    def __init__(self, st):
        self.st = st
        self.remote = os.environ.get("KX_GIT_REMOTE") or "origin"
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", self.remote):
            raise KxError("KX_GIT_REMOTE must be a Git remote name")
        self.tracking = f"refs/remotes/{self.remote}/kx/log"

    def git(self, *args, data=None, index=None, check=True, network=False):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
        if not network:
            env["GIT_NO_LAZY_FETCH"] = "1"
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        try:
            p = subprocess.run(["git", *args], cwd=self.st.comp.root, env=env, input=data, capture_output=True,
                               timeout=600 if network else 120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise KxError(f"git {args[0]} failed: {e}") from None
        if check and p.returncode:
            msg = p.stderr.decode(errors="replace").strip()[-1000:]
            raise KxError(f"git {args[0]}: {msg}", fix=f"check the repository and git remote {self.remote}")
        return p

    def rev(self):
        p = self.git("rev-parse", "--verify", "--quiet", self.tracking, check=False)
        return p.stdout.decode().strip() if p.returncode == 0 else None

    def fetch(self):
        # Do not touch FETCH_HEAD (a user's merge), tags, the index, or any of the code branches.
        if self.git("remote", "get-url", self.remote, check=False).returncode:
            raise KxError(f"no Git remote {self.remote!r} for kx/log",
                          fix=f"git remote add {self.remote} <private-repo-url>  (or set KX_GIT_REMOTE)")
        if not self.git("ls-remote", "--refs", self.remote, BRANCH, network=True).stdout:
            if self.st.setting("history_tip") or self.rev():
                raise KxError(f"{self.remote}/kx/log disappeared", fix="check the remote and restore the missing branch")
            return None
        self.git("fetch", "--no-tags", "--no-write-fetch-head", self.remote, f"{BRANCH}:{self.tracking}", network=True)
        return self.rev()

    def files(self, before, tip):
        if not re.fullmatch("[0-9a-f]{40,64}", tip):
            raise invalid("bad Git tip")
        new = []
        if before:
            if not re.fullmatch("[0-9a-f]{40,64}", before) or self.git(
                    "merge-base", "--is-ancestor", before, tip, check=False).returncode:
                raise invalid("kx/log was rewritten or is missing history (use an unshallow clone)")
            lines = self.git("diff-tree", "-r", "--raw", "--no-renames", "--no-abbrev", before, tip).stdout.splitlines()
            for line in lines:
                meta, _, path = line.partition(b"\t")
                _, mode, _, oid, status = meta.split()
                if status != b"A" or mode != b"100644":
                    raise invalid("a prior batch was edited or deleted")
                new.append((oid, path))
        else:
            for line in self.git("ls-tree", "-r", tip).stdout.splitlines():
                meta, _, path = line.partition(b"\t")
                mode, kind, oid = meta.split()
                if mode != b"100644" or kind != b"blob":
                    raise invalid("expected regular files on kx/log")
                new.append((oid, path))
        out = []
        for oid, raw in new:
            path = raw.decode(errors="replace")
            match = PATH.fullmatch(path)
            if not match or not WRITER.fullmatch(match[1]):
                raise invalid(f"unexpected file {path!r} on kx/log")
            out.append((int(match[2]), match[1], match[3], oid))
        return sorted(out)

    def _groups(self, files):
        """Bound each cat-file response even when the first push has many full batches."""
        oids = b"".join(x[3] + b"\n" for x in files)
        info = self.git("cat-file", "--batch-check", data=oids).stdout.splitlines()
        if len(info) != len(files):
            raise invalid("incomplete batch index")
        group, total = [], 0
        for line, entry in zip(info, files, strict=True):
            parts = line.split()
            if len(parts) != 3 or parts[:2] != [entry[3], b"blob"] or not parts[2].isdigit():
                raise invalid(f"missing batch {entry[0]}")
            size = int(parts[2])
            if size > 8 * 2**20 + 4096:
                raise invalid(f"oversized batch {entry[0]}")
            if group and total + size > 16 * 2**20:
                yield group
                group, total = [], 0
            group.append(entry)
            total += size
        if group:
            yield group

    def read(self, before, tip, seq):
        files = self.files(before, tip)
        if not files:
            raise invalid("no batches on kx/log")
        codec = Codec(self.st, links=False)
        latest = {}
        # Read many batches with a single Git subprocess. Verify both the content hash and the sequence.
        for group in self._groups(files):
            data = self.git("cat-file", "--batch", data=b"".join(x[3] + b"\n" for x in group)).stdout
            pos = 0
            for n, writer, sha, oid in group:
                if n != seq + 1:
                    raise invalid(f"expected batch {seq + 1}, got {n}")
                end = data.find(b"\n", pos)
                msg = data[pos:end].split()
                if len(msg) != 3 or msg[:2] != [oid, b"blob"]:
                    raise invalid(f"missing batch {n}")
                pos = end + 1
                body = data[pos:pos + int(msg[2])]
                pos += len(body) + 1
                if hashlib.sha256(body).hexdigest() != sha:
                    raise invalid(f"damaged batch {n}")
                try:
                    lines = iter(body.splitlines())
                    h = json.loads(next(lines))
                    if (h["kx"], h["slug"], h["writer"], h["sequence"]) != (VERSION, self.st.comp.slug, writer, n):
                        raise invalid(f"unexpected log version, competition or writer in batch {n}")
                    for line in lines:
                        event = json.loads(line)
                        t, row = event["table"], event["row"]
                        codec.validate(t, row)
                        if event["op"] == "remove" and t in ("tags", "finding_tags"):
                            latest[key(t, row)] = None
                        elif event["op"] == "put":
                            latest[key(t, row)] = row
                        else:
                            raise invalid(f"unknown operation in batch {n}")
                except (KeyError, StopIteration, TypeError, ValueError, AttributeError) as e:
                    raise invalid(f"bad batch {n}: {e}") from None
                seq = n
        return latest, seq

    def commit(self, parent, seq, delta):
        """Create a commit with the last observed remote tip as its only parent, using a private scratch index."""
        with tempfile.TemporaryDirectory(prefix="kx-log-") as tmp:
            index = Path(tmp) / "index"
            self.git("read-tree", parent or "--empty", index=index)
            writer = self.st.origin

            def flush(lines):
                nonlocal seq
                seq += 1
                header = {"kx": VERSION, "slug": self.st.comp.slug, "sequence": seq, "writer": writer, "at": now()}
                body = compact(header).encode() + b"\n" + b"".join(lines)
                path = f"events/{writer}/{seq:012d}-{hashlib.sha256(body).hexdigest()}.jsonl"
                blob = self.git("hash-object", "-w", "--stdin", data=body).stdout.decode().strip()
                self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", index=index)

            lines, size = [], 0
            for (t, k), row in delta.items():
                if row is None:
                    from kx.ledger.records import KEYS
                    row = dict(zip(KEYS[t], json.loads(k), strict=True))
                    op = "remove"
                else:
                    op = "put"
                line = compact({"table": t, "op": op, "row": row}).encode() + b"\n"
                if len(line) > BATCH_BYTES:
                    raise KxError(f"{t} record exceeds 8 MiB", fix="move large data into an artifact (kx pin)")
                if lines and size + len(line) > BATCH_BYTES:
                    flush(lines)
                    lines, size = [], 0
                lines.append(line)
                size += len(line)
            if lines:
                flush(lines)
            tree = self.git("write-tree", index=index).stdout.decode().strip()
            title = f"kx: {writer} · {len(delta)} records"
            commit = self.git("-c", "user.name=kx", "-c", "user.email=kx@localhost", "commit-tree", tree,
                              *(["-p", parent] if parent else []), "-m", title, index=index)
            return commit.stdout.decode().strip(), seq

    def send(self, commit):
        p = self.git("push", "--porcelain", self.remote, f"{commit}:{BRANCH}", check=False, network=True)
        if not p.returncode:
            # A single-branch clone may not track kx/log automatically. Never move a newer tip backwards.
            old = self.rev()
            if old != commit and (not old or not self.git("merge-base", "--is-ancestor", old, commit, check=False).returncode):
                self.git("update-ref", self.tracking, commit, old or "", check=False)
            return True
        # A simultaneous first push can be reported as "remote rejected", a lock error, or
        # "reference already exists". Compare tips instead of depending on Git's translated text.
        parent = self.git("rev-parse", "--verify", "--quiet", commit + "^", check=False).stdout.strip()
        remote = self.git("ls-remote", "--refs", self.remote, BRANCH, check=False, network=True)
        if not remote.returncode and remote.stdout and remote.stdout.split()[0] != parent:
            return False  # pull the winner's records before generating the next batch
        detail = (p.stdout + b"\n" + p.stderr).decode(errors="replace")[-1200:].strip()
        raise KxError(f"git push {self.remote} kx/log failed: {detail}",
                      fix="your changes are still local; check the Git remote and retry kx push")
