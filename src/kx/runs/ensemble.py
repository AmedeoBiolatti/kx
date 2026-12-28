"""Aligned prediction blends. Each saved blend is a normal tracked command with immutable run inputs."""
from __future__ import annotations

import csv
import json
import math
import shlex
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field
from itertools import combinations, zip_longest

from kx.ledger import blobs, refs
from kx.ledger.config import KxError
from kx.runs import oof_metrics as metrics
from kx.runs import predictions as pred
from kx.runs.objects import atomic_json

REPORT = "ensemble.json"


@dataclass
class Member:
    ref: str
    weight: float
    info: dict
    files: dict = field(default_factory=dict)


def weights(values, n):
    if n < 2:
        raise KxError("choose at least two different runs", code=2)
    if values is None:
        return [1 / n] * n
    try:
        raw = [float(x) for x in values]
        if len(raw) != n or not all(math.isfinite(x) and x > 0 for x in raw):
            raise ValueError
        scale = max(raw)
        scaled = [x / scale for x in raw]
        total = math.fsum(scaled)
        normal = [x / total for x in scaled]
        if not all(normal):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise KxError("provide one positive, finite weight per run", fix="--weights 2 1", code=2) from None
    return normal


def compatible(members, oof_only):
    first = members[0]
    test = not oof_only and bool(first.info["test_rows"])
    checks = {"metric": "metrics", "scheme": "validation protocols", "data": "data versions",
              "ids": "OOF IDs", "targets": "targets", "folds": "fold assignments", "protocol": "scoring protocols"}
    for m in members[1:]:
        for key, label in checks.items():
            if m.info[key] != first.info[key]:
                raise KxError(f"{first.ref} and {m.ref} have different {label}", code=5)
        if not oof_only:
            if m.info["test_ids"] != first.info["test_ids"]:
                raise KxError("test IDs or test coverage differ", fix="use --oof-only for a validation-only blend", code=5)
            if test and m.info["columns"] != first.info["columns"]:
                raise KxError("submission column names differ", fix="use --oof-only for a validation-only blend", code=5)
    return test


def prepare(st, runs, raw_weights, *, oof_only=False, fetch=False):
    """Check all identities and protocols before accessing even one file."""
    members, rows, seen = [], [], set()
    for ref, weight in zip(runs, weights(raw_weights, len(runs))):
        row = st.get_run(st.resolve(ref))
        ref = refs.portable("runs", row)
        if row["uid"] in seen:
            raise KxError(f"{ref} appears more than once, including aliases", code=2)
        seen.add(row["uid"])
        if row["status"] != "done":
            raise KxError(f"{ref} is {row['status']}, choose a completed run", code=5)
        info = pred.metadata(row)
        if not info:
            raise KxError(f"{ref} has no recorded predictions", fix=f"kx predictions {ref} --oof FILE")
        members.append(Member(ref, weight, info))
        rows.append(row)
    test = compatible(members, oof_only)
    for m, row in zip(members, rows):
        m.files = pred.verified(st, row, m.info, include_test=test, fetch=fetch)
    return members, test


def _reader(f, kind, metric):
    reader = csv.reader(f, strict=True)
    columns = pred.COLUMNS[kind]
    if tuple(next(reader, [])) != columns:
        raise KxError(f"invalid {kind} CSV header")
    previous = None
    for i, row in enumerate(reader, 1):
        if len(row) != len(columns):
            raise KxError(f"invalid {kind} row {i}")
        key = pred._key(row[0], "ID")
        if previous is not None and key <= previous:
            raise KxError(f"unordered or duplicate {kind} ID at row {i}")
        previous = key
        if kind == "oof":
            fold = pred._key(row[1], "fold")
            y, p = pred._number(row[2], "target"), pred._number(row[3], "prediction")
            metrics.validate(metric, p, y)
            yield (key, fold, y), p, None
        else:
            p = pred._number(row[1], "prediction")
            metrics.validate(metric, p)
            if not row[2].isdecimal() or len(row[2]) > 18:
                raise KxError("invalid test row order")
            yield (key,), p, int(row[2])


def _aligned(members, kind):
    """Canonical CSVs are ID-sorted. Keep just one row per model open at a time."""
    with ExitStack() as stack:
        readers = [_reader(stack.enter_context(m.files[kind].open(encoding="utf-8", newline="")), kind,
                           m.info["metric"]) for m in members]
        for i, rows in enumerate(zip_longest(*readers), 1):
            if None in rows or any(r[0] != rows[0][0] for r in rows):
                raise KxError(f"misaligned {kind} predictions at row {i}", code=5)
            values = [r[1] for r in rows]
            mixed = math.fsum(x * m.weight for m, x in zip(members, values))
            if members[0].info["metric"] in ("accuracy", "brier", "logloss"):
                mixed = min(1.0, max(0.0, mixed))  # rounding at probability boundaries
            yield rows[0][0], values, mixed, rows[0][2]


def _diagnostics(members, info, pairs):
    direction = metrics.DIRECTIONS[info["metric"]]
    sign = 1 if direction == "max" else -1
    best = max(members, key=lambda m: sign * m.info["score"])
    delta = {}
    for fold, score in info["breakdown"].items():
        base = best.info["breakdown"].get(fold)
        delta[fold] = sign * (score - base) if score is not None and base is not None else None
    return {**{k: info[k] for k in ("metric", "protocol", "score", "breakdown", "rows", "test_rows")},
            "members": [{"run": m.ref, "weight": m.weight, "score": m.info["score"]} for m in members],
            "direction": direction, "best": best.ref, "gain": sign * (info["score"] - best.info["score"]),
            "fold_gains": delta, "pairs": [{"left": members[i].ref, "right": members[j].ref,
                                            "prediction": p.result(), "residual": e.result()}
                                           for (i, j), (p, e) in pairs.items()]}


def evaluate(members, test, *, directory=None):
    """Compute a preview or materialize the identical analysis inside a tracked run."""
    first = members[0].info
    pairs = {ij: (metrics.Correlation(), metrics.Correlation()) for ij in combinations(range(len(members)), 2)}
    with pred.dataset() as db:
        for (key, fold, y), values, mixed, _ in _aligned(members, "oof"):
            db.execute("INSERT INTO oof VALUES(?,?,?,?)", (key, fold, y, mixed))
            for (i, j), (p, e) in pairs.items():
                p.add(values[i], values[j])
                e.add(y - values[i], y - values[j])
        if test:
            for (key,), _, mixed, order in _aligned(members, "test"):
                if not 1 <= order <= first["test_rows"]:
                    raise KxError("invalid test row order")
                db.execute("INSERT INTO test VALUES(?,?,?)", (key, mixed, order))
        info = pred.summary(db, **{k: first[k] for k in ("metric", "scheme", "data", "columns")})
        if (info["protocol"] != first["protocol"] or info["rows"] != first["rows"] or
                test and (info["test_ids"] != first["test_ids"] or info["test_rows"] != first["test_rows"])):
            raise KxError("prediction rows do not match the recorded validation or test set", code=5)
        report = _diagnostics(members, info, pairs)
        if directory is not None:
            pred.save(db, directory, info)
            if test:
                pred._csv(directory / "submission.csv", info["columns"],
                          db.execute("SELECT id,prediction FROM test ORDER BY position"))
                report["submission"] = "submission.csv"
            atomic_json(directory / REPORT, report)
        return report


def command(members, raw, oof_only, hypothesis, options=()):
    cmd = ["ensemble", *[m.ref for m in members]]
    if raw:
        cmd.extend(["--weights", *map(str, raw)])
    if oof_only:
        cmd.append("--oof-only")
    if hypothesis:
        cmd.extend(["-H", hypothesis])
    return [*cmd, *options, "--yes"]


def preview(st, runs, raw=None, *, oof_only=False, hypothesis=None, options=()):
    """Local only. CLI and dashboard share the exact same preview and copyable command."""
    members, test = prepare(st, runs, raw, oof_only=oof_only)
    result = evaluate(members, test)
    cmd = command(members, raw, oof_only, hypothesis, options)
    return {**result, "command": shlex.join(["kx", *cmd])}


def create(st, members, test, hypothesis=None, *, host=None, detach=False, started=None, timeout=None):
    """Use the ordinary exec and replay machinery so a later clone resolves inputs through UIDs."""
    from kx.runs.execute import ENSEMBLE_CMD, run_command
    needs, spec = [], []
    cmd = [*ENSEMBLE_CMD, "test" if test else "oof"]
    for m in members:
        needs.extend(f"{m.ref}:{path}" for path in pred.paths(m.info, include_test=test))
        cmd.extend([m.ref, str(m.weight)])
        spec.append({"run": m.ref, "uid": st.get_run(st.resolve(m.ref))["uid"], "weight": m.weight})
    config = {"ensemble": {"version": 1, "members": spec, "test": test, "protocol": members[0].info["protocol"]}}
    name = hypothesis or "Blend " + " + ".join(f"{m.weight:.3g} × {m.ref}" for m in members)
    options = {"hypothesis": name, "config": config, "tags": ["ensemble"], "needs": needs, "echo": False, "timeout": timeout}
    if host:
        from kx.remote.execute import run_remote
        return run_remote(cmd, host, detach=detach, **options)
    return run_command(cmd, started=started, **options)


def report(st, rid):
    result = json.loads((st.run_dir(rid) / REPORT).read_bytes())
    return {**result, "run": rid, "permanent": st.portable("runs", rid)}


def _execute(args):
    """Entry point also used by a replay on an executor with no ledger."""
    from kx.runs.tracking import current_run
    run = current_run()
    if not run or len(args) < 5 or len(args) % 2 != 1 or args[0] not in ("test", "oof"):
        raise KxError("start a blend with kx ensemble RUN RUN --yes")
    try:
        members = []
        test = args[0] == "test"
        for ref, weight in zip(args[1::2], args[2::2]):
            info = pred.read_manifest(blobs.output(ref, pred.MANIFEST))
            files = {}
            for kind in (("oof", "test") if test else ("oof",)):
                path = blobs.output(ref, f"predictions/{kind}.csv")
                pred.verify_file(path, info, kind)
                files[kind] = path
            members.append(Member(ref, float(weight), info, files))
        if (len({m.ref for m in members}) != len(members) or
                not all(math.isfinite(m.weight) and m.weight > 0 for m in members) or
                not math.isclose(math.fsum(m.weight for m in members), 1.0)):
            raise KxError("invalid ensemble members or weights")
        if compatible(members, not test) != test:
            raise KxError("test coverage changed")
        evaluate(members, test, directory=run.dir)
    finally:
        if run.store:
            run.store.close()


if __name__ == "__main__":
    try:
        _execute(sys.argv[1:])
    except KxError as e:
        sys.exit(f"kx: {e}")
