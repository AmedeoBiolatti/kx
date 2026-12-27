"""Independent clones can monitor and record one executor job without borrowing the launcher's connection."""
import json
import sys
import time

import pytest

import kx
from kx.cli.main import main
from kx.ledger import config, share
from kx.ledger.store import Store, parse_ts
from kx.remote import execute, hosts
from test_share import machines, laptop  # noqa: F401 - two real clones


def call(capsys, *args, status=0):
    capsys.readouterr()
    code = main(["--json", *args])
    data = json.loads(capsys.readouterr().out)
    assert code == status, data
    return data


@pytest.fixture
def executor(tmp_path, machines, monkeypatch):
    folder = tmp_path / "executor"
    monkeypatch.setattr(hosts.Transport, "POLL_S", (0.08,))
    hosts.HOSTS_FILE.parent.mkdir(exist_ok=True)
    spec = {"local": True, "dir": str(folder), "python": sys.executable, "usd_per_hour": 36,
            "ssh_opts": ["-o", "LocalOnly=secret-option"], "env": {"TOKEN": "secret-value"}}
    hosts.HOSTS_FILE.write_text(json.dumps({"gpu": spec, "other-name": {**spec, "usd_per_hour": 999},
                                           "wrong": {**spec, "dir": str(tmp_path / "wrong")}}))
    return folder


def launch(capsys, script, *args):
    return call(capsys, "exec", "--on", "gpu", "--detach", "--publish", *args, "--", "python", "-c", script)


def wait_path(path):
    until = time.monotonic() + 30
    while not path.exists() and time.monotonic() < until:
        time.sleep(0.05)
    assert path.exists()


def test_finish_from_second_clone_and_collect_twice(executor, machines, capsys):
    machines("b")
    with kx.run("a different r1") as local:
        local.artifact("answer").write_text("mine")
    machines("a")
    out = launch(capsys, """
import time, kx
with kx.run("portable", config={"seed": 12}) as r:
    print("first line", flush=True)
    r.progress(1, total=2)
    r.note("one")
    r.note("two")
    r.step(1, loss=0.1)
    r.log(count=2)
    time.sleep(1.1)
    r.artifact("answer").write_text("from gpu")
    print("final line")
    r.score(0.8, kx.Protocol("cv", folds="fixed"))
""")
    assert out["detached"] and out["published"]
    ref = out["permanent"]
    job = next((executor / "demo/runs").iterdir())
    receipt = json.loads((job / "job.json").read_text())
    assert receipt["uid"] == call(capsys, "show", "r1")["uid"]
    assert all(value not in str(receipt) for value in ("secret", str(executor), "ssh_opts", "TOKEN", "path"))
    machines("b")
    call(capsys, "pull")
    [job_info] = call(capsys, "jobs", "--active")
    rid = job_info["run"]
    assert rid.startswith("r0002") and job_info["state"] == "elsewhere" and job_info["can_attach"]
    assert call(capsys, "remote", "sync") == []
    assert "attach" in call(capsys, "remote", "sync", ref, status=1)["fix"]
    assert not kx.run_dir(ref).exists()
    assert "no matching" in call(capsys, "remote", "attach", ref, "--on", "wrong", status=1)["error"]
    assert not kx.run_dir(ref).exists()
    attached = call(capsys, "remote", "attach", ref, "--on", "other-name")
    assert attached["attached"] and attached["run"] == rid and attached["host"] == "other-name"
    wait_path(job / "out/.remote/exit")
    assert call(capsys, "remote", "follow", ref)["exit"] == 0
    assert call(capsys, "jobs", "--active") == []
    result = call(capsys, "show", ref)
    assert result["job"]["state"] == "done"
    assert parse_ts(result["finished"]) >= parse_ts(result["created"])
    assert result["job"]["cost_usd"] == round(36 * result["job"]["hours"], 4) > 0
    assert result["seed"] == 12 and result["metrics"]["count"] == 2 and result["scores"][0]["value"] == 0.8
    assert [n["text"] for n in result["notes"]] == ["one", "two"]
    assert kx.output("r1", "answer").read_text() == "mine" and kx.output(ref, "answer").read_text() == "from gpu"
    tail = call(capsys, "logs", ref, "--stream", "stdout", "-n", "1")
    assert tail["streams"]["stdout"] == {"lines": ["final line"], "truncated": True}
    assert "secret" not in str(result) and "secret" not in str(call(capsys, "jobs"))
    assert not call(capsys, "remote", "sync")
    # The laptop independently collected before learning the other clone did too.
    machines("a")
    [collected] = call(capsys, "remote", "sync")
    assert collected["state"] == "done"
    assert call(capsys, "show", "r1")["finished"] == result["finished"]
    machines("b")
    call(capsys, "push")
    machines("a")
    call(capsys, "push")
    for machine in ("a", "b"):
        machines(machine)
        call(capsys, "pull")
        call(capsys, "history", "verify")
        with Store(config.load()) as st:
            assert not st.all("SELECT * FROM kx_conflicts")
            row = st.get_run(st.resolve(ref))
            assert [n["text"] for n in st.notes(row["id"])] == ["one", "two"]
            [charge] = st.all("SELECT * FROM usage WHERE metric='cloud_usd'")
            assert charge["writer"] == row["writer"] and charge["amount"] == result["job"]["cost_usd"]
            assert charge["ref"] == row["id"]


def test_receipt_must_match_and_a_pull_never_connects(executor, machines, capsys, monkeypatch):
    out = launch(capsys, "print('done')")
    ref = out["permanent"]
    path = next((executor / "demo/runs").iterdir()) / "job.json"
    old = path.read_text()
    path.write_text(json.dumps({**json.loads(old), "uid": "a" * 32}))
    machines("b")
    with monkeypatch.context() as m:
        m.setattr(hosts.Transport, "run", lambda *a, **k: pytest.fail("passive command opened a connection"))
        call(capsys, "pull")
        assert call(capsys, "jobs")[0]["state"] == "elsewhere"
        assert call(capsys, "status")["running"]["runs"][0]["host"] == "gpu"
        assert call(capsys, "remote", "sync") == []
        assert call(capsys, "show", ref)["remote"] is None
        m.setenv("KX_AGENT", "w1")
        call(capsys, "remote", "attach", ref, "--on", "gpu", status=1)
    call(capsys, "remote", "attach", ref, "--on", "gpu", status=1)
    assert not kx.run_dir(ref).exists()
    path.write_text(old)
    # A connection file copied by an older folder share doesn't grant access.
    unsafe = kx.run_dir(ref) / execute.INFO
    unsafe.parent.mkdir(exist_ok=True, parents=True)
    unsafe.write_text(json.dumps({"host": "gpu", "path": str(path.parent), "dir": str(executor),
                                  "job_uid": json.loads(old)["uid"], "local": True}))
    assert call(capsys, "jobs")[0]["can_attach"]
    assert call(capsys, "remote", "sync") == []
    assert "no file" in call(capsys, "fetch", ref, "stdout.log", status=1)["error"]
    call(capsys, "remote", "attach", ref, "--on", "gpu")
    wait_path(path.parent / "out/.remote/exit")
    assert call(capsys, "remote", "sync", ref)[0]["state"] == "done"
    call(capsys, "push")
    machines("a")
    call(capsys, "pull")
    assert call(capsys, "jobs")[0]["state"] == "done"
    assert call(capsys, "remote", "sync") == []


def test_publish_failure_does_not_lose_launch(executor, machines, capsys, monkeypatch):
    def fail(*args, **kwargs):
        raise kx.KxError("network unavailable")
    with monkeypatch.context() as m:
        m.setattr(share, "push", fail)
        err = call(capsys, "exec", "--detach", "--publish", "--on", "gpu", "--", "true", status=1)
        assert err["launched"] and not err["published"] and "push --no-files" in err["fix"]
    call(capsys, "push", "--no-files")
    assert call(capsys, "remote", "follow", err["run"])["exit"] == 0
    assert len(call(capsys, "jobs")) == 1
    call(capsys, "exec", "--publish", "--", "true", status=2)
    call(capsys, "exec", "--on", "gpu", "--timeout", "nan", "--", "true", status=1)
    assert len(call(capsys, "runs")) == 1


def test_lost_launch_acknowledgement_and_disconnection(executor, machines, capsys, monkeypatch):
    start = hosts.Transport.start
    def disconnect(t, path):
        start(t, path)
        raise kx.KxError("connection dropped")
    with monkeypatch.context() as m:
        m.setattr(hosts.Transport, "start", disconnect)
        err = call(capsys, "exec", "--on", "gpu", "--detach", "--", "true", status=1)
        assert err["launch_uncertain"] and call(capsys, "show", err["run"])["status"] == "running"
        def unavailable(*a, **kw):
            raise kx.KxError("network is down")
        m.setattr(hosts.Transport, "pull", unavailable)
        assert call(capsys, "remote", "sync")[0]["state"] == "unreachable"
        assert call(capsys, "jobs")[0]["state"] == "unreachable"
    assert call(capsys, "remote", "follow", "r1")["exit"] == 0
    assert call(capsys, "jobs")[0]["state"] == "done"


def test_reused_process_is_never_signalled(executor, machines, capsys):
    out = launch(capsys, "import time; time.sleep(30)")
    path = next((executor / "demo/runs").iterdir()) / "out/.remote"
    wait_path(path / "pid")
    identity = path / "process"
    old = identity.read_bytes() if identity.exists() else None
    try:
        identity.write_text("different boot or start time")
        call(capsys, "remote", "kill", out["run"], status=1)
        assert not (path / "cancelled").exists()
        assert call(capsys, "jobs")[0]["state"] == "running"
    finally:
        if old is not None:
            identity.write_bytes(old)
        else:
            identity.unlink()
        call(capsys, "remote", "kill", out["run"])
    assert call(capsys, "jobs")[0]["state"] == "cancelled"


def test_cancel_after_handoff(executor, machines, capsys):
    out = launch(capsys, "import time; time.sleep(120)")
    ref = out["permanent"]
    path = next((executor / "demo/runs").iterdir()) / "out/.remote"
    wait_path(path / "pid")
    try:
        machines("b")
        call(capsys, "pull")
        assert "attach" in call(capsys, "remote", "follow", ref, status=1)["fix"]
        assert "attach" in call(capsys, "logs", ref, status=1)["fix"]
        call(capsys, "remote", "attach", ref, "--on", "other-name")
        assert call(capsys, "remote", "kill", ref)["killed"]
        assert call(capsys, "jobs", "--on", "other-name")[0]["state"] == "cancelled"
        assert path.exists()  # a peer cannot clean up the launcher's copy
        from kx.runs import gc
        with Store(config.load()) as st:
            rid = st.resolve(ref)
            info = execute.info(st, rid)
            info["on_host"] = [{"path": "large.pt", "bytes": 50_000_000}]
            execute._save(st.run_dir(rid), info)
            assert not any(i.get("on_host") for i in gc.plan(st, [rid])["runs"])
        call(capsys, "push")
        machines("a")
        call(capsys, "pull")
        assert call(capsys, "jobs")[0]["state"] == "cancelled"
        assert call(capsys, "remote", "sync") == []
        call(capsys, "history", "verify")
    finally:
        if not (path / "exit").exists():
            machines("a")
            execute.kill(ref)


def test_finished_follow_offline_and_bounded_logs(executor, machines, capsys, monkeypatch):
    out = launch(capsys, "import time; time.sleep(30)", "--timeout", "0.2")
    ref = out["permanent"]
    assert call(capsys, "remote", "follow", ref, status=124)["exit"] == 124
    monkeypatch.setattr(hosts.Transport, "pull", lambda *a, **k: pytest.fail("finished job should not reconnect"))
    assert call(capsys, "remote", "follow", ref, status=124)["exit"] == 124
    [job] = call(capsys, "jobs", "-n", "1")
    assert job["state"] == "timed_out"
    assert parse_ts(job["finished"]) >= parse_ts(job["launched"])
    call(capsys, "jobs", "-n", "0", status=2)
    call(capsys, "logs", ref, "-n", "10001", status=2)
    stdout = kx.run_dir(ref) / "stdout.log"
    stdout.write_bytes(b"X" * 2**20 + b"\nlast\xff\n")
    tail = call(capsys, "logs", ref, "-n", "1", "--stream", "stdout")
    assert tail["streams"]["stdout"] == {"lines": ["last�"], "truncated": True}
    stdout.unlink()
    stdout.symlink_to("remote.json")
    assert "symlink" in call(capsys, "logs", ref, status=1)["error"]


def test_publish_rerun_receipt(executor, machines, capsys):
    source = call(capsys, "exec", "--", "python", "-c", "print('replayed')")
    args = ("rerun", source["run"], "--on", "gpu", "--detach", "--publish")
    plan = call(capsys, *args, "--dry-run")
    assert "--publish" in plan["command"] and not executor.exists()
    rerun = call(capsys, *args, "--yes")
    assert rerun["published"] and rerun["detached"]
    machines("b")
    call(capsys, "pull")
    job = call(capsys, "show", rerun["permanent"])
    assert job["job"]["state"] == "elsewhere" and job["parent"] == source["run"]
    call(capsys, "remote", "attach", rerun["permanent"], "--on", "gpu")
    assert call(capsys, "remote", "follow", rerun["permanent"])["exit"] == 0
    assert call(capsys, "logs", rerun["permanent"])["streams"]["stdout"]["lines"] == ["replayed"]
