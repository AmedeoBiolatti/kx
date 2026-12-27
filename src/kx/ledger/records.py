"""Translate between the local SQLite schema and portable Git records.

All links on the wire are UIDs, even links inside lists and waiting tasks. Local numbers, process control,
credentials, worktree paths and most settings belong to a single checkout. Decoding never runs commands or writes
run files. The tables and columns accepted from Git are restricted to the ones exported here.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
from pathlib import Path

from kx.ledger import refs
from kx.ledger.config import KxError
from kx.ledger.store import dumps, entity_key, loads

KEYS = {
    **{t: ("uid",) for t in (*refs.PREFIX, *refs.ENTRIES)},
    "protocols": ("id",), "scores": ("run_id", "protocol_id"), "tags": ("run_id", "tag"),
    "finding_tags": ("finding_id", "tag"), "artifacts": ("sha",),
    "submission_episodes": ("submission_id", "episode"), "settings": ("key",),
    "kx_files": ("owner", "role", "path"), "kx_aliases": ("entity", "writer", "number"),
}
LOCAL = {
    "runs": {"id", "n", "worktree", "pid", "pid_start", "heartbeat"},
    "tasks": {"id", "n", "worktree", "branch"},
    "findings": {"id", "n"}, "submissions": {"id", "n", "episodes_at"},
    "notes": {"id"}, "task_notes": {"id"}, "pushes": {"id"}, "artifacts": {"path"},
}
LINKS = {"task": "tasks", "parent": "runs", "run_id": "runs", "superseded_by": "findings",
         "finding_id": "findings", "submission_id": "submissions"}
LISTS = {"depends": "tasks", "evidence": "runs"}
WAIT = re.compile(r"(?:(run|task|submission):([\w.~@/-]+)|(T\d[\w~-]*))")
WAITS = {"run": "runs", "task": "tasks", "submission": "submissions"}


def compact(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def key(t, row):
    return t, compact([row[c] for c in KEYS[t]])


def invalid(detail):
    return KxError(f"invalid kx history: {detail}", fix="check the kx/log branch and the installed kx version")


def artifact_path(comp, sha, name):
    if not re.fullmatch("[0-9a-f]{64}", sha) or not name or Path(name).name != name or name in (".", ".."):
        raise invalid("bad artifact name or digest")
    return comp.store / "artifacts" / sha[:12] / name


class Codec:
    def __init__(self, st, *, links=True):
        self.st = st
        self.columns = {t: tuple(c[1] for c in st.all(f"PRAGMA table_info({t})") if c[1] not in LOCAL.get(t, ()))
                        for t in KEYS}
        self.by_id, self.by_uid, self.n = {}, {}, {}
        if not links:
            return
        for t in refs.PREFIX:
            rows = st.all(f"SELECT id, n, uid FROM {t}")
            self.by_id[t] = {r["id"]: r["uid"] for r in rows}
            self.by_uid[t] = {r["uid"]: r["id"] for r in rows}
            self.n[t] = {r["uid"]: r["n"] for r in rows}

    def uid(self, t, n):
        if n not in self.by_id[t]:
            raise KxError(f"cannot share a link to missing {t[:-1]} {n}", fix="check the local ledger or restore a backup")
        return self.by_id[t][n]

    def number(self, t, uid):
        if uid not in self.by_uid[t]:
            raise invalid(f"missing {t[:-1]} UID {uid!r}")
        return self.by_uid[t][uid]

    def _pack_wait(self, on):
        if not on:
            return on
        m = WAIT.fullmatch(on)
        if m:
            t = WAITS.get(m[1], "tasks")
            try:
                ref = m[2] or m[3]
                if ref.lower() not in ("best", "latest"):
                    return {"entity": t, "uid": self.uid(t, self.st.resolve(ref, t)), "prefix": m[1]}
            except KxError:
                pass
            return f"person: check unresolved wait from the original workspace ({on})"
        if not on.startswith("kx "):
            return on
        from kx.board import decide
        request = decide.command(on)
        # A broad gc would select different files in another checkout. Share only explicit targets.
        if request and request.positions:
            t, cmd = request.entity, request.argv
            try:
                for i in request.positions:
                    val = cmd[i]
                    if val.lower() in ("best", "latest"):
                        raise ValueError
                    cmd[i] = {"entity": t, "uid": self.uid(t, self.st.resolve(val, t))}
                return {"command": cmd}
            except (KxError, ValueError):
                pass
        # Never turn an unresolved label, 'best', a path, or a future command into a local approval.
        return f"person: review on the original workspace ({on})"

    def _unpack_wait(self, on):
        if not isinstance(on, dict):
            if on is not None and (not isinstance(on, str) or on.startswith("kx ") or WAIT.fullmatch(on) and (":" in on or on.startswith("T"))):
                raise invalid("unbound task wait")
            return on
        if "command" in on:
            cmd = on["command"]
            args = [v if isinstance(v, str) else self.number(v["entity"], v["uid"]) for v in cmd]
            from kx.board import decide
            request = decide.parse(args)
            if not request or not request.positions:
                raise invalid("unrecognized approval")
            bound = [i for i, v in enumerate(cmd) if isinstance(v, dict)]
            if bound != request.positions or any(cmd[i]["entity"] != request.entity for i in bound):
                raise invalid("unbound approval target")
            return shlex.join(["kx", *args])
        t, prefix = on["entity"], on["prefix"]
        if (WAITS | {None: "tasks"}).get(prefix) != t:
            raise invalid("incorrect wait target")
        return (f"{prefix}:" if prefix else "") + self.number(t, on["uid"])

    def encode(self, t, row):
        d = {c: row[c] for c in self.columns[t]}
        for c, target in LINKS.items():
            if d.get(c) is not None:
                d[c] = self.uid(target, d[c])
        for c, target in LISTS.items():
            if d.get(c) is not None:
                d[c] = [self.uid(target, n) for n in loads(d[c])]
        # Free text is opaque. Only structured links and parsed approval targets are portable references.
        if t == "tasks":
            d["waiting_on"] = self._pack_wait(d["waiting_on"])
        if t == "usage" and d["ref"]:
            for target in ("runs", "submissions"):
                if uid := self.by_id[target].get(d["ref"]):
                    d["ref"] = {"entity": target, "uid": uid}
                    break
        if t == "artifacts" and d["manifest"]:
            manifest = loads(d["manifest"])
            manifest["run"] = d["run_id"]
            d["manifest"] = dumps(manifest)
        if t == "submissions" and d["artifact"]:
            d["target"] = None  # reconstructed from the artifact
        return d

    def _rows(self, t, keys):
        condition = "key='reference'" if t == "settings" else None
        if keys is None:
            where = f" WHERE {condition}" if condition else ""
            yield from self.st.x(f"SELECT * FROM {t}{where} ORDER BY rowid")
            return
        # A Git delta is usually small. Look up only the affected rows, using local numbers
        # for composite primary keys such as (run_id, tag). A new UID cannot have local tags yet.
        columns = KEYS[t]
        where = " AND ".join(f"{c}=?" for c in columns)
        if condition:
            where += f" AND {condition}"
        for k in keys:
            args = [self.by_uid[LINKS[c]].get(v) if c in LINKS else v
                    for c, v in zip(columns, loads(k), strict=True)]
            if None not in args:
                yield from self.st.x(f"SELECT * FROM {t} WHERE {where}", tuple(args))

    def snapshot(self, *, only=None):
        selected = {}
        if only is not None:
            for t, k in only:
                selected.setdefault(t, []).append(k)
        out = {}
        for t in KEYS if only is None else selected:
            keys = selected.get(t)
            for row in self._rows(t, keys if keys and len(keys) <= 256 else None):
                if t in ("notes", "task_notes") and row["author"] == "kx" and row["text"].startswith("merged from "):
                    continue
                d = self.encode(t, row)
                k = key(t, d)
                if only is None or k in only:
                    out[k] = d
        return out

    def allocate(self, rows, reserved=None):
        """Allocate every local label before decoding *any* links, including forward references."""
        moved = {}
        for t in refs.PREFIX:
            used = set(self.n[t].values())
            old = (reserved or {}).get(t, {})
            taken = set(old.values())

            def assign(row, n, *, recover=False):
                uid = row["uid"]
                local = entity_key(t, n, row["name"])
                if not recover and (n in used or n in taken or t == "runs" and os.path.lexists(self.st.run_dir(local))):
                    return False
                if local in self.by_id[t]:
                    return False
                used.add(n)
                self.by_id[t][local] = uid
                self.by_uid[t][uid] = local
                self.n[t][uid] = n
                if n != row["origin_id"]:
                    moved[refs.portable(t, row)] = local
                return True

            pending = []
            for (table, _), row in rows.items():
                if table != t or not row or row["uid"] in self.by_uid[t]:
                    continue
                uid = row["uid"]
                if not assign(row, old.get(uid, row["origin_id"]), recover=uid in old):
                    pending.append(row)
            n = max(used | taken | {0})
            for row in pending:
                n += 1
                while not assign(row, n):
                    n += 1
        return moved

    def decode(self, t, row):
        d = dict(row)
        if t in refs.PREFIX:
            d["id"] = self.number(t, d["uid"])
            d["n"] = self.n[t][d["uid"]]
        for c, target in LINKS.items():
            if d.get(c) is not None:
                d[c] = self.number(target, d[c])
        for c, target in LISTS.items():
            if d.get(c) is not None:
                d[c] = dumps([self.number(target, uid) for uid in d[c]])
        if t == "tasks":
            d["waiting_on"] = self._unpack_wait(d["waiting_on"])
        if t == "usage" and isinstance(d["ref"], dict):
            target = d["ref"]["entity"]
            n = self.number(target, d["ref"]["uid"])
            d["ref"] = n
        if t == "artifacts":
            d["path"] = artifact_path(self.st.comp, d["sha"], d["name"]).relative_to(self.st.comp.store).as_posix()
            if d.get("manifest"):
                d["manifest"] = dumps({**loads(d["manifest"]), "run": d["run_id"]})
        if t == "submissions" and d.get("artifact"):
            art = self.st.one("SELECT path FROM artifacts WHERE sha=?", (d["artifact"],))
            d["target"] = art["path"] if art else None
        if t in ("kx_aliases", "kx_files"):
            if t == "kx_aliases":
                self.number(d["entity"], d["uid"])
            elif d["owner"] != "data":
                self.number("runs", d["owner"])
        return d

    def validate(self, t, d):
        if t not in self.columns or set(self.columns[t]) != set(d):
            raise invalid(f"unexpected fields for {t!r}")
        if any(type(d[c]) not in (str, int) or type(d[c]) is int and not 0 <= d[c] < 2**63 for c in KEYS[t]):
            raise invalid(f"invalid key in {t}")
        if t in refs.PREFIX:
            if not re.fullmatch(r"[a-z]+(?:-[a-z]+)+", d["name"]) or len(d["name"]) > 120:
                raise invalid(f"invalid name in {t}")
            if not isinstance(d["writer"], str) or not d["writer"]:
                raise invalid(f"invalid writer in {t}")
            if (not refs.WRITER.fullmatch(d["origin"]) or type(d["origin_id"]) is not int
                    or not 0 < d["origin_id"] < 2**63):
                raise invalid(f"invalid origin in {t}")
        if t == "artifacts":
            artifact_path(self.st.comp, d["sha"], d["name"])
        if "uid" in d and not re.fullmatch("[A-Za-z0-9_-]{1,128}", d["uid"]):
            raise invalid(f"invalid UID in {t}")
        if t == "settings" and d["key"] != "reference":
            raise invalid("private setting")
        if t == "kx_files":
            from kx.ledger.blobs import validate
            validate(d)
        if t == "kx_aliases" and (d["entity"] not in refs.PREFIX or not refs.WRITER.fullmatch(d["writer"])
                                   or type(d["number"]) is not int or not 0 < d["number"] < 2**63):
            raise invalid("invalid alias")

    def apply(self, changes, reserved=None):
        try:
            for (t, k), row in changes.items():
                if row is not None:
                    self.validate(t, row)
                    if key(t, row) != (t, k):
                        raise invalid(f"{t} key mismatch")
                elif t not in ("tags", "finding_tags"):
                    raise invalid(f"unexpected deletion from {t}")
            moved = self.allocate(changes, reserved)
            # Submitted artifact locations can now be resolved to a local path.
            for (t, k), row in sorted(changes.items(), key=lambda item: item[0][0] == "submissions"):
                if row is None:
                    ids = self.decode(t, dict(zip(KEYS[t], loads(k), strict=True)))
                    self.st.delete(t, **ids)
                    continue
                d = self.decode(t, row)
                where = {c: d[c] for c in KEYS[t]}
                cond = " AND ".join(f"{c}=?" for c in where)
                if self.st.one(f"SELECT 1 FROM {t} WHERE {cond}", tuple(where.values())):
                    values = {c: v for c, v in d.items() if c not in where and c != "id"}
                    if values:
                        self.st.update(t, values, **where)
                else:
                    self.st.insert(t, d)
            return moved
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError, sqlite3.Error) as e:
            raise invalid(str(e)) from None
