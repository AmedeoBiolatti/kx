"""Portable names and stable row identities for v3 ledgers.

The append-only logs keep v3 names and file locations. A Git record uses UIDs for links, plus a writer and its
original number as a human-readable reference. A bare number always resolves in the local ledger.
"""

from __future__ import annotations

import hashlib
import re
import secrets

from kx.ledger.config import KxError

PREFIX = {"runs": "r", "tasks": "T", "findings": "F", "submissions": "S"}
TABLE = {v.lower(): k for k, v in PREFIX.items()}
WRITER = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}~[0-9a-f]{12}")
REF = re.compile(r"(?P<writer>[a-z0-9_.-]+(?:~[0-9a-f]{12})?)/(?P<kind>[rtfs])(?P<number>[0-9]+)", re.I)
ENTRIES = ("notes", "task_notes", "pushes", "usage", "submission_scores", "lb_snapshots")
IDENTIFIED = (*PREFIX, *ENTRIES)


def schema():
    yield "CREATE TABLE kx_origins (log TEXT PRIMARY KEY, origin TEXT NOT NULL)"
    for t in IDENTIFIED:
        yield f"ALTER TABLE {t} ADD COLUMN uid TEXT"
        yield f"CREATE UNIQUE INDEX {t}_uid ON {t}(uid)"
    for t in PREFIX:
        yield f"ALTER TABLE {t} ADD COLUMN origin TEXT"
        yield f"ALTER TABLE {t} ADD COLUMN origin_id INTEGER"
        yield f"CREATE INDEX {t}_origin ON {t}(origin, origin_id)"
    yield ("CREATE TABLE kx_aliases (entity TEXT, writer TEXT, number INTEGER, uid TEXT NOT NULL,"
           " PRIMARY KEY(entity, writer, number))")
    yield ("CREATE TABLE kx_files (owner TEXT, role TEXT, path TEXT, sha256 TEXT NOT NULL, size INTEGER NOT NULL,"
           " PRIMARY KEY(owner, role, path))")
    yield "CREATE INDEX kx_files_sha ON kx_files(sha256)"


def _name(writer):
    host = writer.partition("@")[2] or writer
    return re.sub("[^a-z0-9_.-]", "-", host.lower()).strip("._-")[:63] or "local"


def legacy_origin(db, log, entry):
    """The first v3 entity in an append-only log identifies that log, even on two hosts with the same name."""
    row = db.execute("SELECT origin FROM kx_origins WHERE log=?", (log,)).fetchone()
    if row:
        return row[0]
    writer = log.split("+", 1)[0]
    origin = _name(writer) + "~" + hashlib.sha256(entry.encode()).hexdigest()[:12]
    db.execute("INSERT INTO kx_origins VALUES (?,?)", (log, origin))
    return origin


def identify(t, row, origin, *, entry=None):
    """Old entries get reproducible identities. New identities are in the log line itself."""
    if not row.get("uid"):
        row["uid"] = secrets.token_hex(16) if entry is None else hashlib.sha256(f"{t}/{entry}".encode()).hexdigest()[:32]
    if t in PREFIX:
        row.setdefault("origin", origin)
        row.setdefault("origin_id", row["n"])


def attach(db, comp, writer):
    """Local Git state belongs to this checkout. Keep it across cache rebuilds and out of shared logs and exports.

    Attaching it to the cache connection lets the normal ledger transaction serialize a pull with local writes.
    No process holds a transaction open while transferring files or contacting a remote.
    """
    db.execute("ATTACH DATABASE ? AS sharing", (str(comp.store / "sharing.sqlite"),))
    db.execute("PRAGMA sharing.journal_mode=WAL")
    if not db.execute("SELECT 1 FROM sharing.sqlite_master WHERE name='kx_meta'").fetchone():
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("CREATE TABLE IF NOT EXISTS sharing.kx_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS sharing.kx_base (entity TEXT, key TEXT, value TEXT NOT NULL,"
                       " PRIMARY KEY(entity, key))")
            db.execute("CREATE TABLE IF NOT EXISTS sharing.kx_conflicts (id INTEGER PRIMARY KEY, entity TEXT, key TEXT,"
                       " ancestor TEXT, UNIQUE(entity, key))")
            db.execute("CREATE TABLE IF NOT EXISTS sharing.kx_arrivals (event TEXT, uid TEXT, stamp TEXT NOT NULL,"
                       " arrived TEXT NOT NULL, PRIMARY KEY(event, uid))")
            db.execute("CREATE TABLE IF NOT EXISTS sharing.kx_pins (owner TEXT, role TEXT, path TEXT, sha256 TEXT NOT NULL,"
                       " size INTEGER NOT NULL, base_sha TEXT, PRIMARY KEY(owner, role, path))")
            db.execute("INSERT OR IGNORE INTO kx_meta VALUES ('origin', ?)", (_name(writer) + "~" + secrets.token_hex(6),))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return db.execute("SELECT value FROM kx_meta WHERE key='origin'").fetchone()[0]


def label(t, n):
    return f"{PREFIX[t]}{int(n)}"


def portable(t, row):
    return f"{row['origin']}/{label(t, row['origin_id'])}"


def resolve(st, t, ref):
    """Never guess between two stores with the same machine name."""
    m = REF.fullmatch(str(ref).strip().lower())
    if not m or TABLE[m["kind"]] != t:
        raise KxError(f"invalid {t[:-1]} reference {ref!r}", fix=f"use e.g. laptop/{PREFIX[t]}42")
    number, writer = int(m["number"]), m["writer"]
    if number > 2**63 - 1:
        raise KxError(f"no {t[:-1]} {ref!r}")
    rows = st.all(f"""SELECT id, origin, origin_id FROM {t} WHERE uid IN (
        SELECT uid FROM {t} WHERE origin_id=? AND (origin=? OR origin GLOB ?)
        UNION SELECT uid FROM kx_aliases WHERE entity=? AND number=? AND (writer=? OR writer GLOB ?)
        )""", (number, writer, writer + "~*", t, number, writer, writer + "~*"))
    if not rows:
        raise KxError(f"no {t[:-1]} {ref!r} in this ledger", fix="kx pull")
    if len(rows) > 1:
        raise KxError(f"ambiguous {t[:-1]} {ref!r}", fix="use " + " or ".join(r["id"] for r in rows))
    return rows[0]["id"]


def describe(st, ref):
    s = str(ref).strip()
    m = re.match(r"([rtfs])\d", s.rsplit("/", 1)[-1], re.I)
    t = TABLE[m[1].lower()] if m else "runs"
    local = st.resolve(s, t)
    row = st.one(f"SELECT * FROM {t} WHERE id=?", (local,))
    full = portable(t, row)
    short = full.split("~")[0] + "/" + full.split("/")[1]
    try:
        if resolve(st, t, short) != local:
            short = full
    except KxError:
        short = full
    return {"entity": t, "local": local, "qualified": short, "permanent": full, "uid": row["uid"]}
