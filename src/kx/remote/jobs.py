"""Portable job receipts. Only an explicit attachment turns one into a local connection."""

from __future__ import annotations

import json
import re
import shlex

from kx.guard import actors, rules
from kx.ledger import blobs, refs
from kx.ledger.config import KxError
from kx.ledger.store import age_s, entity_key, loads, parse_ts
from kx.remote import hosts
from kx.runs.progress import number


def receipt(comp, row, inf, timeout):
    """No connection parameters, absolute paths, host environment, tokens or process controls on the wire."""
    return {"version": 1, "slug": comp.slug, "uid": row["uid"], "git_sha": row["git_sha"],
            "kind": inf["kind"], "host": inf["host"], "launched": inf["launched"],
            "data_version": inf["data_version"], "usd_per_hour": inf["usd_per_hour"], "timeout": timeout}


def metadata(row):
    try:
        env = loads(row["env"])
    except (ValueError, TypeError):
        return None
    job = env.get("job") if isinstance(env, dict) else None
    return job if isinstance(job, dict) else None


def attach(st, ref, host_name):
    """Bind the chosen local host to the original UID. Never follow an address or path read from Git."""
    from kx.remote import execute
    actors.not_worker("attaching to a remote job")
    row = st.get_run(st.resolve(ref))
    job = metadata(row)
    if not job or job.get("version") != 1:
        raise KxError(f"{row['id']} has no portable job receipt", fix="collect this run on the original machine")
    if job.get("kind") != "ssh":
        raise KxError("Colab runtimes belong to their launching session", fix="use the original machine to collect it")
    rules.check_host(st.comp, host_name)
    host = hosts.get(host_name, st.comp)
    if host.kind != "ssh":
        raise KxError("attach needs an SSH host or local executor")
    slug, uid = st.comp.slug, row["uid"]
    original = entity_key("runs", row["origin_id"], row["name"])
    rate = job.get("usd_per_hour")
    if (job.get("uid") != uid or job.get("slug") != slug or job.get("git_sha") != row["git_sha"]
            or job.get("host") != row["host"] or not parse_ts(job.get("launched"))
            or not re.fullmatch(r"[a-f0-9]{32}", uid) or not re.fullmatch(r"r\d+(-[a-z]+){2,}", original)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", slug)
            or not number(rate) or rate < 0):
        raise KxError(f"invalid job receipt for {row['id']}")
    path = execute._where(host, slug, f"{original}-{uid}")["path"]
    try:
        # The receipt is outside out/, so attaching never mistakes a partial output for the job identity.
        remote = json.loads(host.transport.read(f"{path}/job.json") or "null")
    except (ValueError, OSError) as exc:
        raise KxError(f"cannot verify the job on {host.name}: {exc}") from None
    if remote != {key: value for key, value in job.items() if key != "result"}:
        raise KxError(f"no matching job receipt on {host.name} for {row['id']}",
                      fix="check the host and its job directory, or kx pull if results were already collected")
    current = execute.info(st, row["id"]) or {}
    if current and current.get("job_uid") != uid:
        raise KxError("this folder already has an unrelated remote job")
    if current and not execute.ours(st, row, current):
        current = {}
    for key in ("host_copy", "sync_error"):
        current.pop(key, None)
    inf = {**current, "host": host.name, "kind": host.kind, "ssh": host.ssh, "ssh_opts": host.ssh_opts,
           "local": host.local, "dir": host.dir, "path": path, "sha": row["git_sha"], "job_uid": uid,
           "usd_per_hour": rate, "launched": job["launched"], "synced": current.get("synced"),
           "data_version": job.get("data_version"), "attached_by": st.origin}
    directory = st.run_dir(row["id"])
    if directory.is_symlink() or (directory / execute.INFO).is_symlink():
        raise KxError("refusing a symlink in the local job directory")
    directory.mkdir(parents=True, exist_ok=True)
    execute._save(directory, inf)
    return row["id"]


def describe(st, row, inf):
    """One offline view for jobs, show and the dashboard. Connections remain local."""
    job = metadata(row) or {}
    if not job and not inf:
        return None
    from kx.remote import execute
    inf = inf or {}
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    active = row["status"] == "running"
    connected = bool(inf.get("path") and execute.ours(st, row, inf) and inf.get("host_copy") not in ("lost", "removed"))
    host = inf.get("host") or row["host"]
    launched = job.get("launched") or inf.get("launched") or row["created"]
    state = row["status"]
    if active and not connected:
        state = "elsewhere"
    elif active and inf.get("sync_error"):
        state = "unreachable"
    elif active and (age_s(inf.get("synced") or launched) or 0) > execute.SYNC_STALE_S:
        state = "stale"
    elif not active and result.get("reason"):
        state = result["reason"]
    ref = refs.portable("runs", row)
    can_attach = bool(job.get("kind") == "ssh" and job.get("version") == 1 and
                      (not inf or not execute.ours(st, row, inf)))
    if can_attach:
        action = shlex.join(["kx", "remote", "attach", ref, "--on", str(row["host"])])
    elif connected and (active or not inf.get("synced")):
        action = shlex.join(["kx", "remote", "sync", ref])
    elif active:
        action = "kx pull"
    else:
        action = shlex.join(["kx", "rerun" if row["status"] == "failed" else "show", ref])
    return {"run": row["id"], "permanent": ref, "uid": row["uid"], "host": host, "status": row["status"],
            "state": state, "kind": job.get("kind", inf.get("kind")), "attached": connected,
            "can_attach": can_attach, "launched": launched, "synced": inf.get("synced"), "finished": row["finished"],
            "exit": result.get("exit", inf.get("exit")), "hours": result.get("hours", inf.get("hours")),
            "cost_usd": result.get("cost_usd"), "error": inf.get("sync_error") if active else row["error"],
            "hypothesis": row["hypothesis"], "next": action}


def listing(st, *, active=False, host=None, limit=30):
    from kx.remote import execute
    from kx.runs.progress import snapshot
    if not 1 <= limit <= 1000:
        raise KxError("choose a limit from 1 to 1000", code=2)
    where = "WHERE status='running'" if active else ""
    rows = st.x(f"SELECT * FROM runs {where} ORDER BY status='running' DESC, created DESC, n DESC")
    out = []
    for row in rows:
        job = describe(st, row, execute.info(st, row["id"]))
        if job and (not host or job["host"] == host):
            if row["status"] == "running":
                job["progress"] = snapshot(st, row)["progress"]
            out.append(job)
            if len(out) >= limit:
                break
    return out


def logs(st, ref, lines, stream):
    """Read bounded tails. No connection or implicit download when viewing a log."""
    if not 1 <= lines <= 10000:
        raise KxError("choose 1 to 10000 lines", code=2)
    row = st.get_run(st.resolve(ref))
    out = {}
    for key in ("stdout", "stderr") if stream == "both" else (stream,):
        path = blobs.safe(st.run_dir(row["id"]), key + ".log")
        if not path.is_file():
            continue
        with path.open("rb") as f:
            size = f.seek(0, 2)
            offset = max(0, size - 1024 * 1024)
            f.seek(offset)
            text = f.read(1024 * 1024).decode(errors="replace").splitlines()
        out[key] = {"lines": text[-lines:], "truncated": bool(offset or len(text) > lines)}
    permanent = refs.portable("runs", row)
    if not out:
        from kx.remote import execute
        job = describe(st, row, execute.info(st, row["id"]))
        paths = "stdout.log stderr.log" if stream == "both" else f"{stream}.log"
        hint = job["next"] if job and (job["can_attach"] or row["status"] == "running") else f"kx fetch {permanent} {paths}"
        label = "logs" if stream == "both" else f"{stream} log"
        raise KxError(f"no {label} here for {row['id']}", fix=hint)
    return {"run": row["id"], "permanent": permanent, "streams": out}


def record_result(st, row, result):
    """Use one charge per execution, even if a different clone is the first to publish it."""
    from kx.ledger.store import dumps
    if result["cost_usd"]:
        st.insert("usage", {"uid": f"job_{row['uid']}_cost", "ts": result["finished"], "actor": row["author"],
                            "writer": row["writer"], "metric": "cloud_usd", "amount": result["cost_usd"],
                            "ref": row["id"]}, on="ignore")
    env = loads(st.get_run(row["id"])["env"]) or {}
    if isinstance(env.get("job"), dict):
        env["job"]["result"] = result
    return dumps(env)
