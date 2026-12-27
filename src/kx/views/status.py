"""`kx status`: what is going on and what needs you. `kx context`: what an agent reads before it starts."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from kx.board import decide, findings, tasks
from kx.guard import budgets
from kx.kaggle import competition, ladder, submit
from kx.ledger.store import Store, age_s, loads, parse_ts
from kx.runs.protocol import CHURN_DAYS, CHURN_VERSIONS, churn, ranking, reference
from kx.views.text import ago, bold, dim, dur, num, score, table, trunc, width

NEEDS_SYNC_S = 12 * 3600


def cutoff(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _deadline(store: Store) -> dict:
    c = ((competition.load_cached(store.comp) or {}).get("competition") or {})
    d = parse_ts(c.get("deadline"))
    days = None if d is None else (d - datetime.now(timezone.utc)).total_seconds() / 86400
    return {"deadline": c.get("deadline"), "days_left": None if days is None else round(days, 1)}


def _run_line(store: Store, r) -> dict:
    from kx.runs.progress import snapshot
    from kx.remote import execute, jobs
    snap = snapshot(store, r)
    p = snap["progress"]
    return {"run": r["id"], "task": r["task"], "author": r["author"], "hypothesis": r["hypothesis"],
            "elapsed_s": age_s(r["created"]), "heartbeat_age_s": age_s(r["heartbeat"]),
            "percent": p.get("percent"), "eta_s": p.get("eta_s"), "phase": p.get("phase") if p.get("total") else None,
            "host": remote_host(store, r), "job": jobs.describe(store, r, execute.info(store, r["id"]))}


def remote_host(store: Store, r) -> str | None:
    """The host a run ran on with kx exec --on (None for a run on this machine)."""
    from kx.remote import jobs
    if r["host"] and (jobs.metadata(r) or (store.run_dir(r["id"]) / "remote.json").is_file()):
        return r["host"]
    return None


def needs_you(store: Store) -> list[dict]:
    from kx.ledger.reconcile import conflicted_tasks
    out = []
    count = store.one("SELECT count(*) FROM kx_conflicts")[0]
    blocked = conflicted_tasks(store) if count else set()
    if count:
        out.append({"kind": "history_conflict", "ref": None, "age_s": None,
                    "what": f"{count} conflicting edit(s) in shared history", "fix": "kx history conflicts"})
    for r, why in store.stale_runs():
        out.append({"kind": "dead_run", "ref": r["id"], "age_s": age_s(r["created"]),
                    "what": f"{r['id']} is marked running but {why}", "fix": "kx reap"})
    from kx.remote import execute as remote
    for r, inf, a in remote.stale(store):
        out.append({"kind": "remote_run", "ref": r["id"], "age_s": age_s(r["created"]),
                    "what": f"{r['id']} runs on {inf['host']}; not copied back for {dur(a)} (nothing is recorded until then)",
                    "fix": f"kx remote sync  (or kx remote follow {r['id']})"})
    for s in store.all("SELECT * FROM submissions WHERE status IN ('inflight','unknown')"):
        out.append({"kind": "uncertain_submission", "ref": s['id'], "age_s": age_s(s["created"]),
                    "what": f"{s['id']} was sent but kx does not know whether Kaggle got it", "fix": "kx sync"})
    for s in store.all("SELECT * FROM submissions WHERE status='error' AND created >= ?", (cutoff(days=3),)):
        out.append({"kind": "failed_submission", "ref": s['id'], "age_s": age_s(s["created"]),
                    "what": f"{s['id']} ({s['run_id'] if s['run_id'] else 'external'}) failed on Kaggle: "
                            f"{s['error'] or 'no reason given'}", "fix": "kx subs"})
    for t in tasks.listing(store):
        if t["uid"] in blocked:
            continue
        on = t["waiting_on"] or ""
        if t["status"] == "waiting" and (why := tasks.waiting_resolved(store, t)):
            who = decide.resumer(store, t["id"])
            out.append({"kind": "resume_task", "ref": t['id'], "age_s": age_s(t["updated"]),
                        "what": f"{t['id']} can go on: {why}" if decide.resolved(on) is not None
                        else f"{t['id']} waited for {on}: {why}, it can go on",
                        "fix": f"kx spawn {t['id']} -w {who}" if who else f"kx task start {t['id']}  (or kx spawn {t['id']} ...)"})
        elif decide.asks_person(t):  # a worker's `kx submit ... --yes`, or a question: kx approve / kx answer
            argv = decide.command(on)
            out.append({"kind": "task_waits_on_you", "ref": t['id'], "age_s": age_s(t["updated"]),
                        "what": f"{t['id']} waits on you: " + (decide.describe(argv, (t["owner"] or "").split("@")[0] or None) if argv else on),
                        "asker": (t["owner"] or "").split("@")[0] or None, "command": on if on.startswith("kx ") else None,
                        "fix": on if on.startswith("kx ") else f'kx answer {t["id"]} "..."'})
    for w in store.all("SELECT w.* FROM workers w LEFT JOIN tasks t ON t.id=w.task WHERE w.finished IS NOT NULL "
                       "AND w.finished >= ? AND COALESCE(w.stop, '') != 'asked' AND (w.code != 0 OR w.stop IS NOT NULL) "
                       "AND COALESCE(t.status, '') NOT IN ('done', 'dropped') "
                       "AND NOT EXISTS (SELECT 1 FROM workers w2 WHERE w2.task=w.task AND w2.started > w.started) "
                       "ORDER BY w.finished DESC LIMIT 5", (cutoff(days=1),)):
        out.append({"kind": "worker_failed", "ref": w["id"], "task": w["task"], "age_s": age_s(w["finished"]),
                    "what": f"worker {w['agent']} on {w['task']} ended " + (f"(stopped: {w['stop']})" if w["stop"] else f"with exit {w['code']}"),
                    "fix": f"kx workers --show {w['id']}"})
    from kx.ledger.sync import LOST_KEEP_S
    for x in store.setting("lost_claims") or []:
        t = store.one("SELECT owner, status FROM tasks WHERE id=?", (x["task"],))
        if t is None or t["owner"] == x["was"] or (age_s(x["at"]) or 0) > LOST_KEEP_S:
            continue
        w = store.one("SELECT id FROM workers WHERE task=? AND finished IS NULL ORDER BY started DESC LIMIT 1", (x["task"],))
        out.append({"kind": "lost_claim", "ref": x["task"], "age_s": age_s(x["at"]),
                    "what": (f"{x['task']} is {t['status']} by {x['now']}" if t["status"] in ("done", "dropped") else
                             f"{x['task']} was claimed by {x['now'] or 'nobody (reopened)'} before {x['was']}")
                            + " (kx sync): work on it here is not counted as the task's",
                    "fix": f"kx stop {w['id']}" if w else f"kx task show {x['task']}"})
    for t in store.all("SELECT * FROM tasks WHERE status='done' AND worktree IS NOT NULL ORDER BY updated DESC LIMIT 5"):
        out.append({"kind": "unmerged_task", "ref": t['id'], "age_s": age_s(t["updated"]),
                    "what": f"{t['id']} is done; its branch {t['branch']} is not merged", "fix": f"kx task merge {t['id']}"})
    synced = store.setting("synced")
    open_subs = store.one("SELECT COUNT(*) FROM submissions WHERE status IN ('submitted','pending','running')")[0]
    if open_subs and (synced is None or (age_s(synced) or 0) > NEEDS_SYNC_S):
        out.append({"kind": "sync", "ref": None, "age_s": age_s(synced),
                    "what": f"{open_subs} submission(s) still pending on Kaggle; last sync {ago(synced) if synced else 'never'} ago",
                    "fix": "kx sync"})
    ref = reference(store)
    if ref["source"] == "inferred":
        out.append({"kind": "no_reference", "ref": None, "protocol": ref["name"], "age_s": None,
                    "what": f"no reference protocol set: ranking under '{ref['name']}' (the most used lately)",
                    "fix": f"kx protocol use {ref['name']}  (kx protocol list)"})
    # one line per kind, whatever the count: advice must not bury what needs you
    if old := tasks.stale(store):
        refs = [t["id"] for t in old]
        out.append({"kind": "stale_task", "ref": refs[0], "refs": refs, "age_s": min(age_s(t["last"]) or 0 for t in old),
                    "what": (f"{refs[0]} has" if len(refs) == 1 else f"{len(refs)} tasks have") + " been active with "
                            f"nothing new for over {tasks.STALE_DAYS} days: {', '.join(refs[:8])}"
                            + (" ..." if len(refs) > 8 else ""),
                    "fix": "kx task done / wait / reopen each (kx task show T<n>)"})
    if shaken := findings.shaken(store):
        refs = list(dict.fromkeys(x["finding"] for x in shaken))
        out.append({"kind": "finding_evidence", "ref": refs[0], "refs": refs, "age_s": None,
                    "what": (f"{refs[0]} rests" if len(refs) == 1 else f"{len(refs)} findings rest") + " on runs that "
                            f"failed after they were written: " + ", ".join(f"{x['finding']} ({x['run']})" for x in shaken[:6])
                            + (" ..." if len(shaken) > 6 else ""),
                    "fix": "kx finding show F<n>: withdraw or supersede the ones that no longer hold"})
    if split := churn(store):
        out.append({"kind": "protocol_churn", "ref": split[0]["name"], "refs": [c["name"] for c in split], "age_s": None,
                    "what": f"{len(split)} protocol(s) got {CHURN_VERSIONS}+ versions in {CHURN_DAYS} days, splitting their "
                            "scores into groups that do not compare: " + "; ".join(
                                f"{c['name']} ({c['new_versions']}, changing {', '.join(c['changing'][:3])})" for c in split[:3])
                            + (" ..." if len(split) > 3 else ""),
                    "fix": "keep run settings in config=, not in kx.Protocol(...); kx protocol list"})
    from kx.guard import rules
    if (u := rules.usage(store.comp)) and u["left_gb"] <= 0.05 * u["max_gb"]:
        out.append({"kind": "storage", "ref": None, "age_s": None,
                    "what": f"the store holds {u['used_gb']:g} of its {u['max_gb']:g} GB (storage.max_gb)"
                            + (": new runs are refused" if u["left_gb"] <= 0 else ""),
                    "fix": "kx gc  (or raise storage.max_gb)"})
    for b in budgets.report(store):
        if b["left"] <= 0:
            out.append({"kind": "budget", "ref": b["key"], "age_s": None,
                        "what": f"budget {b['scope']} {b['key']} is used up ({budgets.fmt(b['metric'], b['used'])}/"
                                f"{budgets.fmt(b['metric'], b['cap'])}); {b['frees_up']}", "fix": "kx budget"})
    from kx.views import actions
    return actions.decorate(store, out)


def results(store: Store, top: int = 3, recent: int = 3) -> dict:
    ref = reference(store)
    out = {"reference": ref, "best": [], "recent": [], "side": 0}
    if ref["id"]:
        for r in ranking(store, ref["id"], top):
            out["best"].append({"run": r["id"], "value": r["value"], "se": r["se"], "n": r["n"],
                                "hypothesis": r["hypothesis"], "task": r["task"], "created": r["created"]})
    seen = set()
    for r in store.all("SELECT r.id, r.hypothesis, r.created, r.task, s.protocol_id, s.value, s.se FROM runs r "
                       "JOIN scores s ON s.run_id=r.id WHERE r.status='done' AND s.protocol_id NOT LIKE 'kaggle:%' "
                       "ORDER BY r.n DESC, r.id DESC, (s.protocol_id = ?) DESC LIMIT ?", (ref["id"] or "", recent * 3)):
        if r["id"] in seen or len(seen) >= recent:
            continue
        seen.add(r["id"])
        out["recent"].append({"run": r["id"], "protocol": r["protocol_id"], "value": r["value"], "se": r["se"],
                              "hypothesis": r["hypothesis"], "reference": r["protocol_id"] == ref["id"]})
    if ref["name"]:
        out["side"] = store.one("SELECT COUNT(DISTINCT name) FROM protocols WHERE name != ? AND id NOT LIKE 'kaggle:%'",
                                (ref["name"],))[0]
    return out


def submissions_summary(store: Store, n: int = 3) -> dict:
    subs = []
    us = ladder.our_name(store) if store.comp.kind == "simulation" else None
    for s in store.all("SELECT * FROM submissions ORDER BY created DESC, n DESC LIMIT ?", (n,)):
        d = {"id": s['id'], "run": s["run_id"] if s["run_id"] else None, "status": s["status"],
             "public": s["public"], "created": s["created"], "episodes": s["episodes"], "error": s["error"]}
        if store.comp.kind == "simulation":
            g = ladder.summary(store, s["id"], us)
            if g and g.get("winrate") is not None:
                d["winrate"], d["decided"] = g["winrate"], g["win"] + g["loss"] + g["tie"]
        subs.append(d)
    lb = store.one("SELECT * FROM lb_snapshots ORDER BY ts DESC LIMIT 1")
    return {"recent": subs, "slots": submit.slots(store), "lb": dict(lb) if lb else None, "synced": store.setting("synced")}


def status(store: Store, *, sharing=True) -> dict:
    from kx.ledger import share
    comp = store.comp
    running = [_run_line(store, r) for r in store.all("SELECT * FROM runs WHERE status='running' ORDER BY n, id")]
    from kx.workers.spawn import live
    workers = live(store)
    board = tasks.listing(store)
    counts = {s: sum(t["status"] == s for t in board) for s in ("active", "waiting", "open")}
    ready = [t for t in board if t["status"] == "open" and not t["blocked_by"]]
    sharing_info = {}
    if sharing:
        info = share.summary(store)
        sharing_info["sharing"] = {**info, "summary": sharing_line(info)}
    return {
        "competition": {"slug": comp.slug, "kind": comp.kind, "mode": comp.mode, "metric": comp.metric,
                        "direction": comp.direction, **_deadline(store)},
        "needs_you": needs_you(store),
        **sharing_info,
        "running": {"runs": running, "workers": workers},
        "tasks": {"counts": counts, "active": [t for t in board if t["status"] in ("active", "waiting")],
                  "ready": ready[:5]},
        "results": results(store),
        "submissions": submissions_summary(store),
        "budgets": budgets.report(store),
    }


def header(c: dict) -> str:
    left = f" · {c['days_left']:.0f} days left" if c.get("days_left") is not None and c["days_left"] >= 0 else \
        (" · ended" if c.get("days_left") is not None else "")
    name = c["slug"] if c.get("folder") in (None, c["slug"]) else f"{c['folder']} ({c['slug']})"
    return bold(name) + dim(f" · {c['kind']}/{c['mode']} · {c['metric']} ({c['direction']}){left}")


def sharing_line(d: dict) -> str:
    if "error" in d:
        return d["error"] + (f" · {d['fix']}" if d.get("fix") else "")
    files = d["storage"]
    parts = [f"{d['pending']} unpublished records"]
    if d["conflicts"]:
        parts.append(f"{d['conflicts']} conflicts")
    if files["pending"]:
        parts.append(f"{files['pending']} pending pins ({files['pending_bytes']:,} bytes)")
    if files.get("error"):
        parts.append(files["error"])
    elif files["pending"] and not files["remote"]:
        parts.append("set KX_STORAGE before pushing files")
    if files["missing"]:
        parts.append(f"{files['missing']} files missing here")
    if files["unshared_submissions"]:
        parts.append(f"{files['unshared_submissions']} unshared submissions")
    return " · ".join(parts)


def render_status(st: dict, short: bool = False) -> str:
    W = width()
    out = [header(st["competition"]), bold("SHARING") + "  " + st["sharing"]["summary"], ""]
    nyou = st["needs_you"]
    out.append(bold("NEEDS YOU") if nyou else bold("NEEDS YOU") + dim("  nothing"))
    for x in nyou:
        age = f" · {dur(x['age_s'])}" if x.get("age_s") is not None else ""
        out.append(f"  {trunc(x['what'], W - 6)}{dim(age)}")
        out.append(dim(f"      {x['fix']}"))
    if short:
        r = st["running"]
        c = st["tasks"]["counts"]
        out.append(dim(f"  {len(r['runs'])} run(s) and {len(r['workers'])} worker(s) running · tasks: "
                       f"{c['active']} active, {c['waiting']} waiting, {c['open']} open"))
        return "\n".join(out)
    out.append("")
    runs, workers = st["running"]["runs"], st["running"]["workers"]
    out.append(bold("RUNNING") + ("" if runs or workers else dim("  nothing")))
    rows = []
    for r in runs:
        prog = (f"{r['percent']:.0f}%" if r["percent"] is not None else "") + (f" eta {dur(r['eta_s'])}" if r["eta_s"] else "")
        who = r["author"] + (f" @{r['host']}" if r.get("host") else "")
        rows.append([r["run"], dur(r["elapsed_s"]), prog, r['task'] if r["task"] else "", who, r["hypothesis"]])
    for w in workers:
        rows.append([w["id"][:8], dur(age_s(w["started"])), f"{(w['tokens_in'] or 0) + (w['tokens_out'] or 0):,} tok",
                     w['task'] if w["task"] else "", f"worker {w['agent']}", w["last_action"] or ""])
    if rows:
        out.append(table(rows, indent=2))
    out.append("")
    c = st["tasks"]["counts"]
    out.append(bold("TASKS") + dim(f"  {c['active']} active · {c['waiting']} waiting · {c['open']} open"))
    trows = []
    for t in st["tasks"]["active"]:
        what = decide.waits(t) if t["status"] == "waiting" else (t["last_note"]["text"] if t["last_note"] else "")
        trows.append([t['id'], t["status"], t["owner"] or "", trunc(t["title"], 50), what])
    for t in st["tasks"]["ready"]:
        trows.append([t['id'], "ready", f"p{t['priority']}", trunc(t["title"], 50), ""])
    if trows:
        out.append(table(trows, indent=2))
    out.append("")
    res = st["results"]
    ref = res["reference"]
    if ref["id"]:
        side = f" · {res['side']} side protocol(s)" if res["side"] else ""
        out.append(bold("RESULTS") + dim(f"  reference {ref['id']} ({ref['source']}){side}"))
        rows = [[f"#{i + 1}", b["run"], score(b["value"], b["se"]), b['task'] if b["task"] else "", b["hypothesis"]]
                for i, b in enumerate(res["best"])]
        rows += [["new", x["run"], score(x["value"], x["se"]), "" if x["reference"] else x["protocol"], x["hypothesis"]]
                 for x in res["recent"] if x["run"] not in {b["run"] for b in res["best"]}]
        if rows:
            out.append(table(rows, indent=2))
    else:
        out.append(bold("RESULTS") + dim("  no scored runs yet"))
    out.append("")
    sub = st["submissions"]
    sl = sub["slots"]
    lb = sub["lb"]
    head = f"  {sl['used']}/{sl['limit']} today" if sl["limit"] else ""
    if lb and lb.get("our_rank"):
        head += f" · rank {lb['our_rank']}/{lb['n_teams']} ({ago(lb['ts'])} ago)"
    out.append(bold("SUBMISSIONS") + dim(head))
    rows = []
    for s in sub["recent"]:
        extra = ""
        if s.get("winrate") is not None:
            extra = f"{s['decided']} games, {s['winrate'] * 100:.1f}% won"
        elif s.get("error"):
            extra = s["error"]
        rows.append([s["id"], s["run"] or "external", s["status"] or "", num(s["public"]), ago(s["created"]) + " ago", extra])
    if rows:
        out.append(table(rows, indent=2))
    b = [x for x in st["budgets"] if x["cap"]]
    if b:
        out.append("")
        out.append(bold("BUDGETS"))
        out.append(table([[x["scope"], x["key"], f"{budgets.fmt(x['metric'], x['used'])} / {budgets.fmt(x['metric'], x['cap'])}",
                           x["frees_up"]] for x in b], indent=2))
    return "\n".join(out).rstrip() + "\n"


# -- context: what an agent reads first ------------------------------------------------------------------------------

RULES = [
    "Record every experiment with kx: `kx exec -H \"hypothesis\" -- cmd` or `with kx.run(...) as r:` in Python. "
    "Commit first: experiments refuse uncommitted code (`--probe` / kind='probe' saves the patch instead).",
    "Score under the reference protocol so runs are ranked; a new protocol name is only a side evaluation.",
    "`kx search WORDS` before trying an idea; record conclusions as findings (`kx finding add TEXT --evidence rN --tag T`), "
    "negative ones too.",
    "Submissions and kernel/dataset pushes show a preview and need --yes. Ask the person you work for before passing it; "
    "a worker's request goes to them instead (exit 3).",
    "To wait for a run, a metric (`--until 'val_auc>=0.9'`), a submission's score or a kernel, run `kx wait rN|SN|kernel:rN` "
    "(in the background if you can; else in the foreground with a long --timeout: it returns early on failure or "
    "stall, and on timeout says where each run is) instead of polling or reading its logs; start runs with "
    "`kx exec --detach` to wait on them.",
    "Read results with `kx runs R1 R2 ... --cols score,config.x,metric,FILE.json:path` and `kx compare BASE R1 R2 ...`, "
    "not with code over run files.",
    "Exit codes: 0 ok · 1 error (read the fix: line) · 3 needs confirmation · 4 over a budget or limit · 5 not comparable "
    "· 6 kx wait: it can no longer happen. Every command takes --json.",
]


def context(store: Store, actor, task_id: str | None = None) -> dict:
    st = status(store, sharing=False)
    t = None
    if task_id:
        try:
            t = tasks.get(store, task_id)
            t["notes"] = tasks.notes(store, task_id, limit=8)
            t["blocked_by"] = tasks.blockers(store, t)
        except Exception:  # noqa: BLE001 - a bad KX_TASK must not break the context
            t = None
    ref = st["results"]["reference"]
    how = None
    if ref["id"]:
        row = store.one("SELECT r.command FROM runs r JOIN scores s ON s.run_id=r.id WHERE s.protocol_id=? "
                        "ORDER BY r.n DESC, r.id DESC LIMIT 1", (ref["id"],))
        if row and row["command"]:
            try:
                how = " ".join(json.loads(row["command"]))
            except (ValueError, TypeError):
                how = row["command"]
        spec = store.one("SELECT spec, noise FROM protocols WHERE id=?", (ref["id"],))
        ref = {**ref, "spec": loads(spec["spec"]) if spec else None, "scored_by": how}
    return {
        "you": {"name": actor.name, "worker": actor.worker},
        "competition": st["competition"],
        "scoring": list(store.comp.scoring.guidance[:3]),
        "task": t,
        "reference": ref,
        "best": st["results"]["best"],
        "recent": st["results"]["recent"],
        "submissions": st["submissions"]["recent"],
        "slots": st["submissions"]["slots"],
        "tasks": [{"id": x['id'], "status": x["status"], "title": x["title"], "owner": x["owner"]}
                  for x in tasks.listing(store)][:10],
        "findings": [{"id": f['id'], "status": f["status"], "tags": f["tags"], "text": f["text"]}
                     for f in findings.listing(store, limit=8)],
        "needs_you": st["needs_you"] if not actor.worker else [],
        "from_person": person_notes(store),
        "rules": RULES + project_rules(store.comp),
    }


PERSON_DAYS = 7


def person_notes(store: Store, n: int = 6) -> list[dict]:
    """The latest notes on runs and tasks by the person (or the agent they talk to), not by workers or kx: how they
    steer whoever starts next. A run's notes count once it has ended (before, they are the run's own, r.note)."""
    agents = list(store.comp.workers) + ["kx"]
    marks = ",".join("?" * len(agents))
    rows = store.all(f"SELECT task ref, ts, author, text FROM task_notes WHERE ts >= ? AND COALESCE(author, '') "
                     f"NOT IN ({marks}) UNION ALL SELECT n.run_id, n.ts, n.author, n.text FROM notes n "
                     f"JOIN runs r ON r.id=n.run_id WHERE n.ts >= ? AND n.ts > r.finished AND n.text NOT LIKE 'kx %' "
                     f"AND COALESCE(n.author, '') NOT IN ({marks}) ORDER BY ts DESC LIMIT ?",
                     (cutoff(PERSON_DAYS), *agents, cutoff(PERSON_DAYS), *agents, n))
    return [dict(r) for r in rows]


def project_rules(comp) -> list[str]:
    """comp.yaml runs: and storage:, said in the rules an agent reads."""
    from kx.guard import rules
    out = []
    if on := rules.run_hosts(comp):
        out.append(f"This project's runs happen on {', '.join(on)} only (comp.yaml runs.on): `kx exec` sends them to "
                   f"{on[0]} unless you pass `--on` another of them; nothing runs on this machine.")
    if rules.keep_here(comp):
        out.append("Every file a remote run makes comes back here when it ends and its copy on the host is deleted "
                   "(storage.keep: here).")
    if u := rules.usage(comp):
        out.append(f"The store may hold {u['max_gb']:g} GB (storage.max_gb), {u['used_gb']:g} GB used: a run or a "
                   "download over that is refused; `kx gc` previews what it can free.")
    return out


def render_context(cx: dict) -> str:
    c = cx["competition"]
    out = [f"# kx context: {c['slug']}", ""]
    who = f"worker {cx['you']['name']}" if cx["you"]["worker"] else f"{cx['you']['name']} (or the agent they work with)"
    left = f", {c['days_left']:.0f} days left" if c.get("days_left") is not None and c["days_left"] >= 0 else ""
    out.append(f"You: {who}. Competition: {c['kind']} submissions, mode {c['mode']}, metric {c['metric']} ({c['direction']}){left}.")
    out += [f"- {g}" for g in cx["scoring"]]
    t = cx["task"]
    if t:
        out += ["", f"## Your task: {t['id']} {t['title']} ({t['status']})"]
        if t.get("body"):
            out.append(trunc(t["body"], 1200))
        if t.get("blocked_by"):
            out.append(f"Depends on, not done yet: {', '.join(t['blocked_by'])}")
        for n in t.get("notes") or []:
            out.append(f"- {ago(n['ts'])} ago, {n['author']}: {trunc(n['text'], 200)}")
        out.append(f"Progress: `kx task note {t['id']} \"...\"`. Finish: `kx task done {t['id']} --result "
                   f"positive|negative|inconclusive --outcome \"what was learned\"`, or `kx task wait {t['id']} --on WHAT`.")
    ref = cx["reference"]
    out += ["", "## Results"]
    if ref.get("id"):
        out.append(f"Reference protocol {ref['id']} ({ref['source']}). Spec: {trunc(json.dumps(ref.get('spec')), 300)}")
        if ref.get("scored_by"):
            out.append(f"Last scored by: {trunc(ref['scored_by'], 200)}")
        for i, b in enumerate(cx["best"]):
            out.append(f"{i + 1}. {b['run']} {score(b['value'], b['se'])}  {trunc(b['hypothesis'], 110)}")
    else:
        out.append("No scored runs yet: define the evaluation protocol first (kx.Protocol in the eval code).")
    for x in cx["recent"]:
        if x["run"] not in {b["run"] for b in cx["best"]}:
            out.append(f"recent: {x['run']} {score(x['value'], x['se'])} under {x['protocol']}  {trunc(x['hypothesis'], 90)}")
    if cx["submissions"]:
        sl = cx["slots"]
        out += ["", "## Submissions" + (f" ({sl['used']}/{sl['limit']} today)" if sl["limit"] else "")]
        for s in cx["submissions"]:
            extra = f", {s['decided']} games {s['winrate'] * 100:.1f}% won" if s.get("winrate") is not None else ""
            out.append(f"- {s['id']} {s['run'] or 'external'}: {s['status']}, public {num(s['public'])}{extra}, {ago(s['created'])} ago")
    if cx["tasks"]:
        out += ["", "## Open tasks"]
        out += [f"- {x['id']} [{x['status']}{', ' + x['owner'] if x['owner'] else ''}] {trunc(x['title'], 100)}" for x in cx["tasks"]]
    if cx["findings"]:
        out += ["", "## Recent findings (kx finding show F<n> for the full text)"]
        out += [f"- {f['id']} [{f['status']}{'; ' + ','.join(f['tags']) if f['tags'] else ''}] {trunc(f['text'], 180)}"
                for f in cx["findings"]]
    if cx.get("from_person"):
        out += ["", "## Latest notes from the person (and the agent they talk to)"]
        out += [f"- {ago(x['ts'])} ago on {x['ref']}: {trunc(x['text'], 240)}" for x in cx["from_person"]]
    if cx["needs_you"]:
        out += ["", "## Waiting on the person driving"]
        out += [f"- {trunc(x['what'], 160)}  ({x['fix']})" for x in cx["needs_you"]]
    out += ["", "## Rules"] + [f"- {r}" for r in cx["rules"]]
    return "\n".join(out).rstrip() + "\n"
