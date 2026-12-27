"""Use real Git repositories. A and B have independent ledgers and may work and publish in either order."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import kx
from kx.board import tasks
from kx.ledger import config
from kx.ledger.store import Store

from conftest import P, git, run_kx, scored_run, submittable


@pytest.fixture(autouse=True)
def laptop(own_hosts, monkeypatch):
    monkeypatch.setenv("KX_MACHINE", "laptop")


@pytest.fixture
def machines(comp, tmp_path, monkeypatch):
    remote = tmp_path / "origin.git"
    git(comp, "init", "--bare", "-b", "main", str(remote))
    git(comp, "remote", "add", "origin", str(remote))
    git(comp, "push", "-u", "origin", "main")
    b = tmp_path / "b" / "demo"
    git(tmp_path, "clone", "-q", str(remote), str(b))
    data = b / ".kx" / "store" / "data"
    data.mkdir(parents=True)
    for f in (comp / ".kx" / "store" / "data").iterdir():
        (data / f.name).write_text(f.read_text())

    def on(name):
        monkeypatch.chdir(comp if name == "a" else b)
        monkeypatch.setenv("KX_MACHINE", "laptop" if name == "a" else "desktop")
        monkeypatch.setattr(socket, "gethostname", lambda: f"machine-{name}")
        return Path.cwd()
    on("b")
    Store(config.load(b), create=True).close()
    on("a")
    return on


def runs(capsys):
    return {r["run"]: r for r in run_kx("runs", "-n", "100", capsys=capsys)[1]}


def test_work_moves_to_another_machine_and_back(machines, capsys):
    t = tasks.add(Store(config.load()), "try a bigger model")
    with kx.run("first", config={"seed": 0}) as r1:
        r1.step(1, loss=0.5)
        r1.score(0.7, P, breakdown={"f0": 0.7, "f1": 0.7})
        r1.note("baseline")
    s = submittable(None)
    capsys.readouterr()
    assert run_kx("submit", s.name, "-m", "first", "--yes", capsys=capsys)[0] == 0
    code, pushed = run_kx("push", capsys=capsys)
    assert code == 0 and pushed["to"] == "origin/kx/log" and pushed["pulled"]["tip"] is None

    machines("b")
    code, pulled = run_kx("pull", capsys=capsys)
    assert code == 0 and pulled["new"] == {"tasks": 1, "runs": 2, "submissions": 1} and not pulled["renumbered"]
    rs = runs(capsys)
    assert set(rs) == {r1.name, s.name} and rs[r1.name]["status"] == "done"  # the same numbers as on a
    st = Store(config.load())
    assert not (st.run_dir(r1.id) / "metrics.jsonl").exists()  # no file downloads on a Git pull
    art = st.one("SELECT * FROM artifacts")
    assert not Path(art["path"]).is_absolute() and not (st.comp.store / art["path"]).exists()
    assert [n["text"] for n in st.notes(r1.id)] == ["baseline"]
    assert st.one("SELECT COUNT(*) FROM submissions")[0] == 1 and st.one("SELECT COUNT(*) FROM usage")[0] == 1
    tasks.start(st, t["id"])
    st.update("tasks", {"updated": "2099-01-01T00:00:00+00:00"}, id=t["id"])
    with kx.run("second, on b", config={"seed": 1}) as r2:
        r2.score(0.75, P, breakdown={"f0": 0.75, "f1": 0.75})
    assert run_kx("push", capsys=capsys)[0] == 0

    machines("a")
    code, pulled = run_kx("pull", capsys=capsys)
    assert code == 0 and pulled["new"] == {"runs": 1} and pulled["updated"] == {"tasks": 1} and not pulled["renumbered"]
    assert runs(capsys)[r2.name]["hypothesis"] == "second, on b"
    assert tasks.get(Store(config.load()), t["id"])["status"] == "active"
    code, again = run_kx("pull", capsys=capsys)
    assert again["new"] == {} and again["updated"] == {}  # pulling twice brings nothing twice


def test_small_delta_only_queries_changed_records(machines):
    from kx.ledger import share
    with Store(config.load(machines("a"))) as a, Store(config.load(machines("b"))) as b:
        machines("a")
        run = submittable(None)
        share.push(a)
        share.pull(b)
        a.add_note(run.id, "single note")
        share.push(a)
        sql = []
        b.db.set_trace_callback(sql.append)
        assert share.pull(b)["records"] == 1
        b.db.set_trace_callback(None)
        assert not any(q.startswith(("SELECT * FROM runs", "SELECT * FROM kx_base", "SELECT * FROM notes ORDER")) for q in sql)
        assert b.notes(run.id)[-1]["text"] == "single note"
        assert share.status(b)["pending"] == 0 and share.verify(b)["ok"]


def test_push_without_files_keeps_pending_pins_private(machines, tmp_path, monkeypatch, capsys):
    root = tmp_path / "objects"
    monkeypatch.setenv("KX_STORAGE", str(root))
    with kx.run("metadata only") as r:
        r.step(1, loss=1.5)
        r.artifact("model.pt").write_bytes(b"weights")
    assert run_kx("pin", "r1", "model.pt", capsys=capsys)[0] == 0
    assert not root.exists()
    monkeypatch.setenv("KX_STORAGE", "unavailable")
    code, pushed = run_kx("push", "--no-files", capsys=capsys)
    assert code == 0 and pushed["uploaded"] == 0 and pushed["pending_files"] == 1
    sharing = run_kx("status", capsys=capsys)[1]["sharing"]
    assert sharing["storage"]["error"] and sharing["storage"]["pending"] == 1 and not sharing["pending"]
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    with Store(config.load()) as b:
        assert not b.all("SELECT path FROM kx_files") and not b.all("SELECT * FROM kx_pins")
    machines("a")
    monkeypatch.setenv("KX_STORAGE", str(root))
    assert run_kx("push", capsys=capsys)[1]["uploaded"] > 0
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    assert kx.output("laptop/r1", "metrics.jsonl").is_file()
    assert kx.output("laptop/r1", "model.pt").read_bytes() == b"weights"


def test_offline_pins_survive_failures_and_protect_gc(machines, tmp_path, monkeypatch, capsys):
    from kx.runs import gc
    monkeypatch.delenv("KX_STORAGE", raising=False)
    with kx.run("weights") as run:
        weights = run.artifact("model.pt")
        weights.write_bytes(b"v1")
    code, pin = run_kx("pin", "r1", "model.pt", capsys=capsys)
    assert code == 0 and pin["pending"] == 1
    with Store(config.load()) as st:
        assert "pin" in gc.plan(st, [1])["kept"][0]["why"]
    code, error = run_kx("push", capsys=capsys)
    assert code == 1 and "storage" in error["error"]
    root = tmp_path / "objects"
    monkeypatch.setenv("KX_STORAGE", str(root))
    weights.write_bytes(b"v2")
    code, error = run_kx("push", capsys=capsys)
    assert code == 1 and "pin" in error["fix"] and not root.exists()
    with Store(config.load()) as st:
        assert not st.all("SELECT * FROM kx_files") and st.one("SELECT count(*) FROM kx_pins")[0] == 1
    assert run_kx("pin", "r1", "model.pt", capsys=capsys)[1]["pending"] == 1
    root.write_text("not a folder")
    assert run_kx("push", capsys=capsys)[0] == 1
    assert run_kx("storage", "list", "r1", capsys=capsys)[1][0]["pending"]
    root.unlink()
    assert run_kx("push", capsys=capsys)[1]["pending_files"] == 0
    assert run_kx("pin", "r1", "model.pt", capsys=capsys)[1]["pending"] == 0
    weights.write_bytes(b"v3")
    run_kx("pin", "r1", "model.pt", capsys=capsys)
    assert kx.output(1, "model.pt").read_bytes() == b"v3"
    assert run_kx("pin", "r1", "model.pt", "--remove", capsys=capsys)[1]["removed"] == 1
    assert weights.read_bytes() == b"v3"
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    assert kx.output(run.permanent, "model.pt").read_bytes() == b"v2"


def test_pins_conflicting_with_a_new_publication_require_a_choice(machines, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KX_STORAGE", str(tmp_path / "objects"))
    for machine in ("a", "b"):
        machines(machine)
        (kx.data_dir() / "features").write_text(machine)
        assert run_kx("pin", "data", "features", capsys=capsys)[0] == 0
    machines("a")
    assert run_kx("push", capsys=capsys)[0] == 0
    machines("b")
    code, err = run_kx("push", capsys=capsys)
    assert code == 1 and "changed on another machine" in err["error"]
    info = run_kx("status", capsys=capsys)[1]["sharing"]
    assert info["storage"]["pending"] == 1 and info["storage"]["pending_bytes"] == 1
    assert run_kx("storage", "list", "--pending", capsys=capsys)[1][0]["path"] == "features"
    assert run_kx("pin", "data", "features", capsys=capsys)[0] == 0  # choose ours
    assert run_kx("push", capsys=capsys)[0] == 0
    machines("a")
    assert run_kx("pull", capsys=capsys)[0] == 0
    with pytest.raises(kx.KxError, match="SHA-256"):
        kx.output("data", "features")
    (kx.data_dir() / "features").unlink()
    assert kx.output("data", "features").read_text() == "b"


def test_pins_canceled_or_replaced_in_flight_are_not_published(machines, tmp_path, monkeypatch):
    from kx.ledger import blobs, share
    c = config.load(machines("a"))
    monkeypatch.setenv("KX_STORAGE", str(tmp_path / "objects"))
    with kx.run("weights") as run:
        run.artifact("partial.bin").write_bytes(b"partial")
        run.artifact("cancel.bin").write_bytes(b"cancel")
    upload = blobs._upload

    def interrupt(st, remote, files):
        upload(st, remote, files)
        with Store(c) as other:
            blobs.pin(other, 1, ["cancel.bin"], remove=True)
            run.artifact("partial.bin").write_bytes(b"finished")
            blobs.pin(other, 1, ["partial.bin"])

    with Store(c) as st:
        blobs.pin(st, 1, ["partial.bin", "cancel.bin"])
        with monkeypatch.context() as m:
            m.setattr(blobs, "_upload", interrupt)
            with pytest.raises(kx.KxError, match="changed"):
                share.push(st)
        assert not st.all("SELECT * FROM kx_files")
        assert [x["path"] for x in blobs.listing(st)] == ["partial.bin"]
        share.push(st)
    machines("b")
    with Store(config.load()) as st:
        share.pull(st)
        assert kx.output("r1", "partial.bin").read_bytes() == b"finished"
        assert "cancel.bin" not in [x["path"] for x in blobs.listing(st)]


def test_no_git_remote_says_where_to_set_one(comp, capsys):
    code, err = run_kx("push", capsys=capsys)
    assert code != 0 and "git remote add" in err["fix"]


@pytest.fixture(params=["rclone", "directory"])
def storage(machines, tmp_path, monkeypatch, request):
    root = tmp_path / "cloud"
    if request.param == "rclone":
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "rclone").write_text(f'#!/bin/sh\nexec {sys.executable} {Path(__file__).parent / "fake_rclone.py"} "$@"\n')
        (bin_dir / "rclone").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_RCLONE_ROOT", str(root))
        monkeypatch.setenv("KX_STORAGE", "fake:kx")
        root = root / "fake" / "kx"
    else:
        monkeypatch.setenv("KX_STORAGE", str(root))
    return root / "demo" / "blobs" / "sha256"


def test_storage_lazy_dedup_records_and_submissions(storage, machines, capsys, tmp_path):
    import hashlib
    payload = b"private model contents\0" * 999
    digest = hashlib.sha256(payload).hexdigest()
    a = machines("a")
    r = submittable(a)
    (r.dir / "ckpt").mkdir()
    (r.dir / "ckpt" / "model.bin").write_bytes(payload)
    (r.dir / "unused.bin").write_bytes(b"not to share")
    (r.dir / "stdout.log").write_text("a log")
    (r.dir / "remote.json").write_text('{"ssh":"unshared-host"}')
    assert run_kx("submit", r.name, "-m", "from laptop", "--yes", capsys=capsys)[0] == 0
    with kx.run("another") as other:
        other.step(1, loss=1.5)
        other.log_table("pred", [{"x": 1}])
        other.artifact("same.bin").write_bytes(payload)
    assert run_kx("pin", r.name, "ckpt", capsys=capsys)[0] == 0
    assert run_kx("pin", other.name, "same.bin", capsys=capsys)[0] == 0
    assert not storage.exists()
    derived = kx.data_dir() / "derived"
    derived.mkdir()
    (derived / "features.bin").write_bytes(b"derived")
    assert run_kx("pin", "data", "derived", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    assert (storage / digest[:2] / digest).read_bytes() == payload
    assert len(list(storage.glob(f"*/{digest}"))) == 1
    assert run_kx("push", capsys=capsys)[1]["uploaded"] == 0
    assert run_kx("history", "verify", capsys=capsys)[0] == 0
    paths = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "origin/kx/log"], text=True).splitlines()
    assert len(paths) == 1 and paths[0].endswith(".jsonl")
    log = subprocess.check_output(["git", "show", f"origin/kx/log:{paths[0]}"])
    assert payload not in log and b"unused.bin" not in log and b"unshared-host" not in log
    b = machines("b")
    submittable(b)
    assert run_kx("pull", capsys=capsys)[0] == 0
    code, r = run_kx("show", "laptop/r1", capsys=capsys)
    assert code == 0 and not Path(r["dir"]).exists()
    assert all(not x["local"] for x in r["shared_files"])
    assert {x["role"] for x in r["shared_files"]} == {"record", "submission", "output"}
    code, info = run_kx("status", capsys=capsys)
    status = info["sharing"]["storage"]
    assert status["missing"] == status["files"] == status["objects"] + 1
    code, missing = run_kx("storage", "list", "data", "--missing", capsys=capsys)
    assert code == 0 and [x["path"] for x in missing] == ["derived/features.bin"]
    files = run_kx("storage", "list", "laptop/r1", capsys=capsys)[1]
    assert all(x["run"] == r["run"] and x["permanent"] == r["permanent"] for x in files)
    assert any(x["sha256"] == digest and x["path"] == "ckpt/model.bin" for x in files)
    assert kx.output("laptop/r1", "ckpt/model.bin").read_bytes() == payload
    assert run_kx("fetch", "laptop/r2", "--records", capsys=capsys)[0] == 0
    code, other = run_kx("show", "laptop/r2", capsys=capsys)
    assert other["curves"]["loss"]["last"] == 1.5 and other["objects"][0]["valid"]
    assert not (Path(other["dir"]) / "same.bin").exists()
    assert run_kx("fetch", "laptop/r1", capsys=capsys)[0] == 0
    with Store(config.load()) as st:
        art = st.one("SELECT * FROM artifacts")
        assert (st.comp.store / art["path"]).read_text() == "id,y\n1,0.5\n"
    assert kx.output("laptop/r1", "submission.csv").read_text().startswith("id,y")
    assert run_kx("fetch", "data", "derived", capsys=capsys)[0] == 0
    assert (kx.data_dir() / "derived/features.bin").read_bytes() == b"derived"
    assert run_kx("storage", "list", "data", "--missing", capsys=capsys)[1] == []
    # Fetch the second copy from the local cache even without access to the remote.
    storage.rename(tmp_path / "offline")
    assert kx.output("laptop/r2", "same.bin").read_bytes() == payload
    assert run_kx("status", capsys=capsys)[1]["sharing"]["storage"]["missing"] == 0


def test_bad_files_are_never_installed(storage, machines, capsys, monkeypatch):
    with kx.run("weights") as run:
        run.artifact("weights.pt").write_bytes(b"abcdefgh")
    (run.dir / "link").symlink_to(run.dir / "weights.pt")
    for path in ["link", "../weights.pt", "/weights.pt", ".remote/pid", "remote.json", "sub/../weights.pt"]:
        assert run_kx("pin", "r1", path, capsys=capsys)[0] != 0
    with monkeypatch.context() as m:
        m.setenv("KX_AGENT", "worker")
        assert run_kx("pin", "r1", "weights.pt", capsys=capsys)[0] != 0
        assert run_kx("push", capsys=capsys)[0] != 0
    assert run_kx("pin", "r1", "weights.pt", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    next(storage.glob("*/*")).write_bytes(b"corrupt!")
    machines("b")
    run_kx("pull", capsys=capsys)
    p = kx.run_dir("laptop/r1") / "weights.pt"
    code, err = run_kx("fetch", "r1", "weights.pt", capsys=capsys)
    assert code != 0 and "SHA-256" in err["error"] and not p.exists()
    p.write_bytes(b"existing")
    with pytest.raises(kx.KxError, match="SHA-256"):
        kx.output("r1", "weights.pt")
    assert p.read_bytes() == b"existing"


def test_reject_modified_log_atomically_and_allow_backup(machines, tmp_path, capsys, monkeypatch):
    from kx.ledger import share
    a = machines("a")
    submittable(a)
    with Store(config.load()) as st:
        tip = share.push(st)["tip"]
    other = tmp_path / "tamper"
    git(tmp_path, "clone", "-b", "kx/log", str(tmp_path / "origin.git"), str(other))
    next(other.glob("events/*/*.jsonl")).write_text("invalid")
    git(other, "commit", "-am", "replace a published batch")
    git(other, "push")
    git(a, "fetch")
    with pytest.raises(kx.KxError, match="edited or deleted"):
        Store(config.load())
    assert run_kx("backup", capsys=capsys)[0] == 0
    monkeypatch.setenv("KX_AUTO_IMPORT", "0")
    with Store(config.load()) as st:
        assert st.setting("history_tip") == tip and st.get_run(st.resolve(1))["status"] == "done"
    with Store(config.load(machines("b"))) as st:
        with pytest.raises(kx.KxError, match="damaged batch"):
            share.pull(st)
        assert not st.setting("history_tip") and not st.one("SELECT id FROM runs")


def test_changes_during_push_remain_pending_and_batches_split(machines, monkeypatch):
    from kx.ledger import gitlog, share
    with Store(config.load(machines("a"))) as a, Store(config.load(machines("b"))) as b:
        for n in range(12):
            tasks.add(a, "before " + str(n))
        monkeypatch.setattr(gitlog, "BATCH_BYTES", 800)
        send = gitlog.GitLog.send

        def concurrent(log, commit):
            tasks.edit(a, 1, title="after")
            return send(log, commit)
        monkeypatch.setattr(gitlog.GitLog, "send", concurrent)
        share.push(a)
        assert share.status(a)["pending"] == 1
        share.pull(b)
        assert tasks.get(b, 1)["title"] == "before 0"
        assert share.verify(b)["batches"] > 1
        monkeypatch.setattr(gitlog.GitLog, "send", send)
        share.push(a)
        share.pull(b)
        assert tasks.get(b, 1)["title"] == "after" and not share.status(a)["pending"]


def test_full_reference_graph_approvals_and_auto_import(machines, capsys, tmp_path, monkeypatch):
    from kx.board import findings
    from kx.ledger import share
    a = machines("a")
    r1 = submittable(None)
    with Store(config.load()) as st:
        tasks.add(st, "from A")
        findings.add(st, "laptop", [1])
    b = machines("b")
    submittable(None)
    with kx.run("another", parent="r1") as r2:
        r2.note("compared with r1")
    with Store(config.load()) as st:
        btask = tasks.add(st, "from B")
        tasks.add(st, "after", depends=["T1"])
        tasks.wait(st, 1, 'kx submit r1 -m "mention r1" --yes')
        tasks.wait(st, 2, "run:r1")
        findings.add(st, "desktop on r1", [1, 2], task=btask["id"])
        findings.add(st, "replacement", [2])
        findings.review(st, 1, "superseded", by=2)
        origin = st.portable("runs", st.resolve(1))
        uid = st.get_run(st.resolve(1))["uid"]
        share.push(st)
    machines("a")
    # Keep both the staged and unstaged edits intact while publishing records.
    (a / "new.py").write_text("staged")
    git(a, "add", "new.py")
    (a / "new.py").write_text("modified")
    git(a, "pull", "--ff-only")
    code, shown = run_kx("show", "desktop/r1", capsys=capsys)
    assert code == 0 and shown["uid"] == uid and shown["permanent"] == origin
    with Store(config.load()) as st:
        local = st.resolve(origin)
        assert st.resolve("r1") == r1.id and local != r1.id
        assert st.get_run(st.resolve("desktop/r2"))["parent"] == local
        from kx.runs.table import expand
        assert expand(st, ["desktop/r1..r2"]) == expand(st, ["desktop/r1..desktop/r2"]) == [local, st.resolve("desktop/r2")]
        assert st.notes(st.resolve("desktop/r2"))[0]["text"] == "compared with r1"
        t = tasks.get(st, "desktop/T1")
        assert t["n"] != 1 and t["waiting_on"] == f"kx submit {local} -m 'mention r1' --yes"
        next_t = tasks.get(st, "desktop/T2")
        assert next_t["depends"] == [t["id"]] and next_t["waiting_on"] == f"run:{local}"
        f = findings.get(st, "desktop/F1")
        assert f["task"] == t["id"] and f["evidence"] == [local, st.resolve("desktop/r2")]
        assert f["superseded_by"] == findings.get(st, "desktop/F2")["id"]
        assert f["text"] == "desktop on r1" and f["evidence_refs"][0] == origin
        assert r1.uid == st.get_run(st.resolve(1))["uid"] and r1.permanent == st.portable("runs", st.resolve(1))
        assert tasks.wait(st, 1, "task:desktop/T1")["waiting_on"] == f"task:{t['id']}"
        assert tasks.wait(st, 1, "desktop/T1")["waiting_on"] == t["id"]
        wait = tasks.wait(st, 1, "run:desktop/r1")
        assert wait["waiting_on"] == f"run:{local}" and tasks.waiting_resolved(st, wait)
        assert share.push(st)["records"] > 0
        assert share.push(st)["records"] == 0
        assert share.verify(st)["ok"]
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=a, text=True) == "AM new.py\n"
    assert subprocess.check_output(["git", "branch", "--show-current"], cwd=a, text=True).strip() == "main"
    c = tmp_path / "third"
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(c))
    monkeypatch.chdir(c)
    with Store(config.load(), create=True) as st:
        assert st.get_run(st.resolve(origin))["uid"] == uid
        assert st.resolve("desktop/r1") != st.resolve("laptop/r1")
        assert tasks.get(st, "desktop/T1")["waiting_on"] == f"kx submit {st.resolve(origin)} -m 'mention r1' --yes"
        assert not share.status(st)["pending"]
        assert not st.run_dir(st.resolve(1)).exists()
    assert not (c / "events").exists() and not (b / "events").exists()


def test_approvals_bind_only_real_targets_after_renumbering(machines, capsys):
    from kx.board import decide
    from kx.ledger import share
    from kx.ledger.records import Codec

    r = submittable(None)
    with Store(config.load()) as st:
        for request in ("kx submit -m r1 --why=r1 r1 --yes", "kx dataset push --create r1 r1 -m r1",
                        "kx gc --failed-days 1 r1 --yes", "kx gc --yes", "kx submit -m r1 best", "person: set r1 = 0.1?"):
            t = tasks.add(st, "test " + request)
            tasks.wait(st, t["id"], request)
        share.push(st, files=False)
    machines("b")
    submittable(None)
    with Store(config.load()) as st:
        share.pull(st)
        here = st.resolve(r.permanent)
        assert st.get_run(here)["n"] == 2
        waits = [row["waiting_on"] for row in st.all("SELECT waiting_on FROM tasks ORDER BY n")]
        assert waits[:3] == [f"kx submit -m r1 --why=r1 {here} --yes", f"kx dataset push --create {here} r1 -m r1",
                             f"kx gc --failed-days 1 {here} --yes"]
        assert all(w.startswith("person: review") for w in waits[3:5])
        assert waits[5] == "person: set r1 = 0.1?"
        from kx.ledger import reconcile
        assert {k[0] for k in reconcile.pending(st)} == {"runs", "scores"}  # the unrelated local run
        assert share.verify(st)["ok"]
        packed = Codec(st)._pack_wait(waits[0])
        packed["command"][2], packed["command"][4] = packed["command"][4], "r1"
        with pytest.raises(kx.KxError, match="unbound"):
            Codec(st)._unpack_wait(packed)
        assert decide.settle(st, ("submit",), st.resolve(1), "wrong target") == []
        assert decide.settle(st, ("submit",), here, "right target") == [st.resolve(1, "tasks")]
    for flags in ("--ye", "-yy", "--help", "--invalid", "'", "-m --yes hello"):
        assert decide.command(f"kx submit r1 -m msg {flags}") is None
    assert capsys.readouterr().out == ""


def test_simultaneous_push_retries_from_new_tip(machines, monkeypatch):
    from kx.ledger import share
    from kx.ledger.gitlog import GitLog
    with Store(config.load(machines("a"))) as a, Store(config.load(machines("b"))) as b:
        tasks.add(a, "A")
        tasks.add(b, "B")
        old_send = GitLog.send
        first = True

        def race(log, commit):
            nonlocal first
            if first:
                first = False
                share.push(b)
            return old_send(log, commit)
        monkeypatch.setattr(GitLog, "send", race)
        share.push(a)
        share.pull(b)
        for st in (a, b):
            assert tasks.get(st, "laptop/T1")["title"] == "A"
            assert tasks.get(st, "desktop/T1")["title"] == "B"
            assert share.verify(st)["records"] == 2


def test_three_simultaneous_first_pushes_keep_every_assignment(machines, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from kx.ledger import share
    from kx.ledger.gitlog import GitLog

    roots = [machines("a"), machines("b"), tmp_path / "server"]
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(roots[-1]))
    monkeypatch.setenv("KX_MACHINE", "server")
    for root in roots:
        with Store(config.load(root), create=True) as st:
            tasks.add(st, st.origin.split("~")[0])
    # All three prepare an independent first commit before any Git process can publish.
    barrier = Barrier(len(roots))
    send = GitLog.send

    def race(log, commit):
        if not log.st.setting("history_tip"):
            barrier.wait(timeout=30)
        return send(log, commit)

    def publish(root):
        with Store(config.load(root)) as st:
            return share.push(st)["pulled"]

    monkeypatch.setattr(GitLog, "send", race)
    with ThreadPoolExecutor(max_workers=len(roots)) as pool:
        imports = list(pool.map(publish, roots))
    assert sorted(len(d["assigned"]) for d in imports) == [0, 1, 2]
    with Store(config.load(roots[0])) as st:
        share.pull(st)
        assert tasks.get(st, "T1")["title"] == "laptop"
        for name in ("laptop", "desktop", "server"):
            assert tasks.get(st, name + "/T1")["title"] == name
        assert share.verify(st)["records"] == 3 and not share.status(st)["pending"]
    fresh = tmp_path / "fresh"
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(fresh))
    with Store(config.load(fresh), create=True, import_log=False) as st:
        result = share.import_fetched(st)
        assert len(result["renumbered"]) == len(result["assigned"]) == 2
        for ref, label in result["assigned"].items():
            assert tasks.get(st, ref)["uid"] == tasks.get(st, label)["uid"]


def test_disjoint_edits_conflict_resolution_and_tag_removal(machines, capsys):
    from kx.ledger import share
    with Store(config.load(machines("a"))) as a, Store(config.load(machines("b"))) as b:
        machines("a")
        submittable(None)
        a.add_tags(a.resolve(1), ["data"])
        tasks.add(a, "base")
        share.push(a)
        share.pull(b)
        a.remove_tags(a.resolve(1), ["data"])
        tasks.edit(a, 1, priority=2)
        tasks.edit(b, 1, body="different field")
        share.push(a)
        share.push(b)
        share.pull(a)
        assert tasks.get(a, 1)["body"] == "different field" and tasks.get(b, 1)["priority"] == 2
        assert not b.tags(b.resolve(1))
        tasks.finish(a, 1, "positive", "win")
        tasks.finish(b, 1, "negative", "loss")
        share.push(a)
        machines("b")
        assert run_kx("push", capsys=capsys)[0] == 1
        code, conflict = run_kx("history", "conflicts", capsys=capsys)
        assert code == 0 and conflict[0]["ours"]["outcome"] == "loss" and conflict[0]["theirs"]["outcome"] == "win"
        assert run_kx("history", "resolve", "1", "--ours", capsys=capsys)[0] == 0
        share.push(b)
        share.pull(a)
        assert tasks.get(a, 1)["outcome"] == "loss"
        assert share.verify(a)["ok"]


def test_conflicting_approvals_need_review(machines, capsys):
    from kx.ledger import share
    with Store(config.load(machines("a"))) as a, Store(config.load(machines("b"))) as b:
        machines("a")
        submittable(None)
        tasks.add(a, "should we submit?")
        share.push(a)
        share.pull(b)
        tasks.wait(a, 1, "kx submit r1 -m first --yes")
        tasks.wait(b, 1, "kx submit r1 -m second --yes")
        share.push(a)
        assert share.pull(b)["conflicts"]
        machines("b")
        code, result = run_kx("status", capsys=capsys)
        kinds = {x["kind"] for x in result["needs_you"]}
        assert code == 0 and "history_conflict" in kinds and "task_waits_on_you" not in kinds
        assert result["sharing"]["conflicts"] == 1
        from kx.board import decide
        assert not decide.settle(b, ("submit",), b.resolve(1), "unrelated submission")
        code, err = run_kx("approve", "laptop/T1", "--yes", capsys=capsys)
        assert code == 1 and err["fix"] == "kx history conflicts"
        assert not b.one("SELECT * FROM submissions")
        assert run_kx("history", "resolve", "1", "--theirs", capsys=capsys)[0] == 0
        assert tasks.get(b, 1)["waiting_on"].endswith("first --yes")
        assert not share.status(b)["pending"]


def test_remote_branch_identifies_the_task_after_a_collision(machines):
    from kx.ledger import share
    with Store(config.load()) as a:
        original = tasks.add(a, "fit the new model")
        _, branch = tasks.make_worktree(a, original)
        git(a.comp.root, "push", "origin", branch)
        share.push(a)
    root = machines("b")
    with Store(config.load()) as b:
        local = tasks.add(b, "unrelated")
        assert original["n"] == local["n"]
    git(root, "fetch", "origin")
    git(root, "switch", "--track", f"origin/{branch}")
    with Store(config.load()) as b:
        assert tasks.current(b, root) == tasks.get(b, "laptop/T1")["id"] != local["id"]
        with kx.run("using this branch") as r:
            assert b.get_run(r.id)["task"] == tasks.get(b, original["permanent"])["id"]


def test_resume_or_merge_a_fetched_task_without_reusing_a_local_number(machines, monkeypatch):
    from conftest import commit
    from kx.ledger import share
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@localhost")
    with Store(config.load()) as a:
        with kx.run("T1 original work"):
            pass
        original = tasks.add(a, "fit the new model")
        path, branch = tasks.make_worktree(a, original)
        (path / "train.py").write_text("print('the original work')")
        commit(path)
        git(path, "push", "origin", branch)
        tasks.edit(a, original["id"], title="renamed after the push")
        share.push(a)
    root = machines("b")
    with Store(config.load()) as b:
        tasks.add(b, "unrelated")
        git(root, "fetch")
        share.import_fetched(b)
        other = tasks.get(b, "laptop/T1")
        assert other["n"] == 2
        wt, resumed = tasks.make_worktree(b, other)
        assert resumed == branch and (wt / "train.py").is_file() and tasks.current(b, wt) == other["id"]
        assert not (root / "train.py").exists()
        tasks.merge(b, other["permanent"])
        assert (root / "train.py").read_text() == (wt / "train.py").read_text()


@pytest.mark.parametrize("first", ["a", "b"])
def test_kaggle_receipt_before_git(first, machines, capsys, fake_kaggle):
    from kx.kaggle import submit
    from kx.ledger import share
    a = machines("a")
    run = submittable(a)
    assert run_kx("submit", run.name, "-m", "one", "--yes", capsys=capsys)[0] == 0
    with Store(config.load(a)) as sa, Store(config.load(machines("b"))) as sb:
        submittable(None)
        submit.sync_submissions(sb, fake_kaggle.remote)
        assert submit.find(sb, 1)["run_id"] is None  # the desktop's r1 is unrelated
        assert submit.find(sa, 1)["uid"] == submit.find(sb, 1)["uid"]
        tasks.add(sb, "watch")
        tasks.wait(sb, 1, "submission:desktop/S1")
        primary, other = (sa, sb) if first == "a" else (sb, sa)
        share.push(primary)
        share.push(other)
        share.pull(primary)
        for st in (sa, sb):
            assert st.one("SELECT count(*) FROM submissions")[0] == 1
            sub = submit.find(st, "desktop/S1")
            assert submit.find(st, "laptop/S1") == sub
            assert sub["status"] == "complete" and sub["public"] == 0.5 and sub["ref"] == "1001"
            assert sub["run_id"] == st.resolve("laptop/r1") and sub["kind"] == "file" and sub["artifact"]
            assert tasks.waiting_resolved(st, tasks.get(st, "desktop/T1"))
            assert st.one("SELECT value FROM scores WHERE protocol_id='kaggle:public' AND run_id=?", (sub["run_id"],))[0] == 0.5
            assert submit.sync_submissions(st, fake_kaggle.remote)["updated"] == 0
            assert st.one("SELECT count(*) FROM usage WHERE metric='submissions'")[0] == 1
            assert share.verify(st)["ok"] and not share.status(st)["pending"]


def test_two_submitted_snapshots_and_partial_dataset(storage, machines, capsys):
    from kx.kaggle import submit
    from kx.remote import execute
    a = machines("a")
    r = submittable(a)
    for i in range(2):
        (r.dir / "submission.csv").write_text(f"id,y\n1,{i}\n")
        assert run_kx("submit", r.name, "-m", f"try {i}", "--yes", capsys=capsys)[0] == 0
    derived = kx.data_dir() / "features"
    derived.mkdir()
    for part in ["a", "b"]:
        (derived / part).write_text(part)
    assert run_kx("pin", "data", "features", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[1]["uploaded"] == 0
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    with pytest.raises(kx.KxError, match="multiple submissions"):
        kx.output(r.permanent, "submission.csv")
    with Store(config.load()) as st:
        for i in range(2):
            sha = submit.find(st, f"laptop/S{i + 1}")["artifact"]
            assert kx.output(r.permanent, f"{sha}/submission.csv").read_text() == f"id,y\n1,{i}\n"
    assert kx.output("data", "features/a").read_text() == "a"
    assert not (kx.data_dir() / "features/b").exists()
    assert execute.check_needs(config.load(), ["features"]) == ["features"]
    assert (kx.data_dir() / "features/b").read_text() == "b"


def test_fetched_simulation_can_be_smoke_tested(machines, capsys, tmp_path, monkeypatch):
    import io
    import tarfile
    from kx.kaggle import artifacts
    monkeypatch.setenv("KX_STORAGE", str(tmp_path / "objects"))
    with kx.run("simulation") as run:
        with tarfile.open(run.artifact("agent.tar.gz"), "w:gz") as archive:
            data = b"def play(obs): return 1\n"
            main = tarfile.TarInfo("main.py")
            main.size = len(data)
            archive.addfile(main, io.BytesIO(data))
    assert run_kx("pin", "r1", "agent.tar.gz", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    with Store(config.load()) as st:
        st.comp.kind = "simulation"
        art = artifacts.build(st, st.resolve(run.permanent), "agent.tar.gz")
        ok, log = artifacts.smoke(st, art)
        assert ok and "loaded play" in log, log


def test_brief_includes_late_arrivals_once_per_person(machines, capsys, monkeypatch):
    from kx.board import findings
    from kx.ledger import share
    from kx.views import brief

    old = "2024-01-02T03:04:05+00:00"
    r = scored_run("offline", {"f0": 0.8, "f1": 0.9})
    with Store(config.load()) as st:
        f = findings.add(st, "offline result", [r.id])
        t = tasks.add(st, "test the model")
        st.update("runs", {"finished": old}, id=r.id)
        st.update("findings", {"ts": old}, id=f["id"])
        st.update("tasks", {"created": old, "updated": old}, id=t["id"])
        sub = st.new("submissions", {"created": old, "status": "complete", "public": 0.7})
        st.insert("submission_scores", {"submission_id": sub, "ts": old, "public": 0.7})
        st.insert("usage", {"ts": old, "actor": "ana", "writer": st.writer, "metric": "gpu_hours", "amount": 3})
        share.push(st, files=False)
    b = machines("b")
    with Store(config.load()) as st:
        brief.mark(st)
        brief.mark(st, "teammate")
    git(b, "fetch", "origin")
    assert runs(capsys)[r.name]["hypothesis"] == "offline"  # an unrelated command imports first
    assert run_kx("pull", capsys=capsys)[1]["records"] == 0
    assert brief.empty(run_kx("brief", "--hours", "1", capsys=capsys)[1]["changes"])
    changes = run_kx("brief", "--mark", capsys=capsys)[1]["changes"]
    assert changes["runs"]["done"] == 1 and changes["best"]["run"] == r.name
    assert changes["findings"][0]["text"] == "offline result"
    assert changes["tasks_added"][0]["title"] == "test the model"
    assert changes["submissions"][0]["public"] == 0.7 and changes["used"] == {"gpu_hours": 3}
    with Store(config.load()) as st:
        assert st.get_run(r.id)["finished"] == old
        assert brief.empty(brief.brief(st)["changes"])
        assert not share.status(st)["pending"]
        monkeypatch.setenv("KX_AUTHOR", "teammate")
        assert brief.brief(st)["changes"] == changes
        brief.mark(st)
    machines("a")
    with Store(config.load()) as st:
        st.update("tasks", {"status": "done", "updated": "2024-02-01"}, id=t["id"])
        st.update("findings", {"status": "withdrawn", "reviewed": "2024-02-01"}, id=f["id"])
        st.update("runs", {"hypothesis": "same run, edited"}, id=r.id)
        share.push(st, files=False)
    machines("b")
    with Store(config.load()) as st:
        share.pull(st)
        changes = brief.brief(st)["changes"]
        assert not changes["tasks_added"] and not changes["findings"] and not changes["runs"]["done"]
        assert changes["tasks"][0]["id"] == t["id"] and changes["findings_reviewed"][0]["id"] == f["id"]


def test_work_on_both_machines_at_once_is_merged_not_lost(machines, capsys):
    from kx.views.dashboard import history

    first = scored_run("shared", {"f0": 0.6, "f1": 0.6})
    with Store(config.load()) as st:
        st.update("runs", {"created": "2025-01-01"}, id=first.id)
    run_kx("push", capsys=capsys)
    machines("b")
    run_kx("pull", capsys=capsys)
    b_run = scored_run("made on b", {"f0": 0.65, "f1": 0.65})
    with Store(config.load()) as st:
        st.update("runs", {"created": "2025-01-02"}, id=b_run.id)
        tb = tasks.add(st, "task from b")
    machines("a")
    a_run = scored_run("made on a", {"f0": 0.7, "f1": 0.7})
    with Store(config.load()) as st:
        st.update("runs", {"created": "2025-01-03"}, id=a_run.id)
        ta = tasks.add(st, "task from a")
    assert a_run.id.startswith("r0002-") and b_run.id.startswith("r0002-")
    assert ta["n"] == tb["n"] == 1
    run_kx("push", capsys=capsys)

    machines("b")
    code, res = run_kx("push", capsys=capsys)  # b merges a's push first, then leaves the union
    pulled = res["pulled"]
    assert pulled["new"] == {"tasks": 1, "runs": 1}
    assert set(pulled["renumbered"]) == {"r0002", "T1"}
    hyps = sorted(r["hypothesis"] for r in runs(capsys).values())
    assert hyps == ["made on a", "made on b", "shared"]
    moved = pulled["renumbered"]["r0002"]
    st = Store(config.load())
    assert st.resolve("laptop/r2") == moved
    assert st.resolve("desktop/r2") == b_run.id
    on_b = history(Path.cwd())["points"]

    machines("a")
    code, res = run_kx("pull", capsys=capsys)
    assert res["new"] == {"tasks": 1, "runs": 1}
    assert sorted(r["hypothesis"] for r in runs(capsys).values()) == hyps
    assert run_kx("pull", capsys=capsys)[1]["new"] == {}
    # B ran first but was imported last on A. The chart keeps both machines' local labels.
    on_a = history(Path.cwd())["points"]
    assert [p["n"] for p in on_a] == [1, 3, 2]
    assert [p["n"] for p in on_b] == [1, 2, 3]
    assert [p["permanent"] for p in on_a] == [p["permanent"] for p in on_b]
    assert [p["best"] for p in on_a] == [p["best"] for p in on_b] == [0.6, 0.65, 0.7]


def test_one_directory_can_span_storage_and_the_executor(machines, tmp_path, monkeypatch, capsys):
    import json
    from kx.kaggle import artifacts
    from kx.remote import execute
    remote = tmp_path / "executor"
    (remote / "out" / "ckpt").mkdir(parents=True)
    cloud = tmp_path / "storage"
    monkeypatch.setenv("KX_STORAGE", str(cloud))
    with kx.run("weights") as run:
        (run.dir / "ckpt").mkdir()
        model = run.artifact("ckpt/best.pt")
        model.write_bytes(b"right")
    info = {"host": "box", "local": True, "dir": str(remote), "path": str(remote),
            "on_host": [{"path": "ckpt/last.pt", "bytes": 7}]}
    (run.dir / "remote.json").write_text(json.dumps(info))
    last = remote / "out" / "ckpt" / "last.pt"
    last.write_bytes(b"on host")
    alternate = remote / "out" / "ckpt" / "best.pt"
    alternate.write_bytes(b"wrong")
    # Pinning is local and never reaches out to the host.
    code, err = run_kx("pin", "r1", "ckpt/last.pt", capsys=capsys)
    assert code != 0 and "kx fetch" in err["fix"]
    assert run_kx("pin", "r1", "ckpt/best.pt", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    model.unlink()
    code, fetched = run_kx("fetch", "r1", "ckpt", capsys=capsys)
    assert code == 0 and set(fetched["fetched"]) == {"ckpt/best.pt", "ckpt/last.pt"}
    assert model.read_bytes() == b"right" and (run.dir / "ckpt" / "last.pt").read_bytes() == b"on host"
    cloud.rename(tmp_path / "offline")
    model.unlink()
    with pytest.raises(kx.KxError, match="SHA-256"):
        kx.output("r1", "ckpt/best.pt")
    assert not model.exists()
    alternate.write_bytes(b"right")
    assert kx.output("r1", "ckpt/best.pt").read_bytes() == b"right"
    model.write_bytes(b"wrong")
    with Store(config.load()) as st:
        with pytest.raises(kx.KxError, match="SHA-256"):
            artifacts.build(st, run.id, "ckpt/best.pt")
    with pytest.raises(kx.KxError, match="SHA-256"):
        execute._inputs(config.load(), ["r1:ckpt/best.pt"])
    assert model.read_bytes() == b"wrong"
    code, err = run_kx("fetch", "r1", "absent.pt", capsys=capsys)
    assert code == 1 and "absent.pt" in err["error"]
    info["host_copy"] = "removed"
    (run.dir / "remote.json").write_text(json.dumps(info))
    with pytest.raises(kx.KxError, match="no copy"):
        kx.output("r1", "absent.pt")
    assert run_kx("fetch", "r1", "absent.pt", capsys=capsys)[0] == 1


def test_directory_without_hardlinks_keeps_local_files(tmp_path, monkeypatch):
    import errno
    from kx.kaggle.artifacts import sha256
    from kx.ledger import blobs

    def unsupported(*_):
        raise OSError(errno.ENOTSUP, "no hard links")

    monkeypatch.setattr(os, "link", unsupported)
    src, dest = tmp_path / "source", tmp_path / "target"
    src.write_bytes(b"weights")
    assert blobs._install(dest, sha256(src), 7, src)
    assert dest.read_bytes() == b"weights" and not blobs._install(dest, sha256(src), 7, src)
    dest.write_bytes(b"changed")
    with pytest.raises(kx.KxError, match="mismatch"):
        blobs._install(dest, sha256(src), 7, src)
    assert dest.read_bytes() == b"changed"


def test_real_rclone_local_alias(machines, tmp_path, monkeypatch, capsys):
    import shutil
    if not shutil.which("rclone"):
        pytest.skip("rclone unavailable")
    conf = tmp_path / "rclone.conf"
    conf.write_text(f"[localtest]\ntype = alias\nremote = {tmp_path}/files\n")
    monkeypatch.setenv("RCLONE_CONFIG", str(conf))
    monkeypatch.setenv("KX_STORAGE", "localtest:kx")
    with kx.run("weights") as run:
        run.artifact("model.pt").write_bytes(b"test" * 1000)
    for _ in range(2):
        assert run_kx("pin", "r1", "model.pt", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    assert kx.output("laptop/r1", "model.pt").read_bytes() == b"test" * 1000


def test_remote_job_can_reuse_a_pinned_model_after_collision(machines, capsys, tmp_path, monkeypatch):
    from kx.remote import hosts
    from conftest import commit
    monkeypatch.setattr(hosts.Transport, "POLL_S", (0.1,))
    monkeypatch.setenv("KX_STORAGE", str(tmp_path / "objects"))
    with kx.run("weights") as original:
        original.artifact("model.pt").write_bytes(b"right")
    assert run_kx("pin", "r1", "model.pt", capsys=capsys)[0] == 0
    features = kx.data_dir() / "features"
    features.mkdir()
    (features / "a.bin").write_bytes(b"selected")
    assert run_kx("pin", "data", "features", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    b = machines("b")
    # The receiving workspace has only the Git clone, as after kx init --no-data.
    (b / ".kx" / "store" / "data").rename(tmp_path / "unstaged")
    with kx.run("unrelated") as local:
        local.artifact("model.pt").write_bytes(b"wrong")
    assert run_kx("pull", capsys=capsys)[0] == 0
    box = tmp_path / "job"
    with (b / "comp.yaml").open("a") as f:
        f.write(f"hosts:\n  box: {{local: true, dir: {box}, python: {sys.executable}}}\n")
    (b / "use.py").write_text(f"""
import kx
assert kx.output("laptop/r1", "model.pt").read_bytes() == b"right"
assert kx.output("LAPTOP/r0001", "model.pt").read_bytes() == b"right"
assert kx.data_version().startswith("inputs:")
assert kx.output("data", "features/a.bin").read_bytes() == b"selected"
assert not (kx.data_dir() / "train.csv").exists()
assert kx.output("{original.permanent}", "model.pt").read_bytes() == b"right"
try:
    kx.output("r1", "model.pt")
except kx.KxError as e:
    assert "--needs" in e.fix
else:
    raise AssertionError("an unrelated local number got the staged model")
""")
    commit(b, "uses the other machine's model")
    from kx.cli.main import main
    code = main(["exec", "--json", "--on", "box", "--needs", "laptop/r1:model.pt", "--needs", "features", "--", "python", "use.py"])
    assert code == 0, capsys.readouterr()
    capsys.readouterr()
    run = run_kx("show", "latest", capsys=capsys)[1]
    assert original.permanent in run["notes"][0]["text"] and "sha256" in run["notes"][0]["text"]


def test_same_hostname_and_future_prose_labels(machines, monkeypatch, tmp_path):
    from kx.ledger import refs, share
    a = machines("a")
    with kx.run("only") as one:
        one.note("F1 on a T4, set r1 = 0.1, no r2 yet")
    with Store(config.load(a)) as sa:
        for i in range(4):
            tasks.add(sa, f"task {i}")
        tasks.wait(sa, "T1", "kx submit -m laptop/r1 laptop/r1 --yes")
        from kx.board import findings
        findings.add(sa, "F1", [one.id])
        share.push(sa)
    second = tmp_path / "another-laptop"
    git(tmp_path, "clone", "-q", "--single-branch", str(tmp_path / "origin.git"), str(second))
    monkeypatch.chdir(second)
    with Store(config.load(), create=True) as st:
        with kx.run("other") as two:
            pass
        share.pull(st)
        assert two.permanent.startswith("laptop~") and two.permanent != one.permanent
        assert st.resolve(two.permanent) == two.id and st.resolve(one.permanent) == st.resolve(2)
        with pytest.raises(kx.KxError, match="ambiguous"):
            st.resolve("laptop/r1")
        assert refs.describe(st, "r1")["qualified"] == two.permanent
        assert tasks.get(st, "T1")["waiting_on"] == f"kx submit -m laptop/r1 {st.resolve(2)} --yes"
        assert st.notes(st.resolve(2))[0]["text"] == "F1 on a T4, set r1 = 0.1, no r2 yet"
        share.push(st)
        assert share.verify(st)["ok"] and not share.status(st)["pending"]
    with Store(config.load(a)) as sa:
        share.pull(sa)
        assert sa.resolve(one.permanent) == one.id and sa.resolve(two.permanent) == sa.resolve(2)
        assert tasks.get(sa, "T1")["waiting_on"] == f"kx submit -m laptop/r1 {one.id} --yes"
        assert sa.notes(one.id)[0]["text"] == "F1 on a T4, set r1 = 0.1, no r2 yet"
        assert not share.status(sa)["pending"]


def test_v31_logs_survive_upgrade_and_colliding_hostnames(machines, monkeypatch):
    """Two v3.1 projects, even with the same user, machine, number and generated name, remain independent."""
    import json
    from kx.board import findings
    from kx.ledger import names, share
    from kx.ledger.store import now

    monkeypatch.setattr(names, "fresh", lambda used: "calm-sun")
    saved = {}
    for host in ("a", "b"):
        machines(host)
        monkeypatch.setenv("KX_MACHINE", "same")
        with kx.run(host) as run:
            run.artifact("model.pt").write_bytes(host.encode())
            run.note("v3.1")
        with Store(config.load()) as st:
            task = tasks.add(st, "test " + host)
            finding = findings.add(st, host, [run.id], task=task["id"])
            sub = st.new("submissions", {"run_id": run.id, "task": task["id"], "created": now(), "status": "submitted"})
            tasks.wait(st, task["id"], "submission:" + sub)
            st.set_setting("seen", {"test": "2024-01-01"})
            st.x("INSERT INTO workers(id,agent,harness,started,finished) VALUES('local','w','test',?,?)", (now(), now()))
            # Reproduce the old on-disk contract, without private sharing state or Git identity columns.
            st.x("PRAGMA user_version=3")
            log = st.log_path
        (st.comp.store / "sharing.sqlite").unlink()
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        for entry in entries:
            for field in ("uid", "origin", "origin_id"):
                entry.get("row", {}).pop(field, None)
        original = "".join(json.dumps(e) + "\n" for e in entries).encode()
        log.write_bytes(original)
        with Store(config.load()) as st:
            assert st.setting("seen") == {"test": "2024-01-01"} and st.one("SELECT count(*) FROM workers")[0] == 1
            assert st.resolve(1) == run.id and st.notes(run.id)[0]["text"] == "v3.1"
            assert findings.get(st, finding["id"])["evidence"] == [run.id]
            assert tasks.get(st, task["id"])["waiting_on"] == "submission:" + sub
            assert log.read_bytes() == original
            saved[host] = [st.portable(t, st.resolve(1, t)) for t in ("runs", "tasks", "findings", "submissions")]
            share.push(st, files=False)

    assert saved["a"][0] != saved["b"][0]
    for host in ("a", "b"):
        machines(host)
        monkeypatch.setenv("KX_MACHINE", "same")
        with Store(config.load()) as st:
            share.pull(st)
            assert not share.status(st)["pending"] and share.verify(st)["ok"]
            db = st.comp.db_path
        db.unlink()
        with Store(config.load()) as st:
            assert st.resolve(1) == st.resolve(saved[host][0])
            assert (st.run_dir(st.resolve(1)) / "model.pt").read_bytes() == host.encode()
            with pytest.raises(kx.KxError, match="ambiguous"):
                st.resolve("same/r1")
            for origin, (r, t, f, sub) in saved.items():
                local = st.resolve(r)
                assert st.get_run(local)["hypothesis"] == origin
                assert st.local_origin(st.get_run(local)["origin"]) == (origin == host)
                assert findings.get(st, f)["evidence"] == [local]
                assert tasks.get(st, t)["waiting_on"] == "submission:" + st.resolve(sub, "submissions")
            assert not share.status(st)["pending"]


@pytest.mark.parametrize("lost", ["log", "sharing", "both"])
def test_git_replay_recovers_local_numbers_without_reusing_another_run_folder(machines, tmp_path, lost):
    from kx.ledger import share
    with kx.run("local") as local:
        model = local.artifact("model.pt")
        model.write_bytes(b"local")
    machines("b")
    with kx.run("other") as other:
        pass
    with Store(config.load()) as st:
        share.push(st)
    machines("a")
    comp = config.load()
    with Store(comp) as st:
        share.push(st)
        writer = st.origin
        assigned = st.resolve(other.permanent)
        assert st.resolve(local.permanent) == local.id and assigned == st.resolve(2)
        assert share.verify(st)["ok"]
    if lost in ("log", "both"):
        comp.log_dir.rename(tmp_path / "old-log")
    if lost in ("sharing", "both"):
        (comp.store / "sharing.sqlite").rename(tmp_path / "old-sharing.db")
    comp.db_path.unlink()
    with Store(comp, create=True) as st:
        assert st.origin == writer and st.resolve(local.permanent) == local.id
        assert st.resolve(other.permanent) == assigned and st.resolve(1) == local.id
        assert not share.status(st)["pending"] and share.verify(st)["ok"]
        assert model.read_bytes() == b"local"
    with kx.run("new") as new:
        assert new.id.startswith("r0003-") and model.read_bytes() == b"local"


def test_replay_handoff_keeps_input_identity_under_colliding_numbers(machines, storage, capsys):
    """Code and outputs travel by explicit pin. The name inside a script still means the run it saw on A."""
    from conftest import commit

    a = machines("a")
    (a / "train.py").write_text("raise SystemExit('wrong code')\n")
    commit(a)
    with kx.run("weights") as original:
        original.artifact("model.pt").write_text("from laptop")
    (a / "train.py").write_text("""
import kx
from helper import suffix
with kx.run("predict") as r:
    r.artifact("answer").write_text(kx.output('r1', 'model.pt').read_text() + suffix)
    r.score(0.82, kx.Protocol('validation'))
""")
    (a / "helper.py").write_text("suffix = ' via probe'\n")
    from kx.cli.main import main
    assert main(["exec", "--probe", "--json", "--", "python", "train.py"]) == 0
    capsys.readouterr()
    assert run_kx("push", capsys=capsys)[0] == 0
    b = machines("b")
    with kx.run("different weights") as local:
        local.artifact("model.pt").write_text("from desktop")
    assert run_kx("pull", capsys=capsys)[0] == 0
    assert run_kx("history", "verify", capsys=capsys)[0] == 0
    code, c = run_kx("check", "laptop/r2", capsys=capsys)
    assert code == 1 and not c["ready"] and not c["shared"]
    assert {e["name"] for e in c["checks"] if e["state"] == "blocked"} >= {"commit"}
    assert not any(f["path"].startswith("code/") for f in run_kx("storage", "list", "laptop/r2", capsys=capsys)[1])
    machines("a")
    git(a, "push")
    code, first = run_kx("check", "r2", capsys=capsys)
    assert code == 0 and not first["shared"] and first["ready"]
    assert any("kx pin" in (e["fix"] or "") for e in first["checks"])
    assert run_kx("pin", "r2", "code", capsys=capsys)[0] == 0
    assert run_kx("pin", "r1", "model.pt", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    assert run_kx("check", "r2", "--shared", capsys=capsys)[0] == 0
    machines("b")
    git(b, "fetch")
    code, after = run_kx("check", "laptop/r2", "--shared", capsys=capsys)
    assert code == 0 and not after["ready"] and after["shared"] and after["fetchable"]
    assert {e["path"] for e in after["downloads"]} == {"code/uncommitted.patch", "code/untracked.tar.gz", "model.pt"}
    assert run_kx("rerun", "laptop/r2", "--dry-run", capsys=capsys)[0] == 0
    assert not kx.run_dir("laptop/r2").exists()
    code, result = run_kx("rerun", "laptop/r2", "--yes", capsys=capsys)
    assert code == 0, result
    assert kx.output(result["run"], "answer").read_text() == "from laptop via probe"
    assert kx.output("r1", "model.pt").read_text() == "from desktop"
    assert run_kx("check", "laptop/r2", capsys=capsys)[0] == 0
    assert run_kx("push", capsys=capsys)[0] == 0
    machines("a")
    assert run_kx("pull", capsys=capsys)[0] == 0
    code, child = run_kx("show", result["permanent"], capsys=capsys)
    assert code == 0 and child["parent"] == first["run"] and child["scores"][0]["value"] == 0.82
    assert run_kx("history", "verify", capsys=capsys)[0] == 0


def test_replay_can_use_a_frozen_submitted_input(machines, storage, capsys):
    from kx.cli.main import main
    submittable(machines("a"))
    assert run_kx("submit", "r1", "-m", "remember", "--yes", capsys=capsys)[0] == 0
    script = ("import kx; p = kx.output('r1', 'submission.csv'); "
              "kx.current_run().artifact('copy').write_bytes(p.read_bytes())")
    assert main(["exec", "--json", "--", "python", "-c", script]) == 0
    capsys.readouterr()
    assert run_kx("push", capsys=capsys)[0] == 0
    machines("b")
    assert run_kx("pull", capsys=capsys)[0] == 0
    code, check = run_kx("check", "laptop/r2", "--shared", capsys=capsys)
    assert code == 0 and check["downloads"][0]["path"].endswith("/submission.csv")
    # A new local version can coexist with the immutable submission used by the recorded run.
    newer = kx.run_dir("laptop/r1") / "submission.csv"
    newer.parent.mkdir(parents=True, exist_ok=True)
    newer.write_text("id,y\n1,0.9\n")
    assert run_kx("pin", "laptop/r1", "submission.csv", capsys=capsys)[0] == 0
    code, replay = run_kx("rerun", "laptop/r2", "--yes", capsys=capsys)
    assert code == 0 and kx.output(replay["run"], "copy").read_text() == "id,y\n1,0.5\n"
    assert newer.read_text() == "id,y\n1,0.9\n"
    assert any(f["pending"] for f in run_kx("storage", "list", "laptop/r1", capsys=capsys)[1])
