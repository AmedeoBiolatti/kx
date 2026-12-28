"""Prediction integrity, comparison and replay on independent stores."""
from __future__ import annotations

import csv
import json
import math
import os
import statistics
import sys
from pathlib import Path

import pytest
import test_share

import kx
from kx.cli.main import main
from kx.ledger import config
from kx.ledger.store import Store
from kx.remote import hosts

laptop, machines = test_share.laptop, test_share.machines


def call(capsys, *args, status=0):
    capsys.readouterr()
    code = main(["--json", *args])
    data = json.loads(capsys.readouterr().out)
    assert code == status, data
    return data


def training(values=(0.1, 0.6, 0.8, 0.7)):
    return [{"id": f"00{i}", "fold": str(i // 2), "target": i % 2, "prediction": p}
            for i, p in enumerate(values)]


def inference_rows():
    return [{"id": "09", "prediction": 0.2}, {"id": "01", "prediction": 0.6}]


def pair():
    with kx.run("trees") as a:
        a.score(0.82, kx.Protocol("custom"))
        a.predictions(training(), test=inference_rows())
    with kx.run("linear") as b:
        b.predictions(reversed(training([0.6, 0.5, 0.1, 0.9])),
                      test=[{"id": "01", "prediction": 0.4}, {"id": "09", "prediction": 0.8}])
    return a, b


def test_preview_save_and_rerun(comp, capsys):
    a, b = pair()
    assert len(call(capsys, "show", "r1")["scores"]) == 2
    info = call(capsys, "predictions", a.id, "--verify")
    assert info["rows"] == 4 and info["score"] == 0.5 and info["verified"]
    assert info["breakdown"] == {"0": 1.0, "1": 0.0}
    assert info["protocol"].startswith("oof-auc@")
    assert all(f["local"] and not f["published"] for f in info["availability"])
    listed = call(capsys, "predictions")
    assert [r["permanent"] for r in listed] == [b.permanent, a.permanent]
    assert all(r["protocol"] == info["protocol"] and r["local"] and not r["published"] for r in listed)
    assert call(capsys, "predictions", "-n", "1") == listed[:1]
    call(capsys, "predictions", "--verify", status=2)
    preview = call(capsys, "ensemble", "r1", "r2", status=3)
    assert len(call(capsys, "runs")) == 2
    assert a.permanent in preview["command"] and b.permanent in preview["command"]
    assert preview["score"] == 1 and preview["gain"] == 0.25
    assert preview["breakdown"] == {"0": 1.0, "1": 1.0}
    assert preview["fold_gains"] == {"0": 1.0, "1": 0.0}
    [pairwise] = preview["pairs"]
    expected = statistics.correlation([0.1, 0.6, 0.8, 0.7], [0.6, 0.5, 0.1, 0.9])
    assert pairwise["prediction"] == pytest.approx(expected)
    expected = statistics.correlation([-0.1, 0.4, -0.8, 0.3], [-0.6, 0.5, -0.1, 0.1])
    assert pairwise["residual"] == pytest.approx(expected)
    saved = call(capsys, "ensemble", a.permanent, "r2", "--yes")
    assert saved["score"] == preview["score"] and saved["pairs"] == preview["pairs"]
    rid = saved["run"]
    assert saved["submission"] == "submission.csv"
    new = call(capsys, "show", rid)
    assert new["status"] == "done" and new["scores"][0]["protocol"] == info["protocol"]
    assert new["scores"][0]["value"] == 1.0
    assert [m["uid"] for m in new["config"]["ensemble"]["members"]] == [a.uid, b.uid]
    inputs = new["env"]["replay"]["inputs"]
    assert len(inputs) == 6 and {x["uid"] for x in inputs} == {a.uid, b.uid}
    submission = kx.output(rid, "submission.csv")
    assert list(csv.reader(submission.open())) == [["id", "target"], ["09", "0.5"], ["01", "0.5"]]
    with Store(config.load()) as st:
        assert not st.one("SELECT 1 FROM submissions")
    assert call(capsys, "check", rid)["ready"]
    replay = call(capsys, "rerun", rid, "--yes")
    assert kx.output(replay["run"], "submission.csv").read_bytes() == submission.read_bytes()
    assert call(capsys, "predictions", replay["run"], "--verify")["files"] == new["env"]["predictions"]["files"]


def test_standalone_kx_can_replay_a_blend_without_project_python(comp, capsys, tmp_path, monkeypatch):
    pair()
    # A standalone kx installation can be the only interpreter with its dependencies.
    other = tmp_path / "python"
    other.write_text("#!/bin/sh\nexit 91\n")
    other.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    saved = call(capsys, "ensemble", "r1", "r2", "--yes")
    repeated = call(capsys, "rerun", saved["run"], "--yes")
    for r in (saved, repeated):
        assert call(capsys, "show", r["run"])["command"][:3] == ["python", "-m", "kx.runs.ensemble"]
        assert call(capsys, "predictions", r["run"], "--verify")["score"] == 1


def test_csv_cli_weights_and_validation_only(comp, tmp_path, capsys):
    oof = tmp_path / "model.csv"
    test = tmp_path / "submission.csv"
    oof.write_text("row,split,truth,x,unused\n01,0,1,1,dropped\n1,1,0,0,dropped\n", encoding="utf-8-sig")
    test.write_text("row,truth\n0001,0.2\n")
    with kx.run("a") as a:
        pass
    args = ("predictions", a.id, "--oof", str(oof), "--test", str(test), "--metric", "rmse",
            "--id-col", "row", "--target-col", "truth", "--prediction-col", "x", "--fold-col", "split",
            "--test-prediction-col", "truth", "--protocol", "subject-cv")
    d = call(capsys, *args, "--verify")
    assert d["score"] == 0 and d["test_rows"] == 1 and d["columns"] == ["row", "truth"]
    assert "dropped" not in kx.output(a.id, "predictions/oof.csv").read_text()
    assert "already" in call(capsys, *args, status=1)["error"]
    with kx.run("b") as b:
        b.predictions([{"row": "1", "fold": 1, "truth": 0, "prediction": 1},
                       {"row": "01", "fold": 0, "truth": 1, "prediction": 0}],
                      id_col="row", target_col="truth", metric="rmse", protocol="subject-cv")
    args = ("ensemble", "r1", "r2", "--weights", "3,1")
    assert "--oof-only" in call(capsys, *args, status=5)["fix"]
    preview = call(capsys, *args, "--oof-only", "--dry-run")
    assert preview["score"] == 0.25 and preview["gain"] == -0.25
    assert preview["direction"] == "min" and "submission" not in preview
    assert preview["members"][0]["weight"] == 0.75
    assert preview["pairs"][0]["residual"] is None
    d = call(capsys, *args, "--oof-only", "--yes")
    assert d["score"] == 0.25 and not (kx.run_dir(d["run"]) / "submission.csv").exists()


def test_evidence_and_predictions_survive_real_handoff(machines, capsys, tmp_path, monkeypatch):
    import shutil
    if shutil.which("rclone"):
        conf = tmp_path / "rclone.conf"
        conf.write_text(f"[localtest]\ntype = alias\nremote = {tmp_path}/files\n")
        monkeypatch.setenv("RCLONE_CONFIG", str(conf))
        monkeypatch.setenv("KX_STORAGE", "localtest:kx")
    else:
        monkeypatch.setenv("KX_STORAGE", str(tmp_path / "files"))
    machines("b")
    with kx.run("unrelated") as local:
        local.artifact("original.txt").write_text("private")
    call(capsys, "finding", "add", "different F1", "--evidence", "r1")
    machines("a")
    a, b = pair()
    saved = call(capsys, "ensemble", "r1", "r2", "--yes")
    expected_submission = kx.output(saved["run"], "submission.csv").read_bytes()
    call(capsys, "finding", "add", "complementary errors", "--evidence", saved["run"])
    f = call(capsys, "finding", "show", "F1")
    call(capsys, "push")
    with Store(config.load()) as st:
        assert not st.one("SELECT 1 FROM kx_files WHERE path LIKE 'predictions/%'")
        assert not st.one("SELECT 1 FROM kx_files WHERE path='submission.csv'")
    for run in (a, b):
        call(capsys, "pin", run.id, "predictions")
    call(capsys, "push")
    machines("b")
    call(capsys, "pull")
    trace = call(capsys, "evidence", f["permanent"])
    assert trace["subject"]["local"] != f["id"]
    root, *sources = trace["runs"]
    assert trace["roots"] == [root["id"]] and root["permanent"] == saved["permanent"]
    assert {s["uid"] for s in sources} == {a.uid, b.uid}
    assert [s["weight"] for s in root["sources"]] == [0.5, 0.5]
    assert all(s["relation"] == "member" for s in root["sources"])
    assert all(s["predictions"]["published"] and not s["predictions"]["local"] for s in sources)
    assert all(i["published"] and not i["local"] for i in root["inputs"])
    assert not trace["warnings"]
    short = call(capsys, "evidence", saved["permanent"], "--depth", "0")
    assert short["truncated"] and len(short["runs"]) == 1
    assert call(capsys, "evidence", "F1")["roots"] == [local.id]
    assert call(capsys, "evidence", a.permanent)["children"][0]["id"] == root["id"]
    err = call(capsys, "ensemble", a.permanent, b.permanent, "--dry-run", status=1)
    assert "kx fetch" in err["fix"] and not (kx.run_dir(a.permanent) / "predictions").exists()
    replay = call(capsys, "rerun", saved["permanent"], "--yes")
    assert kx.output(replay["run"], "submission.csv").read_bytes() == expected_submission
    assert call(capsys, "predictions", replay["run"], "--verify")["score"] == saved["score"]
    assert call(capsys, "evidence", replay["run"])["runs"][0]["sources"][0]["relation"] == "rerun"
    new = call(capsys, "ensemble", a.permanent, b.permanent, "--weights", "3", "1", "--yes")
    assert new["members"][0]["weight"] == 0.75
    assert kx.output("r1", "original.txt").read_text() == "private"
    call(capsys, "push")
    machines("a")
    call(capsys, "pull")
    assert call(capsys, "evidence", new["permanent"])["runs"][0]["sources"][0]["id"] == a.id
    call(capsys, "history", "verify")


def test_remote_predictions_and_blend_replay(comp, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hosts.Transport, "POLL_S", (0.05,))
    hosts.HOSTS_FILE.parent.mkdir(exist_ok=True, parents=True)
    spec = {"local": True, "python": sys.executable, "dir": str(tmp_path / "executor")}
    hosts.HOSTS_FILE.write_text(json.dumps({"gpu": spec}))
    a, b = pair()
    script = f"import kx\nwith kx.run('remote') as r:\n r.predictions({training()!r}, test={inference_rows()!r})"
    source = call(capsys, "exec", "--on", "gpu", "--", "python", "-c", script)
    info = call(capsys, "predictions", source["run"], "--verify")
    assert info["files"] == call(capsys, "predictions", a.id)["files"]
    blend = call(capsys, "ensemble", b.id, source["run"], "--yes")
    other = call(capsys, "rerun", blend["run"], "--on", "gpu", "--yes")
    for path in ("submission.csv", "predictions/oof.csv", "predictions/test.csv", "ensemble.json"):
        assert kx.output(other["run"], path).read_bytes() == kx.output(blend["run"], path).read_bytes()
    assert call(capsys, "predictions", other["run"], "--verify")["score"] == 1.0


@pytest.mark.parametrize("effect,description", [
    ("duplicate", "duplicate"), ("blank", "ID"), ("nan", "finite"), ("infinite", "finite"), ("missing", "mapping"),
    ("binary", "binary"), ("probability", "probabilities"), ("auc", "undefined"), ("empty", "empty"),
    ("test", "duplicate test"), ("test_nan", "finite"), ("fold", "fold"), ("unsupported", "unsupported")
])
def test_bad_rows_are_not_recorded(comp, effect, description):
    rows, test = training(), inference_rows()
    if effect == "duplicate":
        rows[1]["id"] = rows[0]["id"]
    if effect == "blank":
        rows[1]["id"] = " "
    if effect == "nan":
        rows[1]["prediction"] = float("nan")
    if effect == "infinite":
        rows[1]["target"] = float("inf")
    if effect == "missing":
        rows[0].pop("prediction")
    if effect == "binary":
        rows[1]["target"] = 2
    if effect == "probability":
        rows[2]["prediction"] = 1.1
    if effect == "auc":
        for row in rows:
            row["target"] = 1
    if effect == "empty":
        rows.clear()
    if effect == "test":
        test.append(test[0])
    if effect == "test_nan":
        test[0]["prediction"] = "nan"
    if effect == "fold":
        rows[2]["fold"] = None
    with kx.run("invalid predictions") as run:
        with pytest.raises(kx.KxError, match=description):
            run.predictions(rows, test=test, metric={"probability": "logloss", "unsupported": "unknown"}.get(effect))
        assert not (run.dir / "predictions").exists()
        assert not run.store.scores_for(run.id)


@pytest.mark.parametrize("change,expected", [("id", "OOF IDs"), ("fold", "fold assignments"), ("target", "targets"),
                                             ("metric", "metrics"), ("scheme", "protocols"), ("test", "test IDs"),
                                             ("header", "column names")])
def test_reject_incomparable_models_before_creating_a_run(comp, capsys, change, expected):
    with kx.run("a") as a:
        a.predictions(training(), test=inference_rows())
    rows, test = training(), inference_rows()
    if change in rows[0]:
        rows[0][change] = {"id": "9007", "fold": "3", "target": 1}[change]
    if change == "test":
        test[0]["id"] = "22"
    settings = {"scheme": {"protocol": "grouped"}, "metric": {"metric": "rmse"}, "header": {"submission_col": "answer"}}
    with kx.run("b") as b:
        b.predictions(rows, test=test, **settings.get(change, {}))
    err = call(capsys, "ensemble", "r1", "r2", "--yes", status=5)
    assert expected in err["error"] and len(call(capsys, "runs")) == 2


def test_reject_corruption_duplicates_and_invalid_weights(comp, capsys):
    a, b = pair()
    assert "aliases" in call(capsys, "ensemble", a.id, a.permanent, status=2)["error"]
    for raw in (["1"], ["1", "0"], ["1", "-0.2"], ["1", "nan"], ["inf", "1"], ["1e309", "1"], ["x", "y"]):
        call(capsys, "ensemble", a.id, b.id, "--weights", *raw, "--yes", status=2)
    f = a.dir / "predictions/oof.csv"
    original = f.read_bytes()
    f.write_bytes(original.replace(b"0.1", b"0.9"))
    assert f.stat().st_size == len(original)
    assert "SHA-256" in call(capsys, "predictions", a.id, "--verify", status=1)["error"]
    assert "SHA-256" in call(capsys, "ensemble", a.id, b.id, "--yes", status=1)["error"]
    f.unlink()
    f.symlink_to(b.dir / "predictions/oof.csv")
    assert "symlink" in call(capsys, "ensemble", a.id, b.id, "--dry-run", status=1)["error"]
    f.unlink()
    f.write_bytes(original)
    manifest = b.dir / "predictions/kx-v1.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "score": 0.1}))
    assert "ledger" in call(capsys, "ensemble", a.id, b.id, "--yes", status=1)["error"]
    assert len(call(capsys, "runs")) == 2


def test_auc_ties_and_single_class_folds(comp):
    rows = training([0.6, 0.6, 0.2, 0.7])
    for row in rows:
        row["fold"] = row["target"]
    with kx.run("test ties") as r:
        info = r.predictions(rows, metric="ROC_AUC")
    assert info["score"] == 0.875
    assert info["breakdown"] == {"0": None, "1": None}


def test_pooled_auc_does_not_inherit_fold_uncertainty(comp, capsys):
    with kx.run("disjoint scales") as a:
        info = a.predictions(training([0.6, 0.9, 0.1, 0.4]))
    with kx.run("shared scale") as b:
        b.predictions(training([0.1, 0.9, 0.1, 0.9]))
    assert info["score"] == 0.75 and list(info["breakdown"].values()) == [1, 1]
    [score] = call(capsys, "show", a.id)["scores"]
    assert score["se"] is None and score["n"] == 4 and score["breakdown"] is None
    with Store(config.load()) as st:
        from kx.runs.compare import compare
        [comparison] = compare(st, a.id, b.id).comparisons
        assert comparison.delta == 0.25 and comparison.z is None and comparison.verdict == "unknown noise"


@pytest.mark.parametrize("metric,expected", [
    ("mse", 1.5 / 4), ("rmse", math.sqrt(1.5 / 4)), ("brier", 1.5 / 4), ("mae", 0.5),
    ("r2", -0.5), ("accuracy", 0.5), ("log_loss", -(2 * math.log(0.5) + math.log(1e-15)) / 4)
])
def test_pooled_metrics(comp, metric, expected):
    with kx.run(metric) as r:
        info = r.predictions(training([0, 0.5, 0.5, 0]), metric=metric)
    assert info["score"] == pytest.approx(expected)


def test_detached_remote_blend_can_be_collected_elsewhere(machines, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(hosts.Transport, "POLL_S", (0.05,))
    hosts.HOSTS_FILE.parent.mkdir(exist_ok=True, parents=True)
    spec = {"local": True, "python": sys.executable, "dir": str(tmp_path / "executor")}
    hosts.HOSTS_FILE.write_text(json.dumps({"gpu": spec}))
    a, b = pair()
    args = ("ensemble", "r1", "r2", "--on", "gpu", "--detach", "--publish")
    result = call(capsys, *args, "--dry-run")
    assert "--on gpu --detach --publish --yes" in result["command"] and not Path(spec["dir"]).exists()
    job = call(capsys, *args, "--yes")
    assert job["detached"] and job["published"]
    machines("b")
    with kx.run("other"):
        pass
    call(capsys, "pull")
    ref = job["permanent"]
    call(capsys, "remote", "attach", ref, "--on", "gpu")
    call(capsys, "remote", "follow", ref)
    assert call(capsys, "predictions", ref, "--verify")["score"] == result["score"]
    trace = call(capsys, "evidence", ref)
    assert {s["uid"] for s in trace["runs"][0]["sources"]} == {a.uid, b.uid}
    call(capsys, "push")
    machines("a")
    call(capsys, "pull")
    assert call(capsys, "jobs")[0]["state"] == "done"
    assert call(capsys, "predictions", ref)["score"] == 1.0
    call(capsys, "history", "verify")


def test_local_detach_and_host_selection(comp, tmp_path, monkeypatch, capsys):
    pair()
    job = call(capsys, "ensemble", "r1", "r2", "--detach", "--yes")
    assert job["pid"] and job["detached"]
    call(capsys, "wait", job["run"], "--poll", "0.1", "--timeout", "1")
    assert call(capsys, "predictions", job["run"], "--verify")["score"] == 1
    monkeypatch.setattr(hosts.Transport, "POLL_S", (0.05,))
    hosts.HOSTS_FILE.parent.mkdir(exist_ok=True, parents=True)
    spec = {"local": True, "python": sys.executable, "dir": str(tmp_path / "executor")}
    hosts.HOSTS_FILE.write_text(json.dumps({"gpu": spec}))
    with (comp / "comp.yaml").open("a") as f:
        f.write("runs: {on: [gpu]}\n")
    from conftest import commit
    commit(comp)
    assert "timeout" in call(capsys, "ensemble", "r1", "r2", "--timeout", "nan", "--yes", status=1)["error"]
    result = call(capsys, "ensemble", "r1", "r2", "--yes")
    assert call(capsys, "show", result["run"])["job"]["host"] == "gpu"
