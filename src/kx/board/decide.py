"""What waits on the person, and their answer.

A task waits on the person when a worker parks it on a kx command it may not run itself (`kx task wait T7 --on
"kx submit r41 ... --yes"`) or on a question for them. The person settles it in one step: `kx approve T7` runs the
command as them (without --yes it shows the command's own preview), `kx answer T7 TEXT` replies (to a command: it is
not run, and why). Running the command by hand settles it too. Either way the task can go on: it waits on what
follows (`submission:S12`, scored on Kaggle) or on nothing (`answered: ...`), and kx status says so, with the worker
that can resume it.
"""

from __future__ import annotations

import argparse
import re
import shlex
from dataclasses import dataclass
from functools import cache

from kx.board import tasks
from kx.guard.gate import preview_argv
from kx.ledger import refs
from kx.ledger.config import KxError
from kx.ledger.store import Store, author, now

ANSWERED = "answered:"  # waiting_on of a task the person settled: what follows is why it can go on
APPROVABLE = {("submit",): "runs", ("kernel", "push"): "runs", ("dataset", "push"): "runs",
              ("gc",): "runs", ("task", "merge"): "tasks"}


class _QuietParser(argparse.ArgumentParser):
    """Parsing a saved request must never print help or exit the caller."""
    def _print_message(self, message, file=None):
        pass

    def exit(self, status=0, message=None):
        raise ValueError


@cache
def _parser():
    from kx.cli.main import build_parser
    return build_parser(_QuietParser)


class _Word(str):
    """Give each token its own identity, even when a message or filename equals the run label."""


@dataclass
class Approval:
    words: tuple[str, ...]
    args: argparse.Namespace
    argv: list[str]  # original tokens for sharing, including confirmation flags
    positions: list[int]  # only these positional arguments identify ledger objects
    preview: list[str]  # no confirmation flags

    @property
    def entity(self):
        return APPROVABLE[self.words]


def parse(argv: list[str]) -> Approval | None:
    """One grammar for the CLI, the approval preview, settlement and the Git representation."""
    words = next((v for v in APPROVABLE if tuple(argv[:len(v)]) == v), None)
    if not words:
        return None
    tokens = [_Word(s) for s in argv]
    preview = preview_argv(argv)
    try:
        args = _parser().parse_args(tokens)
        # An abbreviation or clustered flag must never turn a preview into confirmation.
        if getattr(args, "yes", False) and _parser().parse_args(preview).yes:
            return None
    except (ValueError, argparse.ArgumentError):
        return None
    targets = args.runs if words == ("gc",) else [args.id if words == ("task", "merge") else args.run]
    positions = [i for i, token in enumerate(tokens) if any(token is ref for ref in targets)]
    if len(positions) != len(targets):
        return None
    return Approval(words, args, argv, positions, preview)


def command(on: str | None) -> Approval | None:
    if not on or not on.startswith("kx "):
        return None
    try:
        return parse(shlex.split(on)[1:])
    except ValueError:
        return None


def bind(store, on):
    """Resolve qualified targets while their short names are unambiguous. Preserve every other argument."""
    request = command(on)
    if not request or not any("/" in request.argv[i] for i in request.positions):
        return on
    argv = request.argv
    for i in request.positions:
        if "/" in argv[i]:
            argv[i] = refs.resolve(store, request.entity, argv[i])
    return shlex.join(["kx", *argv])


def describe(request: Approval, asker: str | None = None) -> str:
    a = request.args
    match request.words:
        case ("submit",):
            what = f"submit {a.run}"
        case ("kernel", "push"):
            what = f"push the kernel of {a.run}"
        case ("dataset", "push"):
            what = f"push {a.path} of {a.run} as a Kaggle dataset"
        case ("gc",):
            what = f"delete what {' '.join(a.runs) or 'discarded and failed runs'} made"
        case ("task", "merge"):
            what = f"merge {a.id}'s branch into the main checkout"
    extra = "".join(f" · {label}: {value}" for opt, label in (("why", "why"), ("expect", "expects"))
                    if (value := getattr(a, opt, None)))
    return f"{asker or 'an agent'} asks to {what}{extra}"


def asks_person(t: dict) -> bool:
    """A waiting task that waits on the person: a kx command, or words for a person."""
    on = t.get("waiting_on") or ""
    # Match words, not fragments of generated IDs such as submission:S1-young-orca.
    return t.get("status") == "waiting" and not on.startswith(ANSWERED) and (
        on.startswith("kx ") or re.search(r"\b(?:humans?|person|manual(?:ly)?|you|your|yours|yourself)\b", on, re.I) is not None)


def resumer(store: Store, task_id: str) -> str | None:
    """The worker that last worked on a task, when comp.yaml still has it and it is not running: who resumes it."""
    row = store.one("SELECT agent FROM workers WHERE task=? ORDER BY started DESC LIMIT 1", (task_id,))
    if row is None or row["agent"] not in store.comp.workers:
        return None
    if store.one("SELECT 1 FROM workers WHERE agent=? AND finished IS NULL", (row["agent"],)):
        return None
    return row["agent"]


def settle(store: Store, words: tuple[str, ...], run_id: str, outcome: str, then: str | None = None) -> list[str]:
    """The person did what waiting tasks asked of them (`words` on run_id, e.g. ("submit",) on r41): each task now
    waits on `then` (what follows: submission:S12) or can go on, with a note saying what was done."""
    from kx.ledger.reconcile import conflicted_tasks
    blocked = conflicted_tasks(store)
    out = []
    for t in store.all("SELECT * FROM tasks WHERE status='waiting' AND waiting_on LIKE 'kx %'"):
        if t["uid"] in blocked:
            continue
        request = command(t["waiting_on"])
        if not request or request.words != words:
            continue
        try:
            if store.resolve(request.args.run) != run_id:
                continue
        except KxError:
            continue
        mark(store, t["id"], f"{outcome} (`{t['waiting_on']}`, which this task waited on)", then or f"{ANSWERED} {outcome}")
        out.append(t["id"])
    return out


def mark(store: Store, task_id: str, note: str, waiting_on: str):
    t = tasks.get(store, task_id)
    with store.transaction():
        tasks.note(store, t["id"], note)
        store.update("tasks", {"waiting_on": waiting_on, "updated": now()}, id=t["id"], **tasks.held(t))


def answer(store: Store, ref, text: str) -> dict:
    """The person's reply to what a waiting task waits on. To a command: it is not run, and the text says why."""
    t = tasks.get(store, ref)
    text = " ".join(text.split())
    if not text:
        raise KxError("an answer needs words: the agent that resumes the task reads them")
    if t["status"] != "waiting":
        raise KxError(f"{t['id']} is {t['status']}, not waiting on anything", fix=f"kx task note {t['id']} TEXT")
    on, who = t["waiting_on"] or "", author()
    if on.startswith("kx "):
        note, why = f"not run: `{on}`. {text}", f"{who} declined: {text}"
    else:
        note, why = f"answer to “{on}”: {text}", f"{who} replied: {text}"
    mark(store, t["id"], note, f"{ANSWERED} {why[:300]}")
    return tasks.get(store, t["id"])


def resolved(on: str) -> str | None:
    """Why a task settled by the person can go on (its waiting_on starts with answered:), or None."""
    return (on[len(ANSWERED):].strip() or "answered") if on.startswith(ANSWERED) else None


def waits(t: dict) -> str | None:
    """What a task's wait says to a reader: "waits on run:r12", "can go on: bamedeo replied: ...", or None."""
    if t.get("status") != "waiting":
        return None
    on = t.get("waiting_on") or ""
    return f"can go on: {why}" if (why := resolved(on)) is not None else f"waits on {on}"
