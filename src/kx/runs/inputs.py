"""Inputs of a run. Keep the names the script used, but follow immutable run UIDs across clones."""

from __future__ import annotations

import os
import re
from pathlib import Path

from kx.kaggle import data
from kx.kaggle.artifacts import sha256
from kx.ledger import blobs, refs
from kx.ledger.config import KxError
from kx.ledger.store import Store, dumps, loads


def check_needs(comp, needs) -> list[str]:
    """Resolve data paths inside the store, including missing shards of a pinned directory."""
    root = data.data_dir(comp)
    out = []
    for n in needs:
        rel = Path(n.rstrip("/"))
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise KxError(f"--needs {n}: use a path inside the data folder, like derived/fp-v1", code=2)
        if rel.parts[0] == "data" and not (root / rel).exists():
            rel = Path(*rel.parts[1:])
        with Store(comp) as st:
            blobs.fetch(st, "data", [rel.as_posix()])
        out.append(rel.as_posix())
    return out


def _entry(st, ref, path):
    f = blobs.resolve(st, ref, path)
    item = {"path": path, "sha256": sha256(f), "size": f.stat().st_size}
    if ref != "data":
        identity = refs.describe(st, ref)
        if identity["entity"] != "runs":
            raise KxError(f"{ref}:{path} must name a run", fix="--needs laptop/r42:ckpt/best.pt")
        short = "r" + str(st.get_run(identity["local"])["n"])
        names = {str(ref), short, identity["permanent"], identity["qualified"], identity["local"]}
        item.update(run=identity["permanent"], uid=identity["uid"], aliases=sorted(names))
    return f, item


def collect(comp, needs):
    """Expand directories once. A later replay stages exactly these files, even if the directory grew."""
    if not needs:
        return []
    paths, items = [], []
    with Store(comp) as st:
        for spec in needs:
            ref, sep, path = spec.partition(":")
            if sep and ref:
                items.append(_entry(st, ref, path))
            else:
                paths.append(spec)
    root = data.data_dir(comp)
    files = set()
    for path in check_needs(comp, paths):
        src = blobs.safe(root, path)
        for f in (src.rglob("*") if src.is_dir() else [src]):
            rel = f.relative_to(root).as_posix()
            if blobs.safe(root, rel).is_file():
                files.add(rel)
    if paths and not files:
        raise KxError("no files to stage for --needs")
    for rel in sorted(files):
        f = root / rel
        items.append((f, {"path": rel, "sha256": sha256(f), "size": f.stat().st_size}))
    return items


def local_ref(st, item):
    if "uid" not in item:
        return "data"
    row = st.one("SELECT id FROM runs WHERE uid=?", (item["uid"],))
    if not row:
        raise KxError(f"missing input run {item['run']}", fix="kx pull")
    return row[0]


def verify(f, item):
    if not f.is_file() or f.stat().st_size != item["size"] or sha256(f) != item["sha256"]:
        raise KxError(f"SHA-256 or size mismatch for {item.get('run', 'data')}:{item['path']}",
                      fix="restore the exact input saved with the original run")
    return f


def recorded(st, item):
    """A later pin may refer to another version. Never replace the original input with current bytes."""
    ref = local_ref(st, item)
    root = data.data_dir(st.comp) if ref == "data" else st.run_dir(ref)
    f, shared, _ = blobs.recorded_file(st, item.get("uid", "data"), root, item)
    if not f.exists() and shared and shared["sha256"] == item["sha256"]:
        f = blobs.resolve(st, ref, shared["path"])
    return verify(f, item)


def matches(item, ref, path):
    def normalize(s):
        prefix, sep, number = str(s).lower().rpartition("/")
        if re.fullmatch("r?[0-9]+", number):
            number = "r" + str(int(number.lstrip("r")))
        return prefix + sep + number

    return item["path"] == path and any(normalize(ref) == normalize(a) for a in item.get("aliases", ["data"]))


def output(st, ref, path):
    """Resolve a declared input by identity. Record additional kx.output calls inside local runs."""
    from kx import capture
    uid = capture.active_uid() or os.getenv("KX_RUN_UID")
    run = st.one("SELECT id,env FROM runs WHERE uid=? AND status='running'", (uid,)) if uid else None
    if not run:
        return blobs.resolve(st, ref, path)
    recipe = (loads(run["env"]) or {}).get("replay")
    if not recipe:
        return blobs.resolve(st, ref, path)
    for item in recipe["inputs"]:
        if matches(item, ref, path):
            return recorded(st, item)
    f, item = _entry(st, ref, path)
    if item.get("uid") != uid:
        # A process can be logging config or another input while this one is being hashed.
        with st.transaction():
            env = loads(st.get_run(run["id"])["env"])
            items = env["replay"]["inputs"]
            if item not in items:
                items.append(item)
                st.update("runs", {"env": dumps(env)}, id=run["id"])
    return f
