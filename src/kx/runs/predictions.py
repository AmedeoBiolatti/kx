"""Keyed out-of-fold and test predictions. The ledger contains summaries and digests, never prediction rows."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from collections.abc import Mapping
from contextlib import closing, contextmanager
from pathlib import Path

from kx.kaggle.artifacts import sha256
from kx.ledger import blobs, config
from kx.ledger.config import KxError
from kx.ledger.store import dumps, loads
from kx.runs import oof_metrics as metrics
from kx.runs.objects import atomic_json
from kx.runs.protocol import Protocol

MANIFEST = "predictions/kx-v1.json"
COLUMNS = {"oof": ("id", "fold", "target", "prediction"), "test": ("id", "prediction", "position")}
FIELDS = {"version", "metric", "scheme", "data", "columns", "score", "breakdown", "rows", "test_rows",
          "ids", "targets", "folds", "test_ids", "protocol", "files"}


def _key(value, field):
    if hasattr(value, "item"):
        value = value.item()
    if (not isinstance(value, (str, int, float)) or isinstance(value, bool)
            or isinstance(value, float) and not math.isfinite(value)):
        raise KxError(f"invalid {field}")
    text = str(value)
    if not text.strip() or text != text.strip() or any(ord(c) < 32 for c in text):
        raise KxError(f"empty or invalid {field}")
    return text


def _number(value, field):
    try:
        n = float(value)
        if math.isfinite(n):
            return n or 0.0  # one representation of zero for target comparisons
    except (ValueError, TypeError, OverflowError):
        pass
    raise KxError(f"{field} must be a finite number")


def _rows(source, columns):
    """Select only named columns. Preserve string IDs, including leading zeroes, in CSV input."""
    if len(set(columns)) != len(columns):
        raise KxError("prediction columns must have different names")
    if isinstance(source, (str, os.PathLike)):
        with Path(source).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            header = next(reader, [])
            if len(set(header)) != len(header):
                raise KxError("duplicate CSV column names")
            if missing := [key for key in columns if key not in header]:
                raise KxError("missing CSV column(s) " + ", ".join(missing))
            indexes = [header.index(key) for key in columns]
            for row in reader:
                if len(row) != len(header):
                    raise KxError(f"wrong number of fields on CSV line {reader.line_num}")
                yield tuple(row[i] for i in indexes)
    elif hasattr(source, "itertuples") and hasattr(source, "columns"):
        if not source.columns.is_unique or not set(columns) <= set(source.columns):
            raise KxError("data frame needs unique columns including " + ", ".join(columns))
        yield from source[list(columns)].itertuples(index=False, name=None)
    elif hasattr(source, "iter_rows") and hasattr(source, "select") and hasattr(source, "columns"):
        if not set(columns) <= set(source.columns):
            raise KxError("data frame needs columns " + ", ".join(columns))
        yield from source.select(list(columns)).iter_rows()
    else:
        for i, row in enumerate(source, 1):
            if not isinstance(row, Mapping) or not all(k in row for k in columns):
                raise KxError(f"row {i} must be a mapping with " + ", ".join(columns))
            yield tuple(row[k] for k in columns)


@contextmanager
def dataset():
    """Temporary indexed tables sort by ID and detect duplicates without holding every row in Python."""
    try:
        with closing(sqlite3.connect("")) as db:
            db.execute("CREATE TABLE oof(id TEXT PRIMARY KEY, fold TEXT, target REAL, prediction REAL) WITHOUT ROWID")
            db.execute("CREATE TABLE test(id TEXT PRIMARY KEY, prediction REAL, position INTEGER UNIQUE) WITHOUT ROWID")
            yield db
    except (csv.Error, OSError, UnicodeError, sqlite3.Error) as e:
        raise KxError(f"cannot process predictions: {e}") from None


def _load(db, kind, source, columns, metric):
    count = 0
    try:
        for count, values in enumerate(_rows(source, columns), 1):
            key, pred = _key(values[0], "ID"), _number(values[-1], "prediction")
            if kind == "oof":
                fold, target = _key(values[1], "fold"), _number(values[2], "target")
                metrics.validate(metric, pred, target)
                db.execute("INSERT INTO oof VALUES (?,?,?,?)", (key, fold, target, pred))
            else:
                metrics.validate(metric, pred)
                db.execute("INSERT INTO test VALUES (?,?,?)", (key, pred, count))
    except sqlite3.IntegrityError:
        raise KxError(f"duplicate {kind} ID at row {count}") from None
    except (KxError, TypeError, ValueError) as e:
        raise KxError(f"{kind} row {count or 1}: {e}") from None
    if not count:
        raise KxError(f"empty {kind} predictions")


def identity(db):
    """IDs and folds are free of control characters. Newline and NUL encode unambiguous records."""
    ids, targets, folds, test = (hashlib.sha256() for _ in range(4))
    n = m = 0
    for n, (key, fold, y) in enumerate(db.execute("SELECT id,fold,target FROM oof ORDER BY id"), 1):
        name = key.encode()
        ids.update(name + b"\n")
        targets.update(name + b"\0" + y.hex().encode() + b"\n")
        folds.update(name + b"\0" + fold.encode() + b"\n")
    for m, (key,) in enumerate(db.execute("SELECT id FROM test ORDER BY id"), 1):
        test.update(key.encode() + b"\n")
    return {"rows": n, "test_rows": m, "ids": ids.hexdigest(), "targets": targets.hexdigest(),
            "folds": folds.hexdigest(), "test_ids": test.hexdigest() if m else None}


def protocol(info):
    """A pooled result is comparable only with the same population, truth, split and scoring method."""
    metric = info["metric"]
    return Protocol("oof-" + metric, direction=metrics.DIRECTIONS[metric], noise="cv",
                    metric=metric, aggregate="pooled", version=1, data=info["data"], scheme=info["scheme"],
                    ids=info["ids"], targets=info["targets"], folds=info["folds"])


def summary(db, *, metric, scheme, data, columns):
    score, breakdown = metrics.evaluate(db, metric)
    info = {"version": 1, "metric": metric, "scheme": scheme, "data": data, "columns": columns,
            "score": score, "breakdown": breakdown, **identity(db)}
    info["protocol"] = protocol(info).id
    return info


def _csv(path, header, rows):
    with path.open("x", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _available(directory):
    dest = blobs.safe(directory, "predictions")
    if dest.exists():
        raise KxError("this run already has a predictions directory", fix="save changed predictions in a new run")
    return dest


def save(db, directory, info):
    dest = _available(directory)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".kx-predictions-") as tmp:
        stage = Path(tmp) / "predictions"
        stage.mkdir()
        files = {}
        for kind, columns in COLUMNS.items():
            if kind == "test" and not info["test_rows"]:
                continue
            path = stage / f"{kind}.csv"
            _csv(path, columns, db.execute(f"SELECT * FROM {kind} ORDER BY id"))
            files[kind] = {"sha256": sha256(path), "size": path.stat().st_size}
        result = {**info, "files": files}
        atomic_json(Path(tmp) / MANIFEST, result)
        stage.rename(dest)
    return result


def write(run, oof, *, test=None, metric=None, protocol=None, id_col="id", fold_col="fold", target_col="target",
          prediction_col="prediction", test_prediction_col=None, submission_col=None):
    """Accept mappings, DataFrames or CSV paths. The original columns outside the selection are discarded."""
    _available(run.dir)
    if run.store:
        row = run.store.get_run(run.id)
        env = loads(row["env"]) or {}
        if env.get("predictions"):
            raise KxError("this run already has recorded predictions", fix="fetch the originals or start a new run")
        data = (env.get("replay") or {}).get("data")
    else:
        data = os.getenv("KX_DATA_VERSION")
        if data and data.startswith("inputs:"):
            data = None
    if isinstance(protocol, Protocol):
        metric = metric or protocol.spec.get("metric")
        protocol = protocol.id
    scheme = _key(protocol, "protocol") if protocol is not None else None
    if metric is None:
        metric = (run.store.comp if run.store else config.load()).metric
    metric = metrics.metric_name(metric)
    columns = [id_col, submission_col or target_col]
    names = [*columns, fold_col, target_col, prediction_col, test_prediction_col or prediction_col]
    if not all(isinstance(s, str) and _key(s, "column name") for s in names) or columns[0] == columns[1]:
        raise KxError("invalid prediction or submission column names")
    with dataset() as db:
        _load(db, "oof", oof, (id_col, fold_col, target_col, prediction_col), metric)
        if test is not None:
            _load(db, "test", test, (id_col, test_prediction_col or prediction_col), metric)
        info = summary(db, metric=metric, scheme=scheme, data=data, columns=columns)
        return save(db, run.dir, info)


def validate(info):
    """Treat the JSON coming from an executor or Git as data, including all path and field selections."""
    from kx.runs.progress import number

    def digest(value):
        return isinstance(value, str) and bool(blobs.HEX.fullmatch(value))

    try:
        valid = (
            isinstance(info, dict) and set(info) == FIELDS and info["version"] == 1 and info["metric"] in metrics.DIRECTIONS
            and all(info[k] is None or isinstance(info[k], str) for k in ("data", "scheme"))
            and type(info["rows"]) is int and info["rows"] > 0
            and type(info["test_rows"]) is int and info["test_rows"] >= 0
            and all(digest(info[k]) for k in ("ids", "folds", "targets"))
            and (digest(info["test_ids"]) if info["test_rows"] else info["test_ids"] is None)
            and isinstance(info["columns"], list) and len(info["columns"]) == len(set(info["columns"])) == 2
            and all(isinstance(c, str) and _key(c, "column") for c in info["columns"])
            and info["protocol"] == protocol(info).id and number(info["score"])
            and isinstance(info["breakdown"], dict) and 0 < len(info["breakdown"]) <= info["rows"]
            and all(v is None or number(v) for v in info["breakdown"].values())
            and isinstance(info["files"], dict) and set(info["files"]) == ({"oof", "test"} if info["test_rows"] else {"oof"})
            and all(set(f) == {"sha256", "size"} and digest(f["sha256"]) and type(f["size"]) is int and f["size"] > 0
                    for f in info["files"].values())
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise KxError("invalid kx prediction manifest")
    return info


def metadata(row):
    env = loads(row["env"])
    info = env.get("predictions") if isinstance(env, dict) else None
    return validate(info) if info is not None else None


def record(st, run_id, info, *, stamp=None):
    """Scores use a separate derived protocol, so attaching predictions cannot replace a training score."""
    from kx.runs.tracking import _record_score
    validate(info)
    with st.transaction():
        row = st.get_run(run_id)
        env = loads(row["env"]) or {}
        if existing := env.get("predictions"):
            if existing != info:
                raise KxError("this run already has different predictions")
            return
        if st.one("SELECT 1 FROM scores WHERE run_id=? AND protocol_id=?", (run_id, info["protocol"])):
            raise KxError("a score already exists under this prediction protocol")
        # Metrics such as AUC can be perfect in each fold while ranking pooled predictions poorly.
        # Preserve per-fold diagnostics in the manifest, outside the paired-test and SE machinery.
        _record_score(st, run_id, info["score"], protocol(info), n=info["rows"], stamp=stamp)
        st.update("runs", {"env": dumps({**env, "predictions": info})}, id=run_id)


def ingest(st, run, stamp):
    # A remote run may leave its large CSVs on the executor. Only the small descriptor is needed here.
    info = read_manifest(blobs.safe(run.dir, MANIFEST))
    record(st, run.id, info, stamp=stamp)


def paths(info, *, include_test=True):
    return [MANIFEST, "predictions/oof.csv", *(["predictions/test.csv"] if info["test_rows"] and include_test else [])]


def availability(st, row, info):
    """Report local size and manifest availability without reading or downloading prediction data."""
    files = []
    for path in paths(info):
        f = blobs.safe(st.run_dir(row["id"]), path)
        expected = info["files"].get(f.stem)
        shared = st.one("SELECT sha256 FROM kx_files WHERE owner=? AND role='output' AND path=?", (row["uid"], path))
        local = f.is_file() and (expected is None or f.stat().st_size == expected["size"])
        published = bool(shared and (expected is None or shared[0] == expected["sha256"]))
        files.append({"path": path, "local": local, "published": published})
    return files


def read_manifest(path):
    try:
        return validate(json.loads(path.read_bytes()))
    except (ValueError, OSError) as exc:
        raise KxError(f"cannot read prediction manifest: {exc}") from None


def verify_file(path, info, kind):
    expected = info["files"][kind]
    if not path.is_file() or path.stat().st_size != expected["size"] or sha256(path) != expected["sha256"]:
        raise KxError(f"{kind} predictions differ from their recorded size or SHA-256",
                      fix="restore the original predictions without changing the saved run")


def verified(st, row, info, *, include_test=True, fetch=False):
    """Verify against the ledger, including when a later pin refers to other bytes."""
    from kx.ledger import refs
    ref = refs.portable("runs", row)
    result = {}
    for rel in paths(info, include_test=include_test):
        f = blobs.safe(st.run_dir(row["id"]), rel)
        if not f.exists() and fetch:
            f = blobs.resolve(st, ref, rel)
        if not f.is_file():
            raise KxError(f"{ref} needs {rel} here", fix=f"kx fetch {ref} predictions")
        if rel == MANIFEST:
            if read_manifest(f) != info:
                raise KxError(f"{ref} prediction manifest differs from the ledger")
        else:
            kind = Path(rel).stem
            verify_file(f, info, kind)
            result[kind] = f
    return result
