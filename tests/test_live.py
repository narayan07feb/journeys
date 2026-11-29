import json
import threading
import urllib.request

from journeys.cli import main
from journeys.live import panel, serve, watch
from journeys.results import Store, write_json


def test_live_json_written_during_run(pack_dir, tmp_path, capsys):
    base = ["--pack", str(pack_dir), "--state", str(tmp_path / "s")]
    assert main(base + ["run", "open-display", "--driver", "fake"]) == 0
    live = json.loads((tmp_path / "s" / "live.json").read_text())
    assert live["journey"] == "open-display" and live["status"] == "passed"
    assert live["step"] == "5 of 5" and live["screen"] == "SETTINGS-HOME"
    p = panel(live)
    assert p["status"] == "passed" and ["Screen", "SETTINGS-HOME"] in p["rows"]


def test_history_marks_flaky(tmp_path):
    store = Store(tmp_path)
    for statuses in (["passed", "passed"], ["failed", "passed"], ["passed", "passed"], ["failed", "passed"]):
        run = store.new_run()
        run.data["journeys"] = [{"name": "a", "status": statuses[0]}, {"name": "b", "status": statuses[1]}]
        run.save()
    h = store.history()
    assert h["a"]["results"] == ["passed", "failed", "passed", "failed"] and h["a"]["flaky"]
    assert not h["b"]["flaky"] and h["b"]["passed"] == 4
    run = store.new_run()
    run.data["journeys"] = [{"name": "c", "status": "passed"}]
    run.save()
    for _ in range(2):
        run = store.new_run()
        run.data["journeys"] = [{"name": "c", "status": "failed"}]
        run.save()
    assert not store.history()["c"]["flaky"]  # broke once and stays broken: a real break


def test_server_serves_page_and_json(tmp_path):
    store = Store(tmp_path)
    write_json(tmp_path / "live.json", {"run": "r1", "journey": "j"})
    srv = serve(store, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        assert b"Journeys" in urllib.request.urlopen(base + "/").read()
        assert json.load(urllib.request.urlopen(base + "/live.json"))["run"] == "r1"
        assert json.load(urllib.request.urlopen(base + "/failures.json")) == []
        assert srv.server_address[0] == "127.0.0.1"
    finally:
        srv.shutdown()
        srv.server_close()


def test_watch_yields_changes_only(tmp_path):
    store = Store(tmp_path)
    write_json(tmp_path / "live.json", {"run": "r", "step": "1 of 2"})
    got = list(watch(store, interval=0.01, stop_after=0.1))
    assert got == [{"run": "r", "step": "1 of 2"}]


def _same_second(monkeypatch, tokens):
    import journeys.results as results
    monkeypatch.setattr(results.time, "strftime", lambda fmt: "20260101-000000-")
    it = iter(tokens)
    monkeypatch.setattr(results.secrets, "token_hex", lambda n: next(it))


def test_a_run_id_in_use_is_never_made_again(tmp_path, monkeypatch):
    """Runs started in one second share the time part: an id a run or an MCP start already has is skipped."""
    import re
    store = Store(tmp_path)
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}", store.make_run_id())
    _same_second(monkeypatch, ["aa", "aa", "bb", "bb", "cc"])
    assert store.new_run().id == "20260101-000000-aa"
    assert store.new_run().id == "20260101-000000-bb"
    (tmp_path / "mcp-runs").mkdir()
    (tmp_path / "mcp-runs" / "20260101-000000-cc.log").write_text("")
    _same_second(monkeypatch, ["cc", "aa", "dd"])
    assert store.make_run_id() == "20260101-000000-dd"  # the MCP server passes it on as a given --run-id


def test_a_made_run_id_another_process_took_is_made_again(tmp_path, monkeypatch):
    import pytest
    store = Store(tmp_path)
    ids = iter(["r-1", "r-1", "r-2"])
    monkeypatch.setattr(store, "make_run_id", lambda: next(ids))
    assert store.new_run().id == "r-1" and store.new_run().id == "r-2"
    monkeypatch.setattr(store, "make_run_id", lambda: "r-1")
    with pytest.raises(ValueError, match="could not make a free run id"):
        store.new_run()
    monkeypatch.setattr(store, "make_run_id", lambda: "r-9")
    with pytest.raises(ValueError, match="run r-2 already exists"):
        store.new_run("r-2")  # a given id is never changed for another
    assert store.new_run("r-3").id == "r-3"
