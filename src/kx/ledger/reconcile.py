"""Reconcile local work with the last common Git revision and the records that arrived since it.

A push publishes only changed values. A pull can be repeated or interrupted. Edits to independent fields compose.
An edit to the same field on both sides stays visible locally until a person chooses a version.
"""

from __future__ import annotations

import json
from collections import Counter

from kx.ledger import refs
from kx.ledger.config import KxError
from kx.ledger.records import Codec, compact, invalid, key
from kx.ledger.store import loads, now
from kx.runs.objects import atomic_json

LABELS = "labels.json"  # local recovery aid, never published
EVENTS = {"runs": ("finished",), "tasks": ("created", "updated"), "findings": ("ts", "reviewed"),
          "submissions": ("created",), "submission_scores": ("ts",), "usage": ("ts",)}


def _arrivals(st, changes, local):
    """Remember when an event first became visible here. An unrelated edit must not announce it again."""
    arrived = now()
    st.db.executemany("INSERT OR REPLACE INTO kx_arrivals VALUES (?,?,?,?)", (
        (f"{t}.{col}", row["uid"], row[col], arrived)
        for (t, key), row in changes.items() for col in EVENTS.get(t, ())
        if row[col] and row[col] != local.get((t, key), {}).get(col)))


def reservations(st):
    p = st.comp.store / LABELS
    if not p.exists():
        return {}
    try:
        labels = json.loads(p.read_text())
        if labels["slug"] != st.comp.slug or not refs.WRITER.fullmatch(labels["writer"]):
            raise ValueError
        for table in refs.PREFIX:
            entries = labels["labels"][table]
            if (not isinstance(entries, dict) or not all(type(n) is int and 0 < n < 2**63 for n in entries.values())):
                raise ValueError
        return labels
    except (OSError, ValueError, KeyError, TypeError):
        raise KxError(f"cannot read {p}", fix="restore the local label map from a backup") from None


def remember(st):
    """Retain local numbers on an in-place reconstruction, even with existing runs/rNNNN directories."""
    labels = {t: {r["uid"]: r["n"] for r in st.all(f"SELECT n, uid FROM {t}")} for t in refs.PREFIX}
    atomic_json(st.comp.store / LABELS, {"writer": st.origin, "slug": st.comp.slug, "labels": labels})


def base(st, only=None):
    if only is not None and len(only) <= 256:
        return {k: loads(r["value"]) for k in only
                if (r := st.one("SELECT value FROM kx_base WHERE entity=? AND key=?", k))}
    return {(r["entity"], r["key"]): loads(r["value"]) for r in st.all("SELECT * FROM kx_base")}


def pending(st):
    codec = Codec(st)
    previous = base(st)
    current = codec.snapshot()
    delta = {k: v for k, v in current.items() if previous.get(k) != v}
    for (t, _), row in delta.items():
        try:
            codec.validate(t, row)
            compact(row)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise invalid(f"cannot publish {t}: {e}") from None
    for k in previous.keys() - current.keys():
        if k[0] not in ("tags", "finding_tags"):
            raise KxError(f"local ledger lost a published {k[0]} record", fix="restore the ledger from a backup")
        delta[k] = None
    return delta


def advance(st, delta, tip, seq):
    """Record the exact values accepted by Git. Any writes made during the push remain pending."""
    st.db.executemany("INSERT OR REPLACE INTO kx_base VALUES (?,?,?)",
                      [(t, k, compact(v)) for (t, k), v in delta.items() if v is not None])
    st.db.executemany("DELETE FROM kx_base WHERE entity=? AND key=?", [k for k, v in delta.items() if v is None])
    st.set_setting("history_tip", tip)
    st.set_setting("history_seq", seq)


def _merge(t, ancestor, ours, theirs):
    """Return a merged record or None on incompatible edits. Lifecycle transitions are indivisible."""
    if t == "protocols":
        if all(ours[c] == theirs[c] for c in ("id", "spec", "direction", "noise")):
            return theirs
        return None
    if t == "artifacts" and ours["sha"] == theirs["sha"]:
        return theirs  # a content digest describes the same bytes across multiple runs
    if t == "submissions" and (ours["ref"] or theirs["ref"]):
        # A Kaggle receipt may arrive before the submitter publishes the run or before its first kx sync.
        if ours["ref"] and theirs["ref"] and ours["ref"] != theirs["ref"]:
            return None
        detailed = ours if theirs["kind"] == "external" else theirs
        latest = max((theirs, ours), key=lambda r: (bool(r["ref"]), r["status"] in ("complete", "error"), r["updated"] or ""))
        games = max((theirs, ours), key=lambda r: r["episodes"] or 0)
        return {**detailed, **{c: latest[c] for c in ("ref", "public", "private", "status", "updated", "error")},
                "episodes": games["episodes"],
                "run_id": detailed["run_id"] or ours["run_id"] or theirs["run_id"],
                "origin": theirs["origin"], "origin_id": theirs["origin_id"], "writer": theirs["writer"], "name": theirs["name"]}
    if t == "scores":
        from kx.runs.protocol import KAGGLE_PRIVATE, KAGGLE_PUBLIC
        if ours["protocol_id"] in (KAGGLE_PUBLIC, KAGGLE_PRIVATE):
            return theirs  # recomputed from all receipts below
        if all(ours[k] == theirs[k] for k in ours if k != "created"):
            return theirs
    if ancestor is None:
        if t == "runs" and (ours["status"] == "running") != (theirs["status"] == "running"):
            return theirs if ours["status"] == "running" else ours
        return None
    groups = {"tasks": ("status", "owner", "waiting_on", "result", "outcome", "claimed"),
              "findings": ("status", "reviewed_by", "reviewed", "review_note", "superseded_by"),
              "runs": ("status", "finished", "error")}
    together = groups.get(t, ())
    if together:
        a, b, c = (tuple(d[k] for k in together) for d in (ancestor, ours, theirs))
        if a != b and a != c and b != c:
            return None
    merged = dict(theirs)
    for k, local in ours.items():
        if local == ancestor[k] or local == theirs[k]:
            continue
        if theirs[k] == ancestor[k]:
            merged[k] = local
        elif k == "updated":
            merged[k] = max(local or "", theirs[k] or "")
        else:
            return None
    return merged


def _match_kaggle(st, incoming):
    """Kaggle's reference identifies a submission even if both copies discovered it independently."""
    for (t, _), d in incoming.items():
        if t != "submissions" or not d["ref"]:
            continue
        row = st.one("SELECT * FROM submissions WHERE ref=? AND uid!=?", (d["ref"], d["uid"]))
        if not row:
            continue
        if st.one("SELECT 1 FROM kx_base WHERE entity=? AND key=?", key(t, row)):
            raise invalid(f"two published identities for Kaggle submission {d['ref']}")
        st.update("submissions", {"uid": d["uid"]}, id=row["id"])
        st.update("kx_aliases", {"uid": d["uid"]}, entity="submissions", uid=row["uid"])


def remapping(assigned):
    """Keep the original compact renumbered result where a number identifies a single incoming object."""
    counts = Counter(name.split("/")[1] for name in assigned)
    out = {}
    for name, local in assigned.items():
        label = name.split("/")[1]
        short = f"r{int(label[1:]):04d}" if label.startswith("r") else label
        out[short if counts[label] == 1 else name] = local
    return out


def apply(st, incoming, *, reserved=None):
    """Apply a set of incoming records in the caller's transaction. No links are resolved by local number."""
    _match_kaggle(st, incoming)
    codec = Codec(st)
    previous = base(st, incoming)
    local = codec.snapshot(only=incoming)
    changes, conflicts = {}, []
    added, updated = Counter(), Counter()
    for k, remote in incoming.items():
        t, name = k
        ours, before = local.get(k), previous.get(k)
        if remote == ours:
            st.x("DELETE FROM kx_conflicts WHERE entity=? AND key=?", k)
            continue
        if t in refs.PREFIX and ours:
            if before and any(remote[c] != before[c] for c in ("origin", "origin_id", "writer", "name")):
                raise invalid(f"changed original identity for {t} {name}")
            if (ours["origin"], ours["origin_id"]) != (remote["origin"], remote["origin_id"]):
                # An independently discovered receipt may already have a different local name.
                st.insert("kx_aliases", {"entity": t, "writer": ours["origin"], "number": ours["origin_id"],
                                         "uid": ours["uid"]}, on="ignore")
                st.update(t, {"origin": remote["origin"], "origin_id": remote["origin_id"]}, uid=ours["uid"])
                ours = {**ours, "origin": remote["origin"], "origin_id": remote["origin_id"]}
        value = remote
        if ours != before and ours != remote:
            if remote == before:
                continue
            value = _merge(t, before, ours, remote) if ours and remote else None
            if value is None:
                st.x("INSERT OR IGNORE INTO kx_conflicts (entity,key,ancestor) VALUES (?,?,?)", (t, name, compact(before)))
                conflicts.append(dict(st.one("SELECT id,entity,key FROM kx_conflicts WHERE entity=? AND key=?", k)))
                continue
        if value == local.get(k):
            continue
        changes[k] = value
        if t in refs.PREFIX:
            (updated if k in local else added)[t] += 1
    moved = codec.apply(changes, reserved)
    _arrivals(st, changes, local)
    # A receipt discovered on another machine may only now have both a score and a run.
    if any(t == "submissions" and d.get("run_id") and (d.get("public") is not None or d.get("private") is not None)
           for (t, _), d in changes.items()):
        from kx.kaggle.submit import _refresh_kaggle_scores
        from kx.runs.protocol import ensure_kaggle_protocols
        ensure_kaggle_protocols(st)
        _refresh_kaggle_scores(st)
    return {"new": dict(added), "updated": dict(updated), "renumbered": remapping(moved), "assigned": moved,
            "conflicts": conflicts, "records": len(changes)}


def conflicted_tasks(st):
    return {loads(r[0])[0] for r in st.all("SELECT key FROM kx_conflicts WHERE entity='tasks'")}


def conflicts(st):
    rows = st.all("SELECT * FROM kx_conflicts ORDER BY id")
    if not rows:
        return []
    keys = {(r["entity"], r["key"]) for r in rows}
    remote = base(st, keys)
    local = Codec(st).snapshot(only=keys)
    return [{"id": r["id"], "entity": r["entity"], "key": r["key"], "ancestor": loads(r["ancestor"]),
             "source": "git", "ours": local.get((r["entity"], r["key"])),
             "theirs": remote.get((r["entity"], r["key"]))} for r in rows]


def resolve(st, n, theirs):
    with st.transaction():
        r = st.one("SELECT * FROM kx_conflicts WHERE id=?", (n,))
        if not r:
            raise KxError(f"no history conflict {n}", fix="kx history conflicts")
        if theirs:
            k = r["entity"], r["key"]
            codec = Codec(st)
            changes = {k: base(st, [k])[k]}
            local = codec.snapshot(only=changes)
            codec.apply(changes)
            _arrivals(st, changes, local)
        st.x("DELETE FROM kx_conflicts WHERE id=?", (n,))
        return {"id": n, "kept": "theirs" if theirs else "ours"}
