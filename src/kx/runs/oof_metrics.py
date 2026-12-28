"""Pooled and per-fold metrics for single-output, out-of-fold predictions."""
from __future__ import annotations

import math

from kx.ledger.config import KxError

DIRECTIONS = {"auc": "max", "logloss": "min", "brier": "min", "accuracy": "max",
              "rmse": "min", "mse": "min", "mae": "min", "r2": "max"}
ALIASES = {"rocauc": "auc", "aucroc": "auc", "binarylogloss": "logloss",
           "rootmeansquarederror": "rmse", "meansquarederror": "mse", "meanabsoluteerror": "mae"}


def metric_name(name):
    if isinstance(name, str):
        key = name.lower().replace(" ", "").replace("_", "").replace("-", "")
        key = ALIASES.get(key, key)
        if key in DIRECTIONS:
            return key
    raise KxError(f"unsupported prediction metric {name!r}", fix="choose --metric " + ", ".join(DIRECTIONS))


def validate(metric, prediction, target=None):
    if metric in ("logloss", "accuracy", "brier") and not 0 <= prediction <= 1:
        raise KxError(f"{metric} needs probabilities between 0 and 1")
    if target is not None and metric in ("auc", "logloss", "accuracy", "brier") and target not in (0, 1):
        raise KxError(f"{metric} needs binary targets (0 or 1)")


class _Score:
    """One running score. For AUC the input is sorted by prediction, smallest first."""

    def __init__(self, metric):
        self.metric = metric
        self.n = self.loss = self.avg = self.variance = 0
        self.positives = self.tied_negatives = self.tied_positives = self.wins2 = 0
        self.previous = None

    def _finish_tie(self):
        negatives = self.n - self.positives
        self.wins2 += self.tied_positives * (2 * negatives - self.tied_negatives)
        self.tied_positives = self.tied_negatives = 0

    def add(self, y, pred):
        if self.metric == "auc":
            if pred != self.previous:
                self._finish_tie()
                self.previous = pred
            if y:
                self.positives += 1
                self.tied_positives += 1
            else:
                self.tied_negatives += 1
        elif self.metric == "logloss":
            p = min(1 - 1e-15, max(1e-15, pred))
            self.loss -= math.log(p) if y else math.log1p(-p)
        elif self.metric == "accuracy":
            self.loss += (pred >= 0.5) == y
        elif self.metric == "mae":
            self.loss += abs(y - pred)
        else:
            error = y - pred
            self.loss += error * error
            if self.metric == "r2":
                delta = y - self.avg
                self.avg += delta / (self.n + 1)
                self.variance += delta * (y - self.avg)
        self.n += 1

    def result(self):
        if not self.n:
            return None
        if self.metric == "auc":
            self._finish_tie()
            pairs = self.positives * (self.n - self.positives)
            return self.wins2 / (2 * pairs) if pairs else None
        if self.metric == "r2":
            return 1 - self.loss / self.variance if self.variance else None
        mean = self.loss / self.n
        return math.sqrt(mean) if self.metric == "rmse" else mean


def evaluate(db, metric):
    """Use a single pass and one accumulator per fold. Undefined fold scores are reported as null."""
    pooled, folds = _Score(metric), {}
    order = "prediction, id" if metric == "auc" else "id"
    for fold, y, pred in db.execute(f"SELECT fold, target, prediction FROM oof ORDER BY {order}"):
        if fold not in folds:
            folds[fold] = _Score(metric)
        folds[fold].add(y, pred)
        pooled.add(y, pred)
    score = pooled.result()
    breakdown = {key: folds[key].result() for key in sorted(folds)}
    if score is None:
        raise KxError(f"{metric} is undefined for the supplied targets")
    if any(not math.isfinite(x) for x in [score, *breakdown.values()] if x is not None):
        raise KxError("non-finite prediction score, check the scale of the inputs")
    return score, breakdown


class Correlation:
    """Online Pearson correlation. A constant series has no defined correlation."""

    __slots__ = ("mx", "my", "n", "xx", "xy", "yy")

    def __init__(self):
        self.n = self.mx = self.my = self.xx = self.xy = self.yy = 0

    def add(self, x, y):
        self.n += 1
        dx, dy = x - self.mx, y - self.my
        self.mx += dx / self.n
        self.my += dy / self.n
        self.xx += dx * (x - self.mx)
        self.yy += dy * (y - self.my)
        self.xy += dx * (y - self.my)

    def result(self):
        if self.xx <= 0 or self.yy <= 0:
            return None
        r = (self.xy / math.sqrt(self.xx)) / math.sqrt(self.yy)
        return min(1.0, max(-1.0, r)) if math.isfinite(r) else None
