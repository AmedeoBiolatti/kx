"""Read the evidence behind a decision using identities already in the ledger. No executor or storage access."""
from __future__ import annotations

from collections import deque

from kx.ledger import blobs, refs
from kx.ledger.config import KxError
from kx.ledger.store import loads
from kx.runs import predictions
from kx.runs.progress import number


def _link(table, row):
    return {"id": row["id"], "uid": row["uid"], "permanent": refs.portable(table, row)}


def _recipe(row):
    env = loads(row["env"])
    recipe = env.get("replay") if isinstance(env, dict) else None
    return recipe if isinstance(recipe, dict) else {}


def _inputs(recipe):
    items = recipe.get("inputs")
    return [i for i in items if isinstance(i, dict) and isinstance(i.get("path"), str)] if isinstance(items, list) else []


def _weights(row):
    cfg = loads(row["config"])
    blend = cfg.get("ensemble") if isinstance(cfg, dict) else None
    if not isinstance(blend, dict) or blend.get("version") != 1 or not isinstance(blend.get("members"), list):
        return {}
    return {m["uid"]: m["weight"] for m in blend["members"]
            if isinstance(m, dict) and isinstance(m.get("uid"), str) and number(m.get("weight"))}


def _input(st, item, producer):
    # Existence and size are only a hint. 'check' verifies the content on demand.
    owner = item.get("uid", "data")
    result = {"path": item["path"], "sha256": item.get("sha256"), "size": item.get("size"),
              "owner": owner, "run": producer["id"] if producer else None, "local": False, "published": False}
    if not producer and owner != "data":
        return result
    directory = st.run_dir(producer["id"]) if producer else st.comp.store / "data"
    try:
        f, shared, _ = blobs.recorded_file(st, owner, directory, item)
        result["local"] = f.is_file() and f.stat().st_size == item.get("size")
        result["published"] = bool(shared and shared["sha256"] == item.get("sha256"))
    except (OSError, KxError):
        pass
    return result


def _run(st, row, depth, by_uid, links, warnings):
    rid = row["id"]
    node = {**links[rid], "depth": depth,
            **{k: row[k] for k in ("hypothesis", "author", "status", "kind", "created", "git_sha", "patch", "seed")}}
    node["scores"] = [{"protocol": s["protocol_id"], "direction": s["direction"], "value": s["value"],
                       "se": s["se"], "n": s["n"]} for s in st.scores_for(rid)]
    if row["task"]:
        node["task"] = st.portable("tasks", row["task"])
    if row["status"] != "done":
        warnings.append(f"{rid} is {row['status']}. Its scores are not final results.")
    if row["kind"] == "probe":
        warnings.append(f"{rid} is a probe. Check the saved patch before relying on it.")
    recipe, weights = _recipe(row), _weights(row)
    node.update(data=recipe.get("data"), inputs=[], sources=[], predictions=None)
    if row["parent"] in links:
        node["sources"].append({**links[row["parent"]], "relation": recipe.get("action") or "parent"})
    grouped = {}
    for item in _inputs(recipe):
        uid = item.get("uid")
        src = by_uid.get(uid) if isinstance(uid, str) else None
        if uid is not None and not src:
            warnings.append(f"{rid} has a missing input run. Use kx pull to update this clone.")
            continue
        node["inputs"].append(_input(st, item, src))
        if src:
            edge = grouped.setdefault(uid, {**src, "relation": "input", "files": []})
            edge["files"].append(item["path"])
            if uid in weights:
                edge.update(relation="member", weight=weights[uid])
    node["sources"].extend(grouped.values())
    if any(not f["published"] and not f["local"] for f in node["inputs"]):
        warnings.append(f"{rid} has inputs missing here with no matching published files. Run kx check {rid}.")
    try:
        if info := predictions.metadata(row):
            files = predictions.availability(st, row, info)
            node["predictions"] = {**{k: info[k] for k in ("protocol", "metric", "score", "rows", "test_rows")},
                                   "local": all(f["local"] for f in files), "published": all(f["published"] for f in files)}
    except (KxError, OSError):
        warnings.append(f"{rid} has an unreadable prediction record. Run kx predictions {rid} --verify.")
    return node


def _related(st, roots, links):
    """Include direct derivatives of a root, even if the run was used as an input without a parent link."""
    uids = {links[k]["uid"] for k in roots}
    children = []
    for row in st.x("""SELECT id,parent,env,hypothesis,status FROM runs
                       WHERE parent IS NOT NULL OR instr(env,'"uid"')>0 ORDER BY created DESC,id"""):
        if row["id"] in roots:
            continue
        used = [i["uid"] for i in _inputs(_recipe(row)) if isinstance(i.get("uid"), str) and i["uid"] in uids]
        if row["parent"] in roots or used:
            children.append({**links[row["id"]], "hypothesis": row["hypothesis"], "status": row["status"]})
    return children


def trace(st, ref, *, depth=3):
    """Breadth-first walk with shared dependencies deduplicated and a depth boundary for long histories."""
    if not 0 <= depth <= 50:
        raise KxError("choose a depth from 0 to 50", code=2)
    subject = refs.describe(st, ref)
    table, key = subject["entity"], subject["local"]
    title = {"runs": "hypothesis", "tasks": "title", "submissions": "message", "findings": "text"}[table]
    row = st.one(f"SELECT * FROM {table} WHERE id=?", (key,))
    subject.update(title=row[title], status=row["status"])
    links = {r["id"]: _link("runs", r) for r in st.x("SELECT id,uid,origin,origin_id FROM runs")}
    by_uid = {r["uid"]: r for r in links.values()}
    findings = st.all("SELECT * FROM findings ORDER BY ts DESC,id")
    task = key if table == "tasks" else None
    if table == "runs":
        starts = [key]
    elif table == "findings":
        starts = loads(row["evidence"]) or []
    elif table == "tasks":
        starts = [r[0] for r in st.x("SELECT id FROM runs WHERE task=? ORDER BY created,id", (key,))]
        for f in findings:
            if f["task"] == key:
                starts.extend(loads(f["evidence"]) or [])
    else:
        starts = [row["run_id"]] if row["run_id"] else []
    roots = list(dict.fromkeys(r for r in starts if r in links))
    warnings = []
    if not roots:
        warnings.append("No runs are linked to this record.")
    if any(r not in links for r in starts):
        warnings.append("Some linked runs are missing. Use kx pull to update this clone.")
    if table == "findings" and row["status"] in ("withdrawn", "superseded"):
        warnings.append(f"This finding was {row['status']}. Check the review before using its conclusion.")
    queue = deque((rid, 0) for rid in roots)
    nodes = {}
    while queue:
        rid, level = queue.popleft()
        if rid in nodes:
            continue
        node = nodes[rid] = _run(st, st.get_run(rid), level, by_uid, links, warnings)
        if level < depth:
            queue.extend((edge["id"], level + 1) for edge in node["sources"])
    truncated = any(edge["id"] not in nodes for node in nodes.values() for edge in node["sources"])
    common = [{s["protocol"] for s in nodes[r]["scores"] if not s["protocol"].startswith("kaggle:")} for r in roots]
    common = sorted(set.intersection(*common)) if common else []
    if len(roots) > 1 and not common:
        warnings.append("The linked runs have no shared validation protocol. Their scores cannot be compared directly.")
    conclusions, submissions = [], []
    for f in findings:
        evidence = loads(f["evidence"]) or []
        if f["id"] == key or task and f["task"] == task or any(r in nodes for r in evidence):
            conclusions.append({**_link("findings", f), "status": f["status"], "text": f["text"],
                                "evidence": [links[r] for r in evidence if r in links]})
    for s in st.x("SELECT * FROM submissions ORDER BY created DESC,id"):
        if s["id"] == key or task and s["task"] == task or s["run_id"] in nodes:
            submissions.append({**_link("submissions", s), "run": s["run_id"],
                                **{k: s[k] for k in ("status", "public", "private", "message", "artifact", "created")}})
    return {"subject": subject, "roots": roots, "runs": list(nodes.values()), "truncated": truncated,
            "children": _related(st, set(roots), links) if roots else [], "shared_protocols": common,
            "findings": conclusions, "submissions": submissions, "warnings": list(dict.fromkeys(warnings))}
