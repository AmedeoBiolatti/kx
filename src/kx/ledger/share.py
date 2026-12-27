"""Publish ledger changes to an orphan kx/log branch. Ordinary Store opens only read the local tracking ref.
The explicit kx pull and kx push commands are the only paths here that talk to a Git remote.
"""

from __future__ import annotations

import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path

from kx.ledger import reconcile, refs
from kx.ledger.config import KxError
from kx.ledger.gitlog import GitLog
from kx.ledger.records import Codec, invalid
from kx.ledger.store import Store


def _result(log, tip):
    return {"from": f"{log.remote}/kx/log", "tip": tip, "new": {}, "updated": {}, "renumbered": {}, "assigned": {},
            "conflicts": [], "records": 0}


def import_fetched(store: Store):
    """Incrementally import after a normal clone, fetch, or pull. Nothing to do is one local ref lookup."""
    log = GitLog(store)

    def current(tip):
        # A cache rebuild normally restores the log entries. If the entire log directory was lost and
        # reinitialized, sharing.sqlite can remember a tip whose records are no longer in the local ledger.
        return not tip or (tip == store.setting("history_tip") and store.one("SELECT 1 FROM entries LIMIT 1"))

    tip = log.rev()
    if current(tip):
        return _result(log, tip)
    with store.transaction():
        tip = log.rev()
        if current(tip):
            return _result(log, tip)
        before = store.setting("history_tip")
        if before and not store.one("SELECT 1 FROM entries LIMIT 1"):
            if store.one("SELECT 1 FROM kx_conflicts LIMIT 1"):
                raise KxError("missing local history with unresolved conflicts", fix="restore the log from a backup")
            if before != tip and log.git("merge-base", "--is-ancestor", before, tip, check=False).returncode:
                raise invalid("kx/log was rewritten or is missing history")
            store.x("DELETE FROM kx_base")
            before = None
        incoming, seq = log.read(before, tip, store.setting("history_seq", 0) if before else 0)
        recovery = reconcile.reservations(store) if not before else {}
        if recovery and recovery["writer"] != store.origin:
            store.origin = recovery["writer"]
            store.x("UPDATE kx_meta SET value=? WHERE key='origin'", (store.origin,))
        res = _result(log, tip) | reconcile.apply(store, incoming, reserved=recovery.get("labels"))
        reconcile.advance(store, incoming, tip, seq)
        if not before or any(t in refs.PREFIX for t, _ in incoming):
            reconcile.remember(store)
    return res


def pull(store):
    GitLog(store).fetch()
    return import_fetched(store)


def push(store, *, files=True):
    """Build batches from a consistent view. No ledger locks while uploading files or waiting on the network."""
    from kx.guard.actors import not_worker
    from kx.ledger import blobs
    not_worker("publishing history")
    log = GitLog(store)
    pulled, uploaded = None, 0
    for _ in range(6):
        result = pull(store)
        if pulled is None:
            pulled = result
        else:
            # Several writers can win races before this push succeeds. Report every incoming label.
            for field in ("new", "updated"):
                pulled[field] = dict(Counter(pulled[field]) + Counter(result[field]))
            pulled["assigned"].update(result["assigned"])
            pulled["renumbered"] = reconcile.remapping(pulled["assigned"])
            pulled["tip"] = result["tip"]
            pulled["records"] += result["records"]
            pulled["conflicts"].extend(result["conflicts"])
        if store.one("SELECT 1 FROM kx_conflicts LIMIT 1"):
            raise KxError("concurrent changes need a decision before publishing", fix="kx history conflicts")
        if files:
            uploaded += blobs.publish_records(store)
        with store.transaction():
            before = store.setting("history_tip")
            seq = store.setting("history_seq", 0)
            delta = reconcile.pending(store)
            if store.one("SELECT 1 FROM kx_conflicts LIMIT 1"):
                raise KxError("history conflict", fix="kx history conflicts")
        res = {"to": f"{log.remote}/kx/log", "pulled": pulled, "records": len(delta), "uploaded": uploaded,
               "pending_files": blobs.pending(store), "unshared_submissions": blobs.unshared(store)}
        if not delta:
            return res | {"tip": before}
        commit, seq = log.commit(before, seq, delta)
        if not log.send(commit):
            continue
        with store.transaction():
            if store.setting("history_tip") == before:  # an automatic import may already have seen the new tip
                reconcile.advance(store, delta, commit, seq)
                if not before or any(t in refs.PREFIX for t, _ in delta):
                    reconcile.remember(store)
        return res | {"tip": commit}
    raise KxError("kx/log kept changing while pushing", fix="retry kx push; all unpublished work is still here")


def status(st):
    with st.transaction(write=False):
        return {"writer": st.origin, "remote": GitLog(st).remote, "tip": st.setting("history_tip"),
                "batches": st.setting("history_seq", 0), "pending": len(reconcile.pending(st)),
                "conflicts": st.one("SELECT count(*) FROM kx_conflicts")[0]}


def summary(st):
    """Local only. A bad storage setting or a broken link must not hide the rest of kx status."""
    from kx.ledger import blobs
    try:
        history = status(st)
        return {**history, "storage": blobs.status(st)}
    except KxError as e:
        return {"error": str(e), "fix": e.fix}


def verify(st):
    """Prove that a fresh clone can replay the fetched log and round-trip every reference."""
    log = GitLog(st)
    tip = log.rev()
    if not tip:
        raise KxError("no fetched history to verify", fix="kx pull or kx push")
    delta, seq = log.read(None, tip, 0)
    with tempfile.TemporaryDirectory(prefix="kx-replay-") as tmp:
        with Store(replace(st.comp, store=Path(tmp)), create=True, import_log=False) as fresh:
            with fresh.transaction():
                Codec(fresh).apply(delta)
                expected = {k: v for k, v in delta.items() if v is not None}
                rebuilt = Codec(fresh).snapshot()
                if rebuilt != expected:
                    bad = next(k for k in rebuilt.keys() | expected.keys() if rebuilt.get(k) != expected.get(k))
                    raise invalid(f"replaying {bad[0]} changed a record ({bad[1]})")
                return {"tip": tip, "batches": seq, "records": len(rebuilt), "ok": True}


def describe(res):
    changes = [f"{n} {state} {t if n != 1 else t[:-1]}" for state in ("new", "updated")
               for t, n in res[state].items()]
    if res["assigned"]:
        shown = list(res["assigned"].items())[:12]
        extra = len(res["assigned"]) - len(shown)
        changes.append("local labels " + ", ".join(f"{a} → {b}" for a, b in shown) + (f" and {extra} more" if extra else ""))
    if res["conflicts"]:
        changes.append(f"{len(res['conflicts'])} conflicting edits kept locally")
    return ", ".join(changes) or (f"{res['records']} records" if res["records"] else "nothing new")
