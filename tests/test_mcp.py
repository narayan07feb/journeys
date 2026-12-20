import json
import subprocess
import sys


def rpc(proc, mid, method, params=None):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}) + "\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())


def call(proc, mid, name, **args):
    r = rpc(proc, mid, "tools/call", {"name": name, "arguments": args})["result"]
    text = r["content"][0]["text"]
    return r.get("isError", False), (json.loads(text) if text[:1] in "[{" else text)


def test_mcp_over_a_pipe(pack_dir, tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-m", "journeys", "--pack", str(pack_dir), "--state", str(tmp_path / "s"), "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        init = rpc(proc, 1, "initialize", {"protocolVersion": "2025-06-18"})
        assert init["result"]["serverInfo"]["name"] == "journeys"
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        tools = {t["name"] for t in rpc(proc, 2, "tools/list")["result"]["tools"]}
        assert {"start_run", "wait_run", "failure", "promote", "reject"} <= tools

        err, doc = call(proc, 3, "doctor")
        assert not err and doc["errors"] == [] and doc["journeys"] == 3
        err, msg = call(proc, 4, "start_run", target="smoke")
        assert err and "ask the user which tool" in msg  # the example pack names no driver
        err, msg = call(proc, 4, "start_run", target="smoke", driver="maestro")
        assert err and "serial is required" in msg
        err, msg = call(proc, 5, "start_run", target="nope", driver="fake")
        assert err and "no journey or set named nope" in msg

        err, started = call(proc, 6, "start_run", target="everything", driver="fake")
        assert not err
        err, done = call(proc, 7, "wait_run", run_id=started["run_id"], timeout_s=60)
        assert done["status"] == "failed"  # search-settings needs DEMO_SEARCH, which is not set
        by = {j["name"]: j for j in done["journeys"]}
        assert by["open-display"]["status"] == "passed"
        fid = by["search-settings"]["failure"]
        err, f = call(proc, 8, "failure", id=fid)
        assert f["message"] == "env var DEMO_SEARCH is not set"
        err, fl = call(proc, 9, "failures")
        assert fl[-1]["id"] == fid
        err, msg = call(proc, 10, "promote", id="P-9")
        assert err and "no proposal P-9" in msg
        assert rpc(proc, 11, "nope")["error"]["code"] == -32601
        err, msg = call(proc, 12, "no_such_tool")
        assert err
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def test_run_that_cannot_start_reports_it(pack_dir, tmp_path):
    from journeys.mcp_server import Server
    (pack_dir / "journeys" / "x.yaml").write_text("name: x\nsteps:\n  - expect: NOPE\n")
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    started = srv.start_run("smoke", driver="fake")  # the target exists; the child refuses the broken pack
    st = srv.wait_run(started["run_id"], timeout_s=30)
    assert st["status"] == "failed to start" and "unknown screen NOPE" in st["log"]


def test_start_run_asks_for_a_driver_the_pack_does_not_name(pack_dir, tmp_path):
    """Owner, 19 Nov: never assume a driver; the agent asks the user and passes the answer."""
    import pytest
    from journeys.mcp_server import Server
    f = pack_dir / "pack.yaml"
    f.write_text("\n".join(ln for ln in f.read_text().splitlines() if not ln.startswith("driver:")) + "\n")
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    with pytest.raises(ValueError, match="ask the user which tool"):
        srv.start_run("smoke", serial="emulator-5554")
    assert not (tmp_path / "s").exists()


def test_start_run_refuses_an_unknown_driver_and_a_bad_store_is_an_error_not_the_end(pack_dir, tmp_path):
    import pytest
    from journeys.mcp_server import Server
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    with pytest.raises(ValueError, match="not one of"):
        srv.start_run("smoke", driver="nonsense", serial="emulator-5554")
    srv.promote = lambda **k: {}["dst"]  # a corrupt proposal
    out = srv._call("promote", {})
    assert out["isError"] and "dst" in out["content"][0]["text"]


def test_start_run_takes_journeys_driver_as_the_answer(pack_dir, tmp_path, monkeypatch):
    import pytest
    from journeys.mcp_server import Server
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    monkeypatch.setenv("JOURNEYS_DRIVER", "maestro")
    with pytest.raises(ValueError, match="serial is required"):  # an answer, so the next question is the device
        srv.start_run("smoke")


def test_malformed_messages_get_an_error_not_the_end(pack_dir, tmp_path):
    import io
    import json
    from journeys.mcp_server import Server, serve_stdio
    out = io.StringIO()
    lines = ["5", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": "x"}),
             json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})]
    serve_stdio(Server(str(pack_dir), str(tmp_path / "s")), io.StringIO("\n".join(lines) + "\n"), out)
    replies = [json.loads(ln) for ln in out.getvalue().splitlines()]
    assert [r.get("error", {}).get("code") for r in replies] == [-32600, -32600, None] and replies[2]["result"] == {}


def test_start_run_refuses_a_target_with_nothing_to_run(pack_dir, tmp_path):
    import pytest
    from journeys.mcp_server import Server
    (pack_dir / "sets.yaml").write_text("sets:\n  empty: {tags: [nothing-has-this]}\n")
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    with pytest.raises(Exception, match="no journeys to run|empty"):
        srv.start_run("empty", driver="fake")


def test_run_ids_never_reach_outside_the_state_folder(pack_dir, tmp_path):
    import io
    import json
    import pytest
    from journeys.mcp_server import Server, serve_stdio
    (tmp_path / "outside.log").write_text("private")
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    for bad in ("../../outside", "../x"):
        with pytest.raises(ValueError, match="bad run id"):
            srv.run_status(bad)
    out = io.StringIO()
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": [1]}}
    serve_stdio(srv, io.StringIO(json.dumps(msg) + "\n" + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                                 + "\n"), out)
    replies = [json.loads(ln) for ln in out.getvalue().splitlines()]
    assert replies[0]["result"]["isError"] and replies[1]["result"] == {}


def test_any_error_inside_handle_is_an_error_reply(pack_dir, tmp_path, monkeypatch):
    import io
    import json
    from journeys.mcp_server import Server, serve_stdio
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    monkeypatch.setattr(srv, "handle", lambda msg: 1 / 0)
    out = io.StringIO()
    serve_stdio(srv, io.StringIO('{"jsonrpc": "2.0", "id": 7, "method": "ping"}\n'), out)
    assert json.loads(out.getvalue())["error"]["code"] == -32603


def test_the_no_driver_message_names_the_driver_tools(pack_dir, tmp_path):
    import pytest
    from journeys.mcp_server import Server
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    with pytest.raises(ValueError) as e:
        srv.start_run("smoke", serial="emulator-5554")
    assert "(maestro, speedrun, appium)" in str(e.value)


def test_run_status_shows_a_failed_set_hook(pack_dir, tmp_path):
    from journeys.mcp_server import Server
    (pack_dir / "hooks" / "cleanup.sh").write_text("#!/bin/sh\necho still on >&2\nexit 5\n")
    (pack_dir / "hooks" / "cleanup.sh").chmod(0o755)
    f = pack_dir / "pack.yaml"
    f.write_text(f.read_text().replace("hooks:\n", "hooks:\n  cleanup: [hooks/cleanup.sh]\n"))
    (pack_dir / "sets.yaml").write_text("sets:\n  smoke: {tags: [smoke], before: [note], after: [cleanup]}\n")
    srv = Server(str(pack_dir), str(tmp_path / "s"))
    st = srv.wait_run(srv.start_run("smoke", driver="fake")["run_id"], timeout_s=60)
    assert st["status"] == "failed" and [j["status"] for j in st["journeys"]] == ["passed", "passed"]
    assert st["error"] == "set after: hook cleanup exited 5: still on"
    assert [(h["phase"], h["status"]) for h in st["hooks"]] == [("before", "passed"), ("after", "failed")]


def test_run_status_masks_a_build_kept_before_its_secret_was_known(pack_dir, tmp_path, monkeypatch):
    from journeys.mcp_server import Server
    from journeys.results import Store, set_secrets
    store = Store(tmp_path / "masked")
    run = store.new_run(pack="p", journeys=[{"name": "a", "status": "passed", "build": {"version_name": "hunter22"}}])
    server = Server(pack_dir)
    monkeypatch.setattr(server, "_store", lambda: store)
    try:
        set_secrets(["hunter22"])
        assert server.run_status(run.id)["journeys"][0]["build"] == {"version_name": "•••"}
    finally:
        set_secrets([])
