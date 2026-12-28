"""Python API used by competition code to record runs and scores."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from kx.board import tasks as _tasks
from kx.guard import actors, budgets
from kx.kaggle import data as _data
from kx.ledger import config as _config
from kx.ledger.config import KxError
from kx.ledger.store import HEARTBEAT_S, Store, dumps, loads, now, proc_start
from kx.runs import environment as _env, git
from kx.runs.compare import se_from_breakdown
from kx.runs import objects, snapshot
from kx.runs.objects import atomic_json
from kx.runs.protocol import Protocol, register, split, split_text

RUN_KINDS = ("experiment", "probe")  # a probe may run on uncommitted code (its patch is saved)


class Run:
    def __init__(self, store: Store, run_id: str):
        self.store = store
        self.id = self.name = run_id
        self.uid = store.get_run(run_id)["uid"]
        self.permanent = store.portable("runs", run_id)
        self.dir = store.run_dir(run_id)
        self.dir.mkdir(parents=True, exist_ok=True)

    def __repr__(self):
        return f"Run({self.name})"

    def score(self, value: float, protocol: Protocol, *, se: float | None = None, breakdown: dict | None = None,
              n: int | None = None) -> str:
        """Record this run's score under `protocol`. A breakdown (per fold / opponent / seed) enables paired
        comparisons and gives `se` when it is not passed."""
        return _record_score(self.store, self.id, value, protocol, se=se, breakdown=breakdown, n=n)

    def log(self, data=None, *, step=None, **metrics):
        """Summary metrics (runtime, memory, ...), merged into the run's; with `step`, also a curve point."""
        if data is not None:
            if not isinstance(data, dict):
                raise KxError("log data must be a mapping")
            metrics = {**data, **metrics}
        if step is not None:
            self.step(step, **metrics)
        with self.store.transaction():
            row = self.store.get_run(self.id)
            merged = {**(loads(row["metrics"]) or {}), **metrics}
            self.store.update("runs", {"metrics": dumps(merged)}, id=self.id)
        if step is None:
            from kx.runs.progress import append_summary
            append_summary(self.dir, metrics)

    def step(self, step: int, **metrics):
        """Per-step metrics (training curves), appended to metrics.jsonl."""
        from kx.runs.progress import append_step
        append_step(self.dir, step, metrics)

    def progress(self, completed, total=None, *, unit=None, phase=None, **metrics):
        """Work done so far (and the total when known): shown with an ETA by kx status and kx show."""
        from kx.runs.progress import write_progress
        return write_progress(self.dir, completed, total, unit=unit, phase=phase, values=metrics)

    def note(self, text: str):
        self.store.add_note(self.id, text)

    def log_table(self, name: str, rows, columns=None) -> dict:
        """A table (rows of dicts, rows with `columns`, or a DataFrame) shown with the run (kx show, the dashboard)."""
        return objects.log_table(self, name, rows, columns)

    def predictions(self, oof, *, test=None, metric=None, protocol=None, id_col="id", fold_col="fold",
                    target_col="target", prediction_col="prediction", test_prediction_col=None, submission_col=None):
        """Log one set of out-of-fold predictions and optional test predictions. Accept CSVs or mapping rows."""
        from kx.runs import predictions
        return predictions.write(self, oof, test=test, metric=metric, protocol=protocol, id_col=id_col, fold_col=fold_col,
                                 target_col=target_col, prediction_col=prediction_col,
                                 test_prediction_col=test_prediction_col, submission_col=submission_col)

    def artifact(self, name: str, src: str | Path | None = None) -> Path:
        """Path for an artifact in the run dir; copies `src` there when given."""
        dst = self.dir / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src is not None:
            src = Path(src)
            shutil.copytree(src, dst, dirs_exist_ok=True) if src.is_dir() else shutil.copy2(src, dst)
        return dst

def _check_score(value, protocol) -> float:
    if not isinstance(protocol, Protocol):
        raise TypeError("protocol must be a kx.Protocol (scores without a protocol cannot be compared)")
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise KxError(f"score value must be a number, got {value!r}") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise KxError("score value must be finite")
    return value


def _record_score(store: Store, run_id: str, value, protocol, *, se=None, breakdown=None, n=None, stamp=None) -> str:
    value = _check_score(value, protocol)
    pid = register(store, protocol)
    nums = [v for v in (breakdown or {}).values() if isinstance(v, (int, float))]
    if len(nums) >= 2 and not (min(nums) - 1e-9 <= value <= max(nums) + 1e-9):
        print(f"kx: warning: {run_id} value {value:.6g} is outside its breakdown range "
              f"[{min(nums):.6g}, {max(nums):.6g}]; comparisons test the breakdown, not the value", file=sys.stderr)
    if se is None:
        se, n_auto = se_from_breakdown(breakdown, protocol.noise)
        n = n or n_auto
    elif n is None and breakdown:
        n = len(breakdown)
    first = store.one("SELECT 1 FROM scores WHERE run_id=? AND protocol_id=?", (run_id, pid)) is None
    store.insert("scores", {"run_id": run_id, "protocol_id": pid, "value": value, "se": se, "n": n,
                            "breakdown": dumps(breakdown), "created": stamp or now()}, on="replace")
    if first and (sp := split(store, pid)):  # kept on the run: a warning in its output is easily missed
        if stamp:
            row = store.get_run(run_id)
            store.insert("notes", {"uid": f"job_{row['uid']}_split_{protocol.fingerprint}", "ts": stamp,
                                   "run_id": run_id, "author": "kx",
                                   "text": f"kx: {pid} has a different protocol version. Compare only matching versions."},
                         on="ignore")
        else:
            store.add_note(run_id, "kx: " + split_text(sp) + ". Run settings belong in config=, not in the protocol")
    return pid


class _Heartbeat(threading.Thread):
    """Touches runs.heartbeat (in the cache only, not the log) so `kx reap` can tell a live run from a killed one."""

    def __init__(self, db_path: Path, run_id: str, interval: float = HEARTBEAT_S):
        super().__init__(daemon=True, name=f"kx-heartbeat-{run_id}")
        self.db_path, self.run_id, self.interval = db_path, run_id, interval
        self.stopped = threading.Event()

    def run(self):
        db = sqlite3.connect(self.db_path, timeout=60, isolation_level=None)
        try:
            while not self.stopped.wait(self.interval):
                try:
                    db.execute("UPDATE runs SET heartbeat=? WHERE id=? AND status='running'", (now(), self.run_id))
                except sqlite3.Error:
                    pass
        finally:
            db.close()

    def stop(self):
        self.stopped.set()
        self.join(timeout=5)


@dataclass
class _Active:
    store: Store
    run: Run
    hb: _Heartbeat
    started: float
    gpus: int


def _parent(store: Store, parent):
    if parent is None:
        return None
    try:
        pid = store.resolve(parent)
        store.get_run(pid)
        return pid
    except KxError as e:
        if str(parent).lower() == "best":
            print(f"kx: note: no parent run ({e})", file=sys.stderr)
            return None
        raise


def _entry_point(command, tree, cwd):
    """Keep arguments separate and make paths into the original checkout portable to a fresh worktree."""
    entry = list(command or sys.argv)
    if not command and entry and entry[0].endswith(".py") and Path(entry[0]).resolve().is_relative_to(tree):
        if sys.orig_argv[1:2] == ["-m"] and len(sys.orig_argv) > 2:
            return ["python", "-m", sys.orig_argv[2], *entry[1:]], "exec"
    for i, word in enumerate(entry):
        if not isinstance(word, str):
            continue
        flag, sep, path = word.partition("=") if word.startswith("-") else ("", "", word)
        if not (path == str(tree) or path.startswith(str(tree) + os.sep)) or ".." in Path(path).parts:
            continue
        parts = Path(path).relative_to(tree).parts
        if parts and parts[0] in (".kx", ".venv"):
            continue
        rel = os.path.relpath(path, cwd)
        if i == 0 and command and "/" not in rel:
            rel = "./" + rel
        entry[i] = flag + sep + rel
    return entry, "exec" if command else "python"


def begin(hypothesis: str, config: dict | None = None, *, parent=None, tags=(), group=None, seed=None,
          kind: str = "experiment", command: list[str] | None = None, gpus: int = 0, host: str | None = None,
          task=None, items=(), replay=None) -> _Active:
    """Create a running run (shared by kx.run and kx exec; host: the remote host it runs on, None for here; task: the
    task it is for, when the caller names it)."""
    if kind not in RUN_KINDS:
        raise KxError(f"run kind must be one of {RUN_KINDS}")
    comp = _config.load()
    from kx.guard import rules
    rules.check_host(comp, host)
    rules.check_room(comp, what="a new run")
    store = Store(comp, auto_backup=True)
    try:
        _data.ensure_link(comp, replay["root"] if replay else None)
        root = Path.cwd()
        g = git.info(root)
        if g is None:
            raise KxError(f"{root} is not in a git repository: results would not be reproducible", fix="git init && git commit")
        if g["sha"] is None:
            raise KxError("the repository has no commits yet", fix="commit first")
        if g["dirty"] and kind == "experiment":
            raise KxError("refusing to run an experiment on uncommitted changes:\n  " + "\n  ".join(g["changes"][:20]),
                          fix="commit first (git add -A && git commit), gitignore outputs, or run it as a probe "
                              "(kind='probe' / kx exec --probe saves the patch)")
        who = actors.current()
        if gpus:
            budgets.check(store, who, {"gpu_hours": 0.01 * gpus})
        if seed is None and isinstance(config, dict) and isinstance(config.get("seed"), int):
            seed = config["seed"]
        tree = Path(g["worktree"])
        env, packages = _env.capture(tree)
        entry, launch = _entry_point(command, tree, root)
        manifest = _data.manifest(comp)["files"]
        recipe = env["replay"] = {
            "version": 1, "cwd": root.relative_to(tree).as_posix(), "launch": launch,
            "data": _data.version_of(manifest) if manifest else None,
            "inputs": [item for _, item in items], "code": [],
        }
        if replay:
            recipe.update(action=replay["action"], source=replay["source"])
        task_id = _tasks.get(store, task)["id"] if task else _tasks.current(store, root, who.name, hypothesis)
        with store.transaction():
            parent_id = _parent(store, parent)
            started = now()
            key = store.new("runs", {
                "created": started, "status": "running", "kind": kind, "hypothesis": hypothesis, "config": dumps(config),
                "command": json.dumps(entry), "author": who.name, "task": task_id, "parent": parent_id,
                "grp": group, "seed": seed, "git_sha": g["sha"], "git_branch": g["branch"], "git_dirty": int(g["dirty"]),
                "worktree": g["worktree"], "host": socket.gethostname(), "pid": os.getpid(),
                "pid_start": proc_start(os.getpid()), "heartbeat": started, "env": dumps(env), "gpus": gpus or None})
            r = Run(store, key)
            store.add_tags(r.id, tags)
        try:
            if g["dirty"]:
                patch, recipe["code"] = snapshot.save(tree, r.dir)
                store.update("runs", {"patch": patch, "env": dumps(env)}, id=r.id)
            # Package names can be private. Keep the full list local unless the user pins it.
            (r.dir / "env").mkdir(exist_ok=True)
            (r.dir / "env/packages.txt").write_text("\n".join(packages) + "\n")
        except (OSError, ValueError, KxError) as e:
            store.update("runs", {"status": "failed", "finished": now(), "error": str(e)}, id=r.id)
            if isinstance(e, KxError):
                raise
            raise KxError(f"cannot save the run environment or code: {e}") from None
    except BaseException:
        store.close()
        raise
    hb = _Heartbeat(comp.db_path, r.id)
    hb.start()
    print(f"kx: started {r.name} ({kind}) -> {r.dir}", file=sys.stderr)
    if task_id is None and len(active := _tasks.active_for(store, who.name)) > 1:
        print(f"kx: {r.name} is linked to no task: {', '.join(active)} are all active for you. "
              "`kx task start T<n>` makes one current (or kx exec --task T<n>, or start the hypothesis with T<n>)",
              file=sys.stderr)
    return _Active(store, r, hb, time.monotonic(), gpus)


def end(act: _Active, error: BaseException | str | None = None, *, job_result=None):
    store, r = act.store, act.run
    if act.hb is not None:
        act.hb.stop()
    ingest_error = None
    try:
        with store.transaction():
            row = store.get_run(r.id)
            if row["status"] != "running":  # another local follower already collected it
                return
            stamp = job_result["finished"] if job_result else None
            try:
                ingest(store, r, stamp=stamp)
            except KxError as e:  # never leave the run "running" because of a bad scores.json
                ingest_error = e
                detail = str(e).replace(str(r.dir), "<run>") if stamp else str(e)
                error = error or f"scores not recorded: {detail}"
            values = {"finished": stamp or now(), "status": "done"}
            if job_result:
                from kx.remote.jobs import record_result
                values["env"] = record_result(store, row, job_result)
            if error is not None:
                text = error if isinstance(error, str) else "".join(traceback.format_exception(error))
                values.update(status="failed", error=text[-4000:])
                print(f"kx: {r.name} failed", file=sys.stderr)
            else:
                n = store.one("SELECT COUNT(*) FROM scores WHERE run_id=?", (r.id,))[0]
                print(f"kx: {r.name} done ({n} score(s))", file=sys.stderr)
            store.update("runs", values, id=r.id)
            if act.gpus:
                hours = act.gpus * (time.monotonic() - act.started) / 3600
                budgets.charge(store, actors.current(), "gpu_hours", round(hours, 4), r.name)
        from kx import notify
        notify.quietly(store)  # a new best
    finally:
        store.close()
    if ingest_error is not None:
        raise ingest_error


def _ingest_extras(store: Store, r: Run, stamp=None):
    """notes.jsonl, logged_metrics.json and attach.json written by non-Python commands (and by kx.run on a remote
    host). Each is deleted once recorded: it is in the ledger then, not one of the run's files."""
    d = r.dir
    if (p := d / "env/runtime.json").is_file() and not p.is_symlink() and not p.parent.is_symlink():
        try:
            runtime = json.loads(p.read_bytes())
            env = loads(store.get_run(r.id)["env"]) or {}
            env["runtime"] = {k: runtime[k] for k in ("python", "platform", "packages")
                              if isinstance(runtime.get(k), str)}
            store.update("runs", {"env": dumps(env)}, id=r.id)
        except (OSError, ValueError, AttributeError):
            pass
    if (p := d / "attach.json").exists():
        try:
            a = json.loads(p.read_text())
            _attach(store, r.id, a.get("hypothesis"), a.get("config"), a.get("seed"), a.get("group"))
            store.add_tags(r.id, [t for t in a.get("tags") or [] if isinstance(t, str)])
        except (json.JSONDecodeError, AttributeError):
            pass
        p.unlink()
    if (p := d / "notes.jsonl").exists():
        for i, line in enumerate(p.read_text().splitlines()):
            try:
                text = json.loads(line)["text"]
                if stamp:  # identical note IDs and authors when two independent clones collect this job
                    store.insert("notes", {"uid": f"job_{r.uid}_note_{i}", "ts": stamp, "run_id": r.id,
                                           "author": store.get_run(r.id)["author"], "text": text}, on="ignore")
                else:
                    store.add_note(r.id, text)
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
        p.unlink()
    if (p := d / "logged_metrics.json").exists():
        try:
            values = json.loads(p.read_text())
            if stamp:  # avoid appending a different timestamp to the same metrics file in each clone
                combined = {**(loads(store.get_run(r.id)["metrics"]) or {}), **values}
                store.update("runs", {"metrics": dumps(combined)}, id=r.id)
            else:
                Run.log(r, **values)
        except (json.JSONDecodeError, TypeError):
            pass
        p.unlink()


def ingest(store: Store, r: Run, *, stamp=None) -> int:
    """Record what a non-Python command wrote to the run dir (scores.json: a list or one entry), once."""
    _ingest_extras(store, r, stamp)
    if (r.dir / "predictions/kx-v1.json").exists():
        from kx.runs import predictions
        predictions.ingest(store, r, stamp)
    path = r.dir / "scores.json"
    if not path.exists():
        return 0
    try:
        items = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise KxError(f"{path}: invalid JSON ({e})") from None
    items = items if isinstance(items, list) else [items]
    for it in items:
        try:
            proto = Protocol(it["protocol"], direction=it.get("direction"), noise=it.get("noise", "independent"),
                             **(it.get("spec") or {}))
            _record_score(store, r.id, float(it["value"]), proto, se=it.get("se"), breakdown=it.get("breakdown"),
                          n=it.get("n"), stamp=stamp)
        except (KeyError, TypeError, ValueError) as e:
            raise KxError(f"{path}: bad entry {it!r} ({e})",
                          fix='entries look like {"protocol": "cv5", "spec": {...}, "value": 0.81, "breakdown": {...}}') from None
    path.unlink()
    return len(items)


class FileRun(Run):
    """A run on a remote host (kx exec --on, KX_REMOTE=1): there is no ledger there, so everything is written to files
    in the run dir, which kx copies back and records (the same files a non-Python command may write)."""

    def __init__(self, run_dir: Path, run_id: str):
        self.store, self.id, self.name, self.dir = None, run_id, run_id, Path(run_dir)
        self.uid = os.environ.get("KX_RUN_UID")
        self.permanent = os.environ.get("KX_RUN_REF")
        self.dir.mkdir(parents=True, exist_ok=True)

    def score(self, value, protocol, *, se=None, breakdown=None, n=None) -> str:
        value = _check_score(value, protocol)
        path = self.dir / "scores.json"
        items = json.loads(path.read_text()) if path.exists() else []
        items = [i for i in (items if isinstance(items, list) else [items]) if i.get("protocol") != protocol.name
                 or i.get("spec") != protocol.spec]  # scoring again under the same protocol replaces, as in the ledger
        items.append({"protocol": protocol.name, "spec": protocol.spec, "direction": protocol.direction,
                      "noise": protocol.noise, "value": value, "se": se, "breakdown": breakdown, "n": n})
        path.write_text(json.dumps(items, default=str))
        return protocol.id

    def log(self, data=None, *, step=None, **metrics):
        if data is not None:
            if not isinstance(data, dict):
                raise KxError("log data must be a mapping")
            metrics = {**data, **metrics}
        if step is not None:
            self.step(step, **metrics)
        path = self.dir / "logged_metrics.json"
        atomic_json(path, {**(json.loads(path.read_text()) if path.exists() else {}), **metrics})

    def note(self, text: str):
        objects.append_jsonl(self.dir / "notes.jsonl", {"text": str(text)})


def remote() -> bool:
    """True inside a run launched on another machine by kx exec --on (no ledger there)."""
    return os.environ.get("KX_REMOTE") == "1"


def _no_ledger(what: str):
    raise KxError(f"{what} needs the ledger, which is not on this remote host",
                  fix="do it on the main machine (kx exec without --on)")


def _attach(store: Store, run_id: str, hypothesis, config, seed, group):
    """What kx.run says about the run of the kx exec it runs in, where kx exec left it empty; a config adds to the
    one there (keys of both: this one's)."""
    if seed is None and isinstance(config, dict) and isinstance(config.get("seed"), int):
        seed = config["seed"]
    row = store.get_run(run_id)
    old = loads(row["config"])
    if isinstance(old, dict) and isinstance(config, dict):
        config = {**old, **config}
    values = {k: v for k, v in (("hypothesis", hypothesis), ("seed", seed), ("grp", group)) if v is not None and row[k] is None}
    if config is not None and config != old:
        values["config"] = dumps(config)
    if values:
        store.update("runs", values, id=run_id)


def merge_config(r: Run, config: dict):
    """Add to a run's config (what kx.capture saw wandb or MLflow given); a seed in it becomes the run's seed."""
    if isinstance(r, FileRun):
        path = r.dir / "attach.json"
        a = json.loads(path.read_text()) if path.exists() else {}
        a["config"] = {**(a.get("config") or {}), **config}
        atomic_json(path, a)
        return
    with r.store.transaction():
        _attach(r.store, r.id, None, config, None, None)


def current_run() -> Run | None:
    """The run of the enclosing `kx exec` (KX_RUN_ID), if any."""
    run_id = os.environ.get("KX_RUN_ID")
    if not run_id:
        return None
    if os.environ.get("KX_RUN_DIR"):
        _env.record_runtime(Path(os.environ["KX_RUN_DIR"]))
    if remote():
        return FileRun(Path(os.environ["KX_RUN_DIR"]), run_id)
    return Run(Store(_config.load()), run_id)


@contextmanager
def run(hypothesis: str, config: dict | None = None, *, parent=None, tags=(), group: str | None = None,
        seed: int | None = None, kind: str = "experiment"):
    """Track one run.

    >>> with kx.run("add neutral-loss features", config=cfg, seed=0) as r:
    ...     r.score(0.81, PROTOCOL, breakdown=fold_scores)

    `kind`: experiment (default; committed code only) or probe (uncommitted code allowed, the patch is saved).
    Inside `kx exec` this attaches to that command's run instead of creating another.
    """
    outer = current_run()
    if isinstance(outer, FileRun):
        from kx import capture
        path = outer.dir / "attach.json"
        had = (json.loads(path.read_text()) if path.exists() else {}).get("config")  # what capture saw already
        if isinstance(had, dict) and isinstance(config, dict):
            config = {**had, **config}
        atomic_json(path, {"hypothesis": hypothesis, "config": config if config is not None else had, "seed": seed,
                           "group": group, "tags": list(tags)})
        capture.install()
        yield outer
        return
    if remote():
        _no_ledger("kx.run outside kx exec --on")
    if outer is not None:
        from kx import capture
        capture.install()
        st = outer.store
        _attach(st, outer.id, hypothesis, config, seed, group)
        st.add_tags(outer.id, tags)
        try:
            yield outer
        finally:
            st.close()
        return
    from kx import capture, sandbox
    sandbox.no_local_runs("kx.run")
    act = begin(hypothesis, config, parent=parent, tags=tags, group=group, seed=seed, kind=kind)
    capture.set_active(act.run)  # what the code logs to wandb or MLflow meanwhile goes to this run too
    capture.install()
    try:
        yield act.run
    except BaseException as e:
        capture.set_active(None)
        end(act, e)
        raise
    else:
        capture.set_active(None)
        end(act)


def score(run_ref, value: float, protocol: Protocol, **kw) -> str:
    """Score an existing run, e.g. re-evaluating a baseline under a new protocol."""
    if remote():
        _no_ledger("scoring another run")
    with Store(_config.load()) as store:
        run_id = store.resolve(run_ref)
        store.get_run(run_id)
        return _record_score(store, run_id, value, protocol, **kw)


def run_dir(run_ref) -> Path:
    """Artifact directory of an existing run (e.g. to load another run's predictions)."""
    if remote():
        _no_ledger("another run's directory")
    with Store(_config.load()) as store:
        return store.run_dir(store.resolve(run_ref))


def data_dir() -> Path:
    """Local competition data (outside git); also links it as `data/` here."""
    if remote():
        if not os.getenv("KX_DATA_DIR"):
            raise KxError("no data staged on this host", fix="kx data on the workspace or kx exec --needs PATH")
        return Path(os.environ["KX_DATA_DIR"])
    comp = _config.load()
    _data.ensure_link(comp)
    d = _data.data_dir(comp)
    if not d.exists():
        raise KxError("no data downloaded yet", fix="kx data")
    return d


def data_version() -> str:
    """Identifier of the downloaded data, for Protocol specs: kx.Protocol("cv5", data=kx.data_version(), ...)."""
    if remote():
        if not os.getenv("KX_DATA_VERSION"):
            raise KxError("no data staged on this host", fix="kx data on the workspace or kx exec --needs PATH")
        return os.environ["KX_DATA_VERSION"]
    return _data.version(_config.load())
