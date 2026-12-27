"""Commands: init, meta, data, backup, push, pull, history, doctor."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from kx.cli.common import Out, S
from kx.ledger import config
from kx.ledger.config import KxError
from kx.ledger.store import Store
from kx.views.text import dim, table


def cmd_init(a):
    import subprocess
    from kx.kaggle import competition, data
    from kx.setup import scaffold
    root = Path.cwd()
    done = []
    if subprocess.run(["git", "rev-parse", "--git-dir"], cwd=root, capture_output=True).returncode != 0:
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
        done.append("git init")
    cy = root / "comp.yaml"
    meta = None
    if not cy.exists():
        slug = a.slug or root.name
        meta = competition.fetch(slug)
        inf = competition.infer(meta)["values"]
        kind = a.kind or inf.get("kind", "file")
        if kind == "code" and not a.kernel:  # the notebook that will produce submissions: <user>/<slug> by default
            from kx.kaggle import client
            user = client.username()
            a.kernel = f"{user}/{re.sub(r'[^a-z0-9]+', '-', slug.lower()).strip('-')[:50]}" if user else None
        vals = {"slug": slug, "kind": kind, "mode": a.mode or inf.get("mode", "rl" if kind == "simulation" else "predict"),
                "metric": a.metric or "score", "direction": a.direction or "max",
                "submission": {"daily_limit": inf.get("daily_limit", 5),
                               "file": a.file or ("submission.tar.gz" if kind == "simulation" else "submission.csv"),
                               **({"kernel": a.kernel, "kernel_dir": "kernel"} if kind == "code" and a.kernel else {})}}
        cy.write_text(scaffold.render_comp_yaml(vals))
        done.append(f"wrote comp.yaml (kind {kind}, mode {vals['mode']}: review it)")
    comp = config.load(root, store_override=a.store)
    from kx.runs import git
    # A store inside the checkout can include multi-GB models and live SQLite WAL files.
    # Exclude the directory locally even when it has a machine-specific name.
    if comp.store.is_relative_to(comp.main_root) and comp.store != comp.main_root:
        relative = comp.store.relative_to(comp.main_root).as_posix()
        if relative.split("/")[0] != config.KX_DIR:
            pattern = "".join(("\\" + c if c in "\\*?[]" else c) for c in relative)
            git.exclude(f"/{pattern}/", comp.main_root)
    fresh = not comp.log_dir.is_dir()
    with Store(comp, create=True) as st:
        if fresh:
            done.append(f"ledger: {comp.log_dir}")
        if st.setting("history_tip"):
            done.append(f"indexed {st.setting('history_seq')} batches from kx/log · local writer {st.origin}")
    if a.store:
        from kx.runs.objects import atomic_json
        local = config.store_config(root)
        atomic_json(local, {"path": a.store})
        done.append(f"local store: {comp.store} (saved in {local})")
    done += scaffold.write_agent_files(root)
    if not (root / competition.META_FILE).exists():
        try:
            competition.write(comp, meta or competition.fetch(comp.slug))
            done.append(f"wrote {competition.META_FILE}")
        except KxError as e:
            done.append(f"{competition.META_FILE} not written: {str(e).splitlines()[0]}")
    done += scaffold.write_skeleton(root, {"slug": comp.slug, "kind": comp.kind, "mode": comp.mode, "metric": comp.metric,
                                           "direction": comp.direction, "submission": comp.submission},
                                    meta or competition.load_cached(comp))
    if not a.no_data:
        try:
            got = data.download(comp, log=lambda s: print(f"kx: {s}", file=sys.stderr))
            done.append(f"data: {len(got)} file(s) downloaded" if got else "data is up to date")
        except KxError as e:
            done.append(f"data not downloaded: {str(e).splitlines()[0]}")
    try:
        done.append(data.link(comp))
    except OSError as e:
        done.append(f"data link: {e}")
    if subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True).returncode:
        done.append("next: uv sync && git add -A && git commit -m init && kx doctor")
    else:
        done.append("next: kx status · kx pull for shared history · kx doctor")
    return Out([d for d in done if d], "\n".join(f"  {d}" for d in done if d))


def cmd_meta(a):
    from kx.kaggle import competition
    comp = config.load()
    p = competition.write(comp, competition.fetch(comp.slug))
    return Out({"path": str(p)}, f"wrote {p}")


def cmd_data(a):
    from kx.kaggle import data
    comp = config.load()
    if a.link:
        return Out(None, data.link(comp))
    if a.status:
        rows = data.status(comp)
        return Out(rows, table([[r["name"], f"{(r.get('size') or 0) / 2**20:.1f} MB", r["state"]] for r in rows], ["file", "size", "state"]))
    got = data.download(comp, log=lambda s: print(f"kx: {s}", file=sys.stderr))
    data.link(comp)
    return Out(got, f"{len(got)} file(s) downloaded" if got else "data is up to date")


def cmd_backup(a):
    with Store(config.load(), import_log=False) as st:
        p = st.backup(a.to)
    return Out({"path": str(p)}, f"backup: {p}")


def cmd_ref(a):
    from kx.ledger import refs
    with S() as st:
        r = refs.describe(st, a.ref)
        return Out(r, r["permanent"])


def cmd_push(a):
    from kx.ledger import share
    with Store(config.load(), auto_backup=True, import_log=False) as st:
        r = share.push(st, files=not a.no_files)
    first = f"imported {share.describe(r['pulled'])}\n" if r["pulled"]["records"] else ""
    warning = (f"\n  {r['unshared_submissions']} submitted file(s) have no shared copy. "
               "Configure storage and run kx push on the submitting machine." if r["unshared_submissions"] else "")
    if r["pending_files"]:
        warning += f"\n  {r['pending_files']} files still pinned locally · run kx push to upload"
    return Out(r, f"{first}{r['to']} · {r['records']} records published · {r['uploaded']} files uploaded{warning}")


def cmd_pull(a):
    from kx.ledger import share
    with Store(config.load(), auto_backup=True, import_log=False) as st:
        r = share.pull(st)
    hint = " · kx history conflicts" if r["conflicts"] else ""
    return Out(r, f"{r['from']} · {share.describe(r)}{hint}")


def cmd_history(a):
    from kx.ledger import reconcile, share
    from kx.guard.actors import not_worker
    import json
    with S() as st:
        if a.action == "verify":
            r = share.verify(st)
            return Out(r, f"replayed {r['records']} records from {r['batches']} batches in a fresh ledger")
        if a.action == "conflicts":
            rows = reconcile.conflicts(st)
            return Out(rows, json.dumps(rows, indent=2, ensure_ascii=False) +
                       "\nkx history resolve ID --ours or --theirs" if rows else "no history conflicts")
        not_worker("resolving a history conflict")
        r = reconcile.resolve(st, a.id, a.theirs)
        return Out(r, f"conflict {r['id']} resolved · kept {r['kept']}")


def cmd_export(a):
    from datetime import datetime, timezone
    from kx.ledger import sync
    with S() as st:
        dest = Path(a.path or f"{st.comp.slug}-{datetime.now(timezone.utc):%Y%m%d-%H%M}.kx.tar.gz").expanduser()
        r = sync.export(st, dest)
    return Out(r, f"exported {r['logs']} log(s) and {r['files']} run file(s) to {r['path']} ({r['mb']} MB)")


def cmd_import(a):
    import tarfile
    from kx.ledger import port, sync
    with Store(config.load(), auto_backup=True, create=True) as st:  # bringing a history in may start the ledger
        src = Path(a.path).expanduser() if a.path else st.comp.store / "ledger.sqlite"
        if src.is_file() and tarfile.is_tarfile(src):
            r = sync.import_export(st, src)
            return Out(r, f"imported {src}: logs {', '.join(r['logs']) or 'none new'}; {r['runs']} run(s)' records")
        old = port.find(src)
        if old is None:
            raise KxError(f"no kx export or old ledger at {src}",
                          fix="a file from kx export, or an old ledger.sqlite (its store folder, its repo)")
        r = port.import_old(st, old)
    return Out(r, port.summary(r))


def cmd_doctor(a):
    import shutil as sh
    from kx.kaggle import client as kaggle
    checks = []

    def add(ok, what, fix=None):
        checks.append({"ok": ok, "check": what, "fix": fix})
    comp = config.load()
    add(True, f"comp.yaml: {comp.slug} ({comp.kind}/{comp.mode})")
    add(sh.which("kaggle") is not None, "kaggle CLI on PATH", "uv tool install kaggle")
    prob = kaggle.credentials_problem()
    add(prob is None, "Kaggle credentials", prob)
    from kx.runs import git
    g = git.info(comp.root)
    add(g is not None and g["sha"] is not None, "git repository with a commit", "git init && git add -A && git commit -m init")
    from kx.kaggle import data
    try:
        data.version(comp)
        add(True, "data downloaded")
    except KxError:
        add(False, "data downloaded", "kx data")
    from kx.ledger.store import missing_ledger
    add(comp.log_dir.is_dir(), f"ledger at {comp.log_dir}", None if comp.log_dir.is_dir() else missing_ledger(comp).fix)
    add((comp.root / "docs" / "kx.md").exists(), "docs/kx.md (the rules for agents)", "kx init")
    add((comp.root / "pyproject.toml").exists(), "pyproject.toml (so code can import kx and comp)", "kx init")
    gpu = sh.which("nvidia-smi") is not None
    for name, w in comp.workers.items():
        exe = {"claude": "claude", "codex": "codex"}.get(w["harness"])
        add(sh.which(exe) is not None, f"worker {name}: {exe} on PATH", f"install {exe}")
        if gpu and w["harness"] == "codex" and w.get("sandbox", "workspace-write") != "danger-full-access":
            add(False, f"worker {name}: Codex's sandbox hides the GPU (no /dev/nvidia*)",
                "give GPU tasks to claude workers, or set sandbox: danger-full-access for this worker")
    if comp.kind == "code":
        try:
            from kx.kaggle.submit import check_kernel_ref
            check_kernel_ref(comp.submission.get("kernel"))
            add(True, "submission.kernel set")
        except KxError as e:
            add(False, "submission.kernel set", str(e))
    text = "\n".join(("  ok    " if c["ok"] else "  FIX   ") + c["check"] + (dim(f"  → {c['fix']}") if not c["ok"] and c["fix"] else "")
                     for c in checks)
    return Out(checks, text, 0 if all(c["ok"] for c in checks) else 1)


def register(cmd, group, action):
    s = cmd("init", cmd_init, "set up kx in this repo (or refresh its docs/kx.md and skeleton)")
    s.add_argument("--slug")
    s.add_argument("--kind", choices=config.KINDS)
    s.add_argument("--mode", choices=config.MODES)
    s.add_argument("--metric")
    s.add_argument("--direction", choices=("max", "min"))
    s.add_argument("--file")
    s.add_argument("--kernel")
    s.add_argument("--store", help="ledger and data folder for this clone (default: .kx/store; does not move files)")
    s.add_argument("--no-data", action="store_true")
    s = cmd("ref", cmd_ref, "permanent reference for a run, task, finding or submission")
    s.add_argument("ref")
    cmd("meta", cmd_meta, "regenerate docs/competition.md from the Kaggle pages")
    s = cmd("data", cmd_data, "download missing or updated data and link it as data/")
    s.add_argument("--status", action="store_true")
    s.add_argument("--link", action="store_true")
    s = cmd("backup", cmd_backup, "copy the ledger")
    s.add_argument("--to")
    s = cmd("push", cmd_push, "upload selected files and publish records on the Git branch kx/log")
    s.add_argument("--no-files", action="store_true", help="publish metadata only and leave pending pins local")
    cmd("pull", cmd_pull, "fetch and index kx/log without touching your code")
    g = group("history", "inspect the Git history, verify a rebuild or resolve competing edits")
    action(g, "verify", cmd_history, "replay the fetched history into a temporary fresh ledger")
    action(g, "conflicts", cmd_history, "show both versions of each competing edit")
    s = action(g, "resolve", cmd_history, "keep one version of a competing edit")
    s.add_argument("id", type=int)
    side = s.add_mutually_exclusive_group(required=True)
    side.add_argument("--ours", action="store_true")
    side.add_argument("--theirs", action="store_true")
    s = cmd("export", cmd_export, "the whole history (every log, this machine's run records) in one file")
    s.add_argument("path", nargs="?")
    s = cmd("import", cmd_import, "a kx export, or an old ledger (default: this store's ledger.sqlite from kx before "
                                  "the logs), into this one")
    s.add_argument("path", nargs="?")
    s = action(g, "import", cmd_import, "bring in a kx export or a previous ledger")
    s.add_argument("path", nargs="?")
    cmd("doctor", cmd_doctor, "is this repo ready? (Kaggle, git, data, files, workers)")
