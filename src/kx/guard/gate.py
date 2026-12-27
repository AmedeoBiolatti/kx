"""What leaves the machine (submissions, kernel and dataset pushes) is previewed first: you see the preview and rerun
with --yes. A worker cannot send: it records the command for its person (kx task wait) and ends; kx status shows the
waiting task with the command, and the person runs it."""

from __future__ import annotations

import shlex

from kx.ledger.config import KxError

def preview_argv(argv):
    """Keep arguments following -- literal, even if a filename looks like a flag."""
    end = argv.index("--") if "--" in argv else len(argv)
    return [word for word in argv[:end] if word not in ("--yes", "-y", "--json")] + argv[end:]


def confirmed(argv):
    args = preview_argv(argv)
    args.insert(args.index("--") if "--" in args else len(args), "--yes")
    return "kx " + shlex.join(args)


def gate(actor, argv: list[str], summary: str, preview: dict, *, yes: bool, task: str | None = None):
    """Return when the action may go ahead; otherwise raise KxError(code=3) with the preview."""
    command = confirmed(argv)
    if actor.worker:
        wait = f'kx task wait {task} --on {shlex.quote(command)}' if task else "your task's outcome"
        raise KxError(f"workers do not send to Kaggle: {summary}", code=3,
                      fix=f"leave it to your person: record it with `{wait}` and end your session",
                      data={"preview": preview, "command": command})
    if not yes:
        raise KxError(f"not sent (preview): {summary}", code=3, fix=command, data={"preview": preview, "command": command})
