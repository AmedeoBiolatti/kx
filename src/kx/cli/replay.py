"""Inspect a run's dependencies, repeat it or make a committed experiment from a probe."""

from __future__ import annotations

import argparse
import shlex

from kx.cli import runs
from kx.cli.common import Out, S
from kx.runs import checks, replay
from kx.views.text import bold, dim


def describe(plan):
    local = "ready here" if plan["ready"] else "needs fetch" if plan["fetchable"] else "blocked"
    shared = "published" if plan["shared"] else "handoff incomplete"
    lines = [bold(f"{plan['run']} · {local} · {shared}"), dim(f"  {plan['permanent']} · cwd {plan['cwd']}")]
    fixes = {}
    for c in plan["checks"]:
        lines.append(f"  {c['state']:7}  {c['name']}  {c['detail']}")
        if c.get("fix"):
            fixes[c["fix"]] = None
    if plan["protocols"]:
        lines.append("  scores   " + ", ".join(plan["protocols"]))
    lines.extend(f"  fix: {f}" for f in fixes)
    return "\n".join(lines)


def cmd_check(a):
    with S() as st:
        plan = checks.check(st, a.run)
    ok = plan["shared"] if a.shared else plan["ready"]
    return Out({"ok": ok, **plan}, describe(plan), 0 if ok else 1)


def cmd_replay(a):
    from kx.guard import actors, budgets, rules
    from kx.ledger.config import KxError
    from kx.remote import hosts
    from kx.runs.progress import number
    if a.timeout is not None and (not number(a.timeout) or a.timeout <= 0):
        raise KxError("timeout must be finite and positive")
    runs.choose_host(a)
    runs.check_publish(a)
    with S() as st:
        rules.check_host(st.comp, a.on)
        host = hosts.get(a.on, st.comp) if a.on else None
        plan = checks.check(st, a.run)
        row = st.get_run(plan["run"])
        branch = replay.branch_name(st, row, a.branch) if a.command == "promote" else None
        if not plan["fetchable"]:
            return Out({"ok": False, **plan}, describe(plan), 1)
        # Check before a promotion writes a branch, as well as at the normal exec boundary.
        if host and host.usd_per_hour:
            budgets.check(st, actors.current(), {"cloud_usd": host.usd_per_hour / 60})
        elif not host and row["gpus"]:
            budgets.check(st, actors.current(), {"gpu_hours": 0.01 * row["gpus"]})
        # A second launch may change what "latest" means between preview and confirmation or detach.
        resolved = [a.command, plan["permanent"]]
        for flag, value in (("--on", a.on), ("--timeout", a.timeout), ("--branch", branch)):
            if value is not None:
                resolved.extend([flag, str(value)])
        if a.detach:
            resolved.append("--detach")
        if a.publish:
            resolved.append("--publish")
        resolved.append("--yes")
        if not a.yes:
            cmd = shlex.join(["kx", *resolved])
            lines = [describe(plan), f"\n{a.command} on {a.on or 'this machine'} · new child of {plan['run']}"]
            if plan["downloads"]:
                lines.append(f"  fetch and verify {len(plan['downloads'])} missing files")
            if a.publish:
                lines.append("  push all pending ledger metadata after launch")
            if branch:
                lines.append(f"  commit the restored code on new branch {branch}")
                if plan["untracked"]:
                    lines.append("  including untracked files: " + ", ".join(plan["untracked"]))
            lines.extend(["Review the recorded code, inputs and command before running it.", f"  {cmd}"])
            return Out({"ok": a.dry_run, "preview": plan, "host": a.on, "branch": branch, "command": cmd},
                       "\n".join(lines), 0 if a.dry_run else 3)
        if a.detach and not a.on:
            out = runs.detach(a, resolved=resolved)
        else:
            run, code = replay.execute(st, plan, branch=branch, host=a.on, detach=a.detach,
                                       started=runs.on_started(a), echo=not a.json and not a.detached_to,
                                       timeout=a.timeout)
            out = runs._ran(run, code, host=a.on, detached=a.detach, publish=a.publish)
    out.data.update(source=plan["permanent"], branch=branch)
    intro = f"{plan['run']} → {out.data['run']}" + (f" on branch {branch}" if branch else "")
    out.text = "\n".join(s for s in [intro, out.text] if s)
    return out


def register(cmd, group, action):
    p = cmd("check", cmd_check, "check the recorded code, inputs and publication of a run offline")
    p.add_argument("run")
    p.add_argument("--shared", action="store_true", help="require the run, code and inputs on the last fetched remote")
    for name, help_ in (("rerun", "repeat the recorded command in a disposable worktree"),
                        ("promote", "commit a probe on a new branch and run it as a new experiment")):
        p = cmd(name, cmd_replay, help_)
        p.add_argument("run")
        p.add_argument("--on", metavar="HOST", help="use this executor, with the same rules as kx exec")
        p.add_argument("--timeout", type=float, help="limit the command to this many seconds")
        p.add_argument("--detach", action="store_true", help="return after the run starts")
        p.add_argument("--publish", action="store_true", help="with --on --detach, publish pending metadata after launch")
        p.add_argument("--detached-to", help=argparse.SUPPRESS)
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="show the plan and exit successfully if feasible")
        mode.add_argument("--yes", action="store_true", help="fetch recorded inputs and run the reviewed code")
        if name == "promote":
            p.add_argument("--branch", help="new local branch (default kx/promote/<run>)")
