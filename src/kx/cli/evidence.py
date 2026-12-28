"""Inspect evidence, record predictions, and preview or create aligned blends."""
from __future__ import annotations

from kx.cli import runs
from kx.cli.common import Out, S
from kx.ledger import refs
from kx.ledger.config import KxError
from kx.views.text import bold, dim, table


def _num(v):
    return "—" if v is None else f"{v:.7g}"


def cmd_evidence(a):
    from kx.runs.evidence import trace
    with S() as st:
        d = trace(st, a.ref, depth=a.depth)
    subject = d["subject"]
    lines = [bold(f"{subject['local']} · {subject['status']} · {subject['permanent']}"), subject["title"] or ""]
    for r in d["runs"]:
        prefix = "  " * r["depth"]
        lines.append(prefix + bold(f"{r['id']}  {r['status']}") + dim(f"  {r['permanent']}  {(r['git_sha'] or '')[:10]}"))
        if r["id"] != subject["local"]:
            lines.append(prefix + "  " + (r["hypothesis"] or ""))
        if r["scores"]:
            lines.append(prefix + "  " + " · ".join(f"{s['protocol']} {_num(s['value'])}" for s in r["scores"]))
        for link in r["sources"]:
            weight = " × " + _num(link["weight"]) if "weight" in link else ""
            lines.append(prefix + f"  ← {link['relation']} {link['id']}{weight}  {link['permanent']}")
        if p := r["predictions"]:
            lines.append(prefix + f"  {p['rows']:,} OOF rows · {p['test_rows']:,} test rows" +
                         (" · published" if p["published"] else " · unpublished"))
        for item in r["inputs"]:
            state = "here" if item["local"] else "published" if item["published"] else "missing"
            lines.append(prefix + dim(f"  {item['run'] or 'data'} {item['path']}  {str(item['sha256'])[:12]}  {state}"))
    if d["truncated"]:
        lines.append(dim("Use --depth to expand earlier sources."))
    for c in d["children"]:
        lines.append(f"  → {c['id']}  {c['permanent']}  {c['hypothesis'] or ''}")
    for f in d["findings"]:
        lines.append(f"  {f['id']}  {f['permanent']}  [{f['status']}] {f['text']}")
    for s in d["submissions"]:
        lines.append(f"  {s['id']}  {s['permanent']}  {s['run'] or 'external'} · {s['status']} · "
                     f"public {_num(s['public'])} · private {_num(s['private'])}")
    for w in d["warnings"]:
        lines.append("! " + w)
    return Out(d, "\n".join(lines))


def _prediction_runs(st, limit):
    from kx.runs import predictions
    if not 1 <= limit <= 1000:
        raise KxError("choose a limit from 1 to 1000", code=2)
    rows, cells = [], []
    for r in st.x("""SELECT id,uid,origin,origin_id,env,hypothesis FROM runs WHERE status='done'
                     AND instr(env,'"predictions"')>0 ORDER BY created DESC,n DESC"""):
        info = predictions.metadata(r)
        if not info:
            continue
        files = predictions.availability(st, r, info)
        ref = refs.portable("runs", r)
        local, published = (all(f[k] for f in files) for k in ("local", "published"))
        rows.append({"run": r["id"], "permanent": ref, "hypothesis": r["hypothesis"],
                     "local": local, "published": published,
                     **{k: info[k] for k in ("metric", "protocol", "score", "rows", "test_rows")}})
        state = "here + shared" if local and published else "here" if local else "shared" if published else "missing"
        cells.append([r["id"], info["protocol"], _num(info["score"]), info["rows"], info["test_rows"], state, ref])
        if len(rows) == limit:
            break
    return Out(rows, table(cells, ["run", "protocol", "score", "OOF", "test", "files", "permanent"]) if rows else
               "No completed prediction sets. Use kx predictions R --oof FILE or r.predictions(...) while training.")


def cmd_predictions(a):
    from kx.runs import predictions
    from kx.runs.tracking import Run
    with S() as st:
        options = {k: v for k, v in vars(a).items() if v is not None and (k.endswith("_col") or k in ("metric", "protocol"))}
        if not a.run:
            if a.oof or a.test or options or a.verify:
                raise KxError("choose a run to attach or verify predictions", code=2)
            return _prediction_runs(st, a.limit)
        row = st.get_run(st.resolve(a.run))
        ref = refs.portable("runs", row)
        if a.oof:
            if row["status"] != "done":
                raise KxError("attach predictions to a completed run", fix="use r.predictions(...) inside a running script")
            run = Run(st, row["id"])
            info = run.predictions(a.oof, test=a.test, **options)
            predictions.record(st, row["id"], info)
        else:
            if a.test or options:
                raise KxError("prediction input options need --oof FILE", code=2)
            info = predictions.metadata(row)
            if info is None:
                raise KxError(f"{ref} has no recorded predictions", fix=f"kx predictions {ref} --oof FILE [--test FILE]")
        files = predictions.availability(st, row, info)
        if a.verify:
            predictions.verified(st, row, info)
        result = {**info, "run": row["id"], "permanent": ref, "availability": files, "verified": a.verify}
    lines = [bold(f"{row['id']}  {info['protocol']}  {_num(info['score'])}"),
             f"{info['rows']:,} OOF rows · {len(info['breakdown'])} folds · {info['test_rows']:,} test rows",
             dim(ref), table([[fold, _num(value)] for fold, value in info["breakdown"].items()], ["fold", info["metric"]])]
    for f in files:
        lines.append(f"  {f['path']} · " + ("here" if f["local"] else "missing") +
                     (" · published" if f["published"] else ""))
    if a.verify:
        lines.append("All prediction files verified.")
    if not all(f["local"] for f in files):
        lines.append(f"kx fetch {ref} predictions")
    elif not all(f["published"] for f in files):
        lines.append(dim(f"To share the rows and labels, review them first. kx pin {ref} predictions"))
    return Out(result, "\n".join(lines))


def _blend_text(d):
    lines = [bold(f"{d['protocol']}  {_num(d['score'])}  ({d['direction']})"),
             f"{d['rows']:,} OOF rows · {d['test_rows']:,} test rows · gain {d['gain']:+.7g} vs {d['best']}",
             table([[m["run"], _num(m["weight"]), _num(m["score"])] for m in d["members"]],
                   ["member", "weight", d["metric"]]),
             table([[k, _num(v), _num(d["fold_gains"][k])] for k, v in d["breakdown"].items()],
                   ["fold", "blend", "gain"]),
             table([[p["left"], p["right"], _num(p["prediction"]), _num(p["residual"])] for p in d["pairs"]],
                   ["left", "right", "prediction r", "residual r"])]
    if d.get("run"):
        lines.append(bold(f"Saved {d['run']} · {d['permanent']}"))
        if d.get("submission"):
            lines.append("Created submission.csv locally. Nothing submitted.")
    else:
        lines.append("Preview only. To record this blend, run\n  " + d["command"])
    return "\n".join(lines)


def cmd_ensemble(a):
    from kx.runs import ensemble
    from kx.runs.progress import number
    if a.timeout is not None and (not number(a.timeout) or a.timeout <= 0):
        raise KxError("timeout must be finite and positive")
    if a.yes or a.publish:
        runs.choose_host(a)
        runs.check_publish(a)
    raw = [v for item in a.weights for v in item.split(",")] if a.weights else None
    options = []
    if a.on:
        options.extend(["--on", a.on])
    if a.timeout:
        options.extend(["--timeout", str(a.timeout)])
    if a.detach:
        options.append("--detach")
    if a.publish:
        options.append("--publish")
    with S() as st:
        if a.yes:
            from kx.guard import rules
            rules.check_host(st.comp, a.on)
            members, test = ensemble.prepare(st, a.runs, raw, oof_only=a.oof_only, fetch=True)
            if a.detach and not a.on:
                cmd = ensemble.command(members, raw, a.oof_only, a.hypothesis, options)
                return runs.detach(a, resolved=cmd)
            rid, code = ensemble.create(st, members, test, a.hypothesis, host=a.on, detach=a.detach,
                                        started=runs.on_started(a), timeout=a.timeout)
            if a.detach:
                return runs._ran(rid, code, host=a.on, detached=True, publish=a.publish)
            if code:
                raise KxError(f"ensemble run {rid} failed", fix=f"kx logs {rid}", data={"run": rid})
            result = ensemble.report(st, rid)
        else:
            result = ensemble.preview(st, a.runs, raw, oof_only=a.oof_only, hypothesis=a.hypothesis, options=options)
    return Out(result, _blend_text(result), 0 if a.yes or a.dry_run else 3)


def register(cmd, group, action):
    s = cmd("evidence", cmd_evidence, "trace a run, finding, task or submission to its sources and scores")
    s.add_argument("ref", metavar="REF", help="a local or permanent run, finding, task or submission name")
    s.add_argument("--depth", type=int, default=3, help="levels of source runs to include (default: 3)")
    s = cmd("predictions", cmd_predictions, "list, inspect or attach keyed OOF predictions to completed runs")
    s.add_argument("run", nargs="?", help="omit to list completed prediction sets")
    s.add_argument("-n", "--limit", type=int, default=30, help="number of recent prediction sets to list")
    s.add_argument("--oof", metavar="CSV", help="out-of-fold rows with id, fold, target and prediction columns")
    s.add_argument("--test", metavar="CSV", help="optional test rows with id and prediction columns")
    s.add_argument("--metric", help="auc, logloss, brier, accuracy, rmse, mse, mae or r2 (default: project metric)")
    s.add_argument("--protocol", help="additional validation scheme name or fingerprint, used for compatibility")
    for option in ("id", "fold", "target", "prediction"):
        s.add_argument(f"--{option}-col", help=f"input column name (default: {option})")
    s.add_argument("--test-prediction-col", help="prediction column in the test CSV if different")
    s.add_argument("--submission-col", help="output prediction column for blends (default: target column name)")
    s.add_argument("--verify", action="store_true", help="check the local bytes against the recorded hashes")
    s = cmd("ensemble", cmd_ensemble, "preview a weighted blend with per-fold gains and model correlations")
    s.add_argument("runs", nargs="+", metavar="RUN")
    s.add_argument("--weights", nargs="+", metavar="W", help="one positive weight per member (default: equal)")
    s.add_argument("--oof-only", action="store_true", help="skip test predictions and submission file")
    s.add_argument("-H", "--hypothesis", help="description for the saved blend")
    runs.execution_flags(s)
    confirm = s.add_mutually_exclusive_group()
    confirm.add_argument("--dry-run", action="store_true", help="offline preview with exit status 0")
    confirm.add_argument("--yes", action="store_true", help="fetch missing inputs and save a new tracked run")
