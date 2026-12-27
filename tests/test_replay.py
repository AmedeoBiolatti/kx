"""Replay in real Git worktrees. Never touch the driver's branch, index or uncommitted changes."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import kx
from conftest import commit, git, run_kx
from kx.cli.main import main
from kx.ledger import config
from kx.ledger.store import Store, dumps, loads
from kx.remote import hosts


TRAIN = """
from pathlib import Path
import kx
with kx.run('train script', config={'seed': 7, 'lr': 0.1}) as r:
    r.step(1, loss=0.25)
    r.score(0.73, kx.Protocol('cv', folds='fixed'))
    r.artifact('result').write_text(Path('input.txt').read_text())
"""


def run(capsys, *args, expected=0):
    code, out = run_kx(*args, capsys=capsys)
    assert code == expected, out
    return out


def launch(capsys, *args):
    code = main(["exec", "--json", *args])
    result = json.loads(capsys.readouterr().out)
    assert code == 0, result
    return result["run"]


def read_git(*args):
    return subprocess.check_output(["git", *args], text=True)


def test_json_can_come_before_or_after_replay_and_nested_commands():
    from kx.cli.main import build_parser
    parser = build_parser()
    for args in ("--json check r42", "check r42 --json", "--json rerun r42 --dry-run",
                 "promote --json r42", "--json history verify", "history --json verify", "history verify --json"):
        assert parser.parse_args(args.split()).json
    child = parser.parse_args("exec -- python train.py --json".split())
    assert not child.json and child.cmd[-1] == "--json"


@pytest.fixture
def model(comp, monkeypatch):
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{name}_NAME", "Replay tests")
        monkeypatch.setenv(f"GIT_{name}_EMAIL", "test@example.invalid")
    d = comp / "scripts"
    d.mkdir()
    (d / "train.py").write_text(TRAIN)
    (d / "input.txt").write_text("base")
    (comp / ".gitignore").write_text("/data\n.kx/\n.venv/\n__pycache__/\n")
    commit(comp)
    return d


def probe(model, capsys, monkeypatch):
    (model / "train.py").write_text(TRAIN.replace("input.txt", "new file.txt"))
    (model / "input.txt").unlink()
    (model / "new file.txt").write_text("probe")
    monkeypatch.chdir(model)
    r = launch(capsys, "--probe", "--", "python", "train.py")
    monkeypatch.chdir(model.parent)
    (model / "train.py").write_text("raise Exception('later changes')\n")
    git(model, "add", "train.py")
    (model / "new file.txt").write_text("do not touch")
    return r


def test_restore_probe_then_promote_without_touching_checkout(model, capsys, monkeypatch):
    original = probe(model, capsys, monkeypatch)
    original_state = [read_git(*args) for args in (["status", "--porcelain"], ["diff", "--cached"],
                                                   ["worktree", "list"], ["rev-parse", "HEAD"])]
    info = run(capsys, "check", original)
    assert info["ready"] and not info["shared"] and info["untracked"] == ["scripts/new file.txt"]
    assert info["cwd"] == "scripts" and info["command"] == ["python", "train.py"]
    assert info["seed"] == 7 and info["config"]["lr"] == 0.1
    run(capsys, "check", original, "--shared", expected=1)
    preview = run(capsys, "rerun", "latest", expected=3)
    assert preview["preview"]["ready"] and info["permanent"] in preview["command"]
    assert "latest" not in preview["command"]
    assert run(capsys, "promote", original, "--dry-run")["branch"] == f"kx/promote/{original}"
    assert len(run(capsys, "runs")) == 1
    assert not read_git("branch", "--list", "kx/*")
    for action in ("rerun", "promote"):
        d = run(capsys, action, original, "--yes")
        child = run(capsys, "show", d["run"])
        assert child["parent"] == original and child["seed"] == 7 and child["config"] == info["config"]
        assert child["scores"][0]["value"] == 0.73 and child["env"]["replay"]["action"] == action
        assert Path(child["dir"], "result").read_text() == "probe"
        if action == "rerun":
            assert child["kind"] == "probe" and child["git_dirty"] and child["patch"] == info["patch"]
            assert run(capsys, "check", d["run"])["ready"]
        else:
            assert child["kind"] == "experiment" and not child["git_dirty"] and not child["patch"]
            assert read_git("rev-parse", d["branch"]).strip() == child["git_sha"] != info["git_sha"]
            assert read_git("show", d["branch"] + ":scripts/new file.txt") == "probe"
            assert "scripts/input.txt" not in read_git("ls-tree", "-r", "--name-only", d["branch"])
            assert child["git_branch"] == d["branch"]
    assert "already exists" in run(capsys, "promote", original, "--yes", expected=1)["error"]
    assert (model / "new file.txt").read_text() == "do not touch"
    assert original_state == [read_git(*args) for args in (["status", "--porcelain"], ["diff", "--cached"],
                                                          ["worktree", "list"], ["rev-parse", "HEAD"])]
    assert run(capsys, "show", original)["kind"] == "probe"


def test_replay_committed_code_and_inputs(model, capsys):
    with kx.run("weights") as r:
        weights = r.artifact("model.pt")
        weights.write_text("first")
    feature = kx.data_dir() / "features.bin"
    feature.write_text("second")
    (model / "uses.py").write_text("""
import kx
a = kx.output('r1', 'model.pt')
with kx.run('load') as run:
    b = kx.output('data', 'features.bin')
    run.artifact('copy').write_text(a.read_text() + b.read_text())
""")
    commit(model)
    rid = launch(capsys, "--seed", "42", "--config", '{"version": 1}', "--", "python", "scripts/uses.py")
    plan = run(capsys, "check", rid)
    assert [i["path"] for i in plan["inputs"]] == ["model.pt", "features.bin"]
    assert plan["inputs"][0]["uid"] == r.uid
    (model / "uses.py").write_text("raise Exception('changed')")
    commit(model)
    child = run(capsys, "rerun", rid, "--yes")
    assert kx.output(child["run"], "copy").read_text() == "firstsecond"
    assert run(capsys, "show", child["run"])["git_sha"] == plan["git_sha"]
    assert "only a probe" in run(capsys, "promote", rid, "--yes", expected=1)["error"]
    for path in (weights, feature):
        saved = path.read_bytes()
        path.write_bytes(b"x" * len(saved))
        issue = run(capsys, "check", rid, expected=1)
        assert not issue["fetchable"] and "SHA-256" in str(issue["checks"])
        run(capsys, "rerun", rid, "--yes", expected=1)
        path.write_bytes(saved)
    manifest = kx.data_dir() / ".kx-manifest.json"
    manifest.write_text(manifest.read_text().replace("2026", "2024"))
    assert not run(capsys, "check", rid, expected=1)["ready"]
    assert len(run(capsys, "runs")) == 3


def test_local_and_remote_needs(model, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hosts.Transport, "POLL_S", (0.1,))
    with open(model.parent / "comp.yaml", "a") as f:
        f.write(f"hosts:\n  box: {{local: true, dir: {tmp_path / 'box'}, python: {sys.executable}}}\n")
    commit(model, "set up box")
    with kx.run("weights") as r:
        r.artifact("model.pt").write_text("first")
    feature = kx.data_dir() / "features"
    feature.mkdir()
    (feature / "a.txt").write_text("second")
    (model / "uses.py").write_text("""
import kx
a = kx.output('r1', 'model.pt')
b = (kx.data_dir() / 'features/a.txt')
with kx.run('load') as run:
    run.artifact('copy').write_text(a.read_text() + b.read_text())
""")
    commit(model)
    original = launch(capsys, "--needs", "r1:model.pt", "--needs", "features", "--", "python", "scripts/uses.py")
    assert len(run(capsys, "check", original)["inputs"]) == 2
    remote = run(capsys, "rerun", original, "--on", "box", "--yes")
    assert remote["host"] == "box"
    assert kx.output(remote["run"], "copy").read_text() == "firstsecond"
    replay = run(capsys, "rerun", remote["run"], "--yes")
    assert kx.output(replay["run"], "copy").read_text() == "firstsecond"


def test_patch_damage_and_legacy_recovery(model, capsys, monkeypatch):
    rid = probe(model, capsys, monkeypatch)
    d = kx.run_dir(rid)
    archive = d / "code/untracked.tar.gz"
    original = archive.read_bytes()
    archive.write_bytes(b"x" * len(original))
    assert "SHA-256" in str(run(capsys, "check", rid, expected=1))
    run(capsys, "promote", rid, "--yes", expected=1)
    archive.write_bytes(original)
    with Store(config.load()) as st:
        env = loads(st.get_run(rid)["env"])
        del env["replay"]
        st.update("runs", {"env": dumps(env), "command": dumps(["python", "-c", "print(1)"])}, id=rid)
    assert run(capsys, "check", rid)["legacy"]
    archive.unlink()
    assert "ID mismatch" in str(run(capsys, "check", rid, expected=1))
    archive.write_bytes(original)
    assert run(capsys, "rerun", rid, "--yes")["exit"] == 0


def test_detached_replays_and_failed_child(model, capsys):
    rid = launch(capsys, "--", "python", "-c", "import time; time.sleep(0.1)")
    result = run(capsys, "rerun", rid, "--detach", "--yes")
    assert result["detached"] and result["source"].endswith("/r1")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        d = run(capsys, "show", result["run"])
        if d["status"] != "running" and not Path(d["worktree"]).exists():
            break
        time.sleep(0.1)
    assert d["status"] == "done" and not Path(d["worktree"]).exists()
    assert d["parent"] == rid
    code = main(["exec", "--json", "--", "python", "-c", "raise SystemExit(7)"])
    failed = json.loads(capsys.readouterr().out)
    assert code == 7
    again = run(capsys, "rerun", failed["run"], "--yes", expected=7)
    assert again["exit"] == 7 and run(capsys, "show", again["run"])["status"] == "failed"
    assert read_git("worktree", "list").count("\n") == 1


def test_new_rules_and_budget_apply_before_promoting(model, capsys, monkeypatch, tmp_path):
    rid = probe(model, capsys, monkeypatch)
    comp = model.parent / "comp.yaml"
    comp.write_text(comp.read_text() + f"""
runs: {{on: [box]}}
hosts:
  box: {{local: true, dir: {tmp_path / 'gpu'}, python: {sys.executable}, usd_per_hour: 36}}
budgets: {{cloud_usd_per_day: 0.1}}
""")
    err = run(capsys, "rerun", rid, "--on", "other", "--yes", expected=4)
    assert "runs.on" in err["error"]
    err = run(capsys, "promote", rid, "--yes", expected=4)
    assert "over budget" in err["error"]
    assert not read_git("branch", "--list", "kx/*")
    assert len(run(capsys, "runs")) == 1
    assert not (tmp_path / "gpu").exists()
    monkeypatch.setenv("KX_ROLE", "workspace")
    assert "executor" in run(capsys, "rerun", rid, "--yes", expected=1)["error"]


def test_rerun_rejects_bad_metadata_and_unsafe_archive(model, capsys, monkeypatch, tmp_path):
    import io
    import tarfile
    import hashlib
    rid = probe(model, capsys, monkeypatch)
    with Store(config.load()) as st:
        row = st.get_run(rid)
        env = loads(row["env"])
        plan = env["replay"]
        plan["cwd"] = "../elsewhere"
        st.update("runs", {"env": dumps(env)}, id=rid)
        assert "unsafe" in run(capsys, "rerun", rid, "--yes", expected=2)["error"]
        plan["cwd"] = "scripts"
        d = st.run_dir(rid)
        archive = d / "code/untracked.tar.gz"
        for name, symlink in [("../escape", False), (".git/config", False), ("scripts/link", True)]:
            with tarfile.open(archive, "w:gz") as tf:
                info = tarfile.TarInfo(name)
                if symlink:
                    info.type = tarfile.SYMTYPE
                    info.linkname = str(tmp_path / "escape")
                tf.addfile(info, io.BytesIO())
            plan["code"][1].update(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), size=archive.stat().st_size)
            st.update("runs", {"env": dumps(env)}, id=rid)
            assert "unsafe" in str(run(capsys, "promote", rid, "--yes", expected=1))
        assert not (tmp_path / "escape").exists()
        assert not read_git("branch", "--list", "kx/*")
        assert len(run(capsys, "runs")) == 1


def test_deterministic_probe_and_failed_capture(model, capsys):
    import kx
    (model / "untracked.txt").write_text("data")
    a = launch(capsys, "--probe", "--", "true")
    os.utime(model / "untracked.txt", (1000, 1000))
    b = launch(capsys, "--probe", "--", "true")
    left, right = [run(capsys, "show", rid) for rid in (a, b)]
    assert left["env"]["replay"]["code"] == right["env"]["replay"]["code"]
    assert left["patch"] == right["patch"]
    assert Path(left["dir"], "env/packages.txt").is_file()
    (model / "badlink").symlink_to(model / "input.txt")
    with pytest.raises(kx.KxError, match="symlink"):
        with kx.run("unsafe", kind="probe"):
            pytest.fail("the probe must not run")
    assert run(capsys, "show", "latest")["status"] == "failed"
    assert run(capsys, "runs", "--status", "running") == []


def test_remote_environment_uses_the_probe_lock(model, capsys):
    import hashlib
    from kx.remote.script import env_spec
    root = model.parent
    lock = root / "uv.lock"
    lock.write_text('[[package]]\nname = "torch"\nversion = "1.0"\n')
    commit(root)
    sha = read_git("rev-parse", "HEAD").strip()
    lock.write_text('[[package]]\nname = "torch"\nversion = "2.0"\n')
    want = hashlib.sha256(lock.read_bytes()).hexdigest()[:12]
    assert env_spec(root, sha, "cu128", probe=True) == (f"{want}-cu128", True, "2.0")
    assert env_spec(root, sha, "cu128")[2] == "1.0"
    rid = launch(capsys, "--probe", "--", "true")
    assert run(capsys, "show", rid)["env"]["uv_lock"] == want
    lock.unlink()
    assert env_spec(root, sha, probe=True)[1] is False


def test_script_and_module_record_portable_argv_and_runtime(model, capsys, monkeypatch):
    (model / "train.py").write_text(TRAIN.replace("input.txt", "scripts/input.txt"))
    (model / "__init__.py").write_text("")
    commit(model)
    for args, invocation in [([str(model / "train.py")], ["python", "scripts/train.py"]),
                             (["-m", "scripts.train"], ["python", "-m", "scripts.train"])]:
        subprocess.run([sys.executable, *args], check=True, capture_output=True)
        plan = run(capsys, "check", "latest")
        assert plan["command"] == invocation
        child = run(capsys, "rerun", plan["run"], "--yes")
        info = run(capsys, "show", child["run"])
        assert info["env"]["runtime"]["python"] == sys.version.split()[0]
        assert info["scores"][0]["value"] == 0.73


def test_frozen_local_replay_in_new_environment(model, capsys, monkeypatch):
    """Build a real uv.lock without contacting a package registry or installing into the driver's environment."""
    import shutil
    if not shutil.which("uv"):
        pytest.skip("needs uv")
    root = model.parent
    (root / "pyproject.toml").write_text("""
[project]
name = "replay-test"
version = "1.0"
requires-python = ">=3.11"
dependencies = []
""")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    subprocess.run(["uv", "lock"], capture_output=True, check=True)
    (root / "where.py").write_text("""
from pathlib import Path
import os, sys
(Path(os.environ["KX_RUN_DIR"]) / "where").write_text(sys.prefix)
""")
    commit(root)
    original = launch(capsys, "--", "python", "where.py")
    lock = (root / "uv.lock").read_bytes()
    (root / "uv.lock").write_text("new local changes")
    result = run(capsys, "rerun", original, "--yes")
    show = run(capsys, "show", result["run"])
    assert Path(kx.output(result["run"], "where").read_text()) == Path(show["worktree"]) / ".venv"
    assert (root / "uv.lock").read_bytes() != lock and not (root / ".venv").exists()
    assert not Path(show["worktree"]).exists()


def test_dashboard_check_uses_cli_results_without_executing(model, capsys):
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    from kx.views.dashboard import Handler
    original = launch(capsys, "--", "true")
    plan = run(capsys, "check", original)
    Handler.comps, Handler.default = {"demo": model.parent}, "demo"
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/check?run={plan['permanent']}"
        with urllib.request.urlopen(url, timeout=10) as r:
            assert json.load(r)["checks"] == plan["checks"]
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(url.replace("/check?", "/rerun?"), timeout=10)
        assert err.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
    assert len(run(capsys, "runs")) == 1


def test_absolute_script_runs_in_saved_tree(model, capsys):
    program = model / "absolute.py"
    program.write_text("""
import sys, kx
from pathlib import Path
assert Path(sys.argv[1]).resolve() == Path.cwd()
arg = Path(sys.argv[2].split("=", 1)[1])
kx.current_run().artifact("output").write_text(arg.read_text())
""")
    commit(model)
    r = launch(capsys, "--", "python", str(program), str(model.parent) + "/", f"--in={model / 'input.txt'}")
    program.write_text("raise SystemExit(99)")
    (model / "input.txt").write_text("different")
    result = run(capsys, "rerun", r, "--yes")
    assert kx.output(result["run"], "output").read_text() == "base"


def test_check_verifies_original_tree_and_preserves_index(model, capsys, monkeypatch):
    rid = probe(model, capsys, monkeypatch)
    current = read_git("diff", "--cached")
    with Store(config.load()) as st:
        st.update("runs", {"git_sha": read_git("rev-parse", "HEAD~1").strip()}, id=rid)
    result = run(capsys, "check", rid, expected=1)
    assert any(e["name"] == "patch" and e["state"] == "blocked" for e in result["checks"])
    assert read_git("diff", "--cached") == current
    assert (model / "new file.txt").read_text() == "do not touch"


def test_another_pin_cannot_silently_change_a_captured_input(model, capsys):
    with kx.run("weights") as original:
        weights = original.artifact("model.pt")
        weights.write_text("version 1")
    script = ("import kx; p = kx.output('r1', 'model.pt'); "
              "kx.current_run().artifact('copy').write_bytes(p.read_bytes())")
    rid = launch(capsys, "--", "python", "-c", script)
    weights.write_text("version 2")
    run(capsys, "pin", "r1", "model.pt")
    run(capsys, "rerun", rid, "--yes", expected=1)
    weights.write_text("version 1")
    check = run(capsys, "check", rid)
    assert not check["shared"] and "different version pinned" in str(check["checks"])
    child = run(capsys, "rerun", rid, "--yes")
    assert kx.output(child["run"], "copy").read_text() == "version 1"
    assert run(capsys, "storage", "list", "r1")[0]["pending"]
