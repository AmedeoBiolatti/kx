"""Inspect a decision without fetching anything or following text as a reference."""
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest
from conftest import submittable
from test_ensemble import call, pair

import kx
from kx.ledger import config
from kx.ledger.store import Store
from kx.views.dashboard import Handler


def test_trace_task_finding_and_submission(comp, capsys, fake_kaggle):
    call(capsys, "task", "add", "Validate the model")
    call(capsys, "task", "start", "T1")
    source = submittable(comp)
    call(capsys, "finding", "add", "Baseline. See r999 in my notes.", "--evidence", source.id)
    submission = call(capsys, "submit", source.id, "-m", "baseline", "--yes")
    assert len(fake_kaggle.sent) == 1
    call(capsys, "sync")
    direct = call(capsys, "evidence", source.id)
    assert direct["runs"][0]["id"] == source.id
    assert direct["runs"][0]["scores"][0]["value"] == 0.8
    assert direct["runs"][0]["task"].endswith("/T1")
    [link] = direct["findings"]
    [sub] = direct["submissions"]
    assert sub["artifact"] and sub["public"] == 0.5 and sub["permanent"] == submission["permanent"]
    assert link["evidence"][0]["uid"] == source.uid
    assert "r999" in link["text"]
    for ref in ("T1", "S1", "F1", link["permanent"], sub["permanent"]):
        d = call(capsys, "evidence", ref)
        assert d["roots"] == [source.id] and d["shared_protocols"] == direct["shared_protocols"]
        assert d["runs"] == direct["runs"] and d["findings"] == direct["findings"]
        assert d["submissions"] == direct["submissions"]


def test_noncomparable_partial_and_superseded_evidence(comp, capsys):
    with kx.run("first") as a:
        a.score(0.7, kx.Protocol("cv5", folds="a"))
    with kx.run("second") as b:
        b.score(0.8, kx.Protocol("cv5", folds="b"))
    call(capsys, "finding", "add", "same name, new split", "--evidence", "r1", "r2")
    d = call(capsys, "evidence", "F1")
    assert len(d["runs"]) == 2 and not d["shared_protocols"]
    assert "no shared validation protocol" in str(d["warnings"])
    call(capsys, "finding", "withdraw", "F1", "--note", "incomparable")
    assert "withdrawn" in str(call(capsys, "evidence", "F1")["warnings"])
    with pytest.raises(RuntimeError), kx.run("partial", kind="probe") as r:
        call(capsys, "finding", "add", "possible improvement", "--partial", "--evidence", r.id)
        assert "running" in str(call(capsys, "evidence", "F2")["warnings"])
        raise RuntimeError("interrupted")
    assert "failed" in str(call(capsys, "evidence", "F2")["warnings"])
    call(capsys, "finding", "add", "hypothesis only")
    d = call(capsys, "evidence", "F3")
    assert d["roots"] == d["runs"] == [] and d["warnings"]
    call(capsys, "evidence", a.id, "--depth", "-1", status=2)


def test_parent_and_input_paths_are_distinct_and_bounded(comp, capsys):
    with kx.run("input") as a:
        a.artifact("model.pt").write_bytes(b"012345")
    with kx.run("consumer", parent=a.id) as b:
        assert kx.output(a.id, "model.pt").read_bytes() == b"012345"
    with kx.run("child", parent=b.id) as c:
        pass
    trace = call(capsys, "evidence", c.id, "--depth", "1")
    assert trace["truncated"] and [r["id"] for r in trace["runs"]] == [c.id, b.id]
    trace = call(capsys, "evidence", c.id)
    assert [r["id"] for r in trace["runs"]] == [c.id, b.id, a.id]
    assert [r["depth"] for r in trace["runs"]] == [0, 1, 2]
    assert {e["relation"] for e in trace["runs"][1]["sources"]} == {"input", "parent"}
    assert trace["runs"][1]["inputs"][0]["local"] and not trace["truncated"]
    a.artifact("model.pt").unlink()
    trace = call(capsys, "evidence", c.id)
    assert "missing" in str(trace["warnings"]) and not trace["runs"][1]["inputs"][0]["local"]
    with Store(config.load()) as st:
        st.update("runs", {"parent": c.id}, id=a.id)  # a damaged old graph must still terminate
    assert len(call(capsys, "evidence", c.id)["runs"]) == 3


def test_dashboard_only_previews_and_never_fetches(comp, capsys, monkeypatch):
    from kx.ledger import blobs
    from kx.runs import ensemble
    a, b = pair()
    expected = call(capsys, "ensemble", "r1", "r2", "--weights", "3", "1", "--dry-run")
    monkeypatch.setattr(Handler, "comps", {"demo": comp})
    monkeypatch.setattr(Handler, "default", "demo")
    monkeypatch.setattr(ensemble, "create", lambda *a, **k: pytest.fail("GET started a run"))
    monkeypatch.setattr(blobs, "fetch", lambda *a, **k: pytest.fail("GET fetched files"))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        def get(endpoint, **params):
            url = f"http://127.0.0.1:{server.server_port}/api/{endpoint}?" + urlencode({"comp": "demo", **params})
            with urlopen(url, timeout=15) as result:
                return json.load(result)
        try:
            assert get("ensemble", runs=f"{a.permanent},{b.permanent}", weights="3,1", yes="1") == expected
            assert get("evidence", ref=b.permanent)["roots"] == [b.id]
            with pytest.raises(HTTPError) as err:
                get("ensemble", runs="r1,--yes")
            assert err.value.code == 400
            (b.dir / "predictions/test.csv").unlink()
            with pytest.raises(HTTPError) as err:
                get("ensemble", runs="r1,r2")
            assert err.value.code == 400
            assert get("ensemble", runs="r1,r2", oof=1)["test_rows"] == 0
        finally:
            server.shutdown()
    assert len(call(capsys, "runs")) == 2
