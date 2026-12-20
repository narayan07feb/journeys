"""flow: steps, the crash check after each journey, and lossy drafts."""
import json
import subprocess

import pytest
import yaml

from journeys.cli import main
from journeys.drivers.base import DriverError
from journeys.drivers.fake import FakeDriver
from journeys.drivers.maestro import MaestroDriver
from journeys.pack import Pack
from journeys.results import Store
from journeys.runner import Runner
from phone_sim import Phone, hooked

APP = "com.android.settings"


def cli(pack_dir, *args):
    return main(["--pack", str(pack_dir), "--state", str(pack_dir / "s"), *args])


@pytest.fixture
def flows(pack_dir):
    """The example pack on the maestro driver, with a team flow next to it and a journey that runs it."""
    f = pack_dir / "pack.yaml"
    f.write_text("".join(ln for ln in f.read_text().splitlines(True) if not ln.startswith("driver:")) + "driver: maestro\n")
    (pack_dir / "team").mkdir()
    (pack_dir / "team" / "buy.yaml").write_text(f"appId: {APP}\n---\n- runFlow: login.yaml\n")
    return pack_dir


def journey(pack_dir, *steps, **more) -> Pack:
    (pack_dir / "journeys" / "buy.yaml").write_text(yaml.safe_dump({"name": "buy", **more, "steps": list(steps)}))
    return Pack.load(pack_dir)


def run(pack, driver, tmp_path, name="buy", **kw):
    store = Store(tmp_path / "state")
    r = store.new_run(pack=pack.name)
    (out,) = Runner(pack, driver, store, r, sleep=lambda s: None, variables=kw.pop("variables", {}), **kw).run_all(pack.select(name))
    return out, store, store.run(r.id)


def maestro(tmp_path, monkeypatch, script):
    """The real driver with a stand-in for the maestro program, and a pretend phone for adb."""
    b = tmp_path / "maestro"
    b.write_text(f"#!/bin/sh\n{script}\n")
    b.chmod(0o755)
    phone = Phone(yaml.safe_load(f"{{app: {APP}, start: A, screens: {{A: {{elements: [{{text: Hi}}]}}}}}}"))
    d = MaestroDriver(str(b))
    d._adb = phone.adb
    d.start(APP, "S1")
    return d, phone


def test_a_flow_runs_the_teams_file_in_place_with_env_and_no_launch(flows, tmp_path, monkeypatch):
    pack = journey(flows, {"flow": {"path": "team/buy.yaml", "env": {"USER": "${DEMO_SEARCH}", "Q": "a=b c"}}})
    assert pack.errors == [] and pack.journeys["buy"].launch is False
    d, _ = maestro(tmp_path, monkeypatch, f'for a in "$@"; do echo "$a"; done >> {tmp_path}/args')
    out, _, _ = run(pack, d, tmp_path, variables={"DEMO_SEARCH": "joe"})
    assert out.status == "passed", out.message
    assert (tmp_path / "args").read_text().splitlines() == [  # one call: no launch flow before it
        "--device", "S1", "test", "-e", "Q=a=b c", "-e", "USER=joe", str(pack.root / "team" / "buy.yaml")]


def test_a_failed_flow_fails_the_journey_and_nothing_is_tapped_after_it(flows, tmp_path, monkeypatch):
    f = flows / "pack.yaml"
    f.write_text(f.read_text().replace("allowed: false", "allowed: true"))
    pack = journey(flows, {"flow": "team/buy.yaml"})
    d, _ = maestro(tmp_path, monkeypatch, 'case "$*" in *hierarchy*) echo "{}";; *) echo "Pay is not visible"; exit 1;; esac')
    monkeypatch.setattr("journeys.runner.explore", lambda *a: pytest.fail("explored after a flow"))
    out, store, _ = run(pack, d, tmp_path)
    assert out.status == "failed" and "Pay is not visible" in out.message
    assert "log" not in store.failure(out.failure)


def test_a_flow_that_takes_too_long_fails_without_its_env_in_the_message(flows, tmp_path, monkeypatch):
    pack = journey(flows, {"flow": {"path": "team/buy.yaml", "timeout_s": 1, "env": {"PIN": "77"}}})
    d, _ = maestro(tmp_path, monkeypatch, 'case "$*" in *hierarchy*) echo "{}";; *) exec sleep 30;; esac')
    out, _, _ = run(pack, d, tmp_path)
    assert out.status == "failed" and "no result in 1 s" in out.message and "PIN" not in out.message


@pytest.mark.parametrize("arg, error", [
    ("team/none.yaml", "is not a file"), ("team", "is not a file"), (5, "flow is a path"),
    ({"timeout_s": 5}, "flow is a path"), ({"path": "team/buy.yaml", "retries": 1}, "flow is a path"),
    ({"path": "team/buy.yaml", "timeout_s": 0}, "whole number of seconds"),
    ({"path": "team/buy.yaml", "timeout_s": True}, "whole number of seconds"),
    ({"path": "team/buy.yaml", "env": {"A=B": "x"}}, "flow env is"), ({"path": "team/buy.yaml", "env": {"A": 1}}, "flow env is"),
    ({"path": "team/buy.yaml", "env": None}, "flow env is"),
    ({"path": "team/buy.yaml", "env": {"A": "${NOPE}"}}, "${NOPE} is not declared"),
    ("team/other.yaml", "is for com.other"), ("team/bad.yaml", "cannot be read"),
])
def test_validate_checks_a_flow_step(flows, arg, error):
    (flows / "team" / "other.yaml").write_text("appId: com.other\n---\n- back\n")
    (flows / "team" / "bad.yaml").write_text("appId: [\n---\n- back\n")
    (e,) = journey(flows, {"flow": arg}).errors
    assert error in e and "buy.yaml:" in e


def test_a_flow_needs_the_maestro_driver(flows, tmp_path):
    f = flows / "pack.yaml"
    f.write_text(f.read_text().replace("driver: maestro", "driver: speedrun"))
    assert any("needs driver: maestro, not speedrun" in e for e in journey(flows, {"flow": "team/buy.yaml"}).errors)
    f.write_text(f.read_text().replace("driver: speedrun", "driver: maestro"))
    fake = FakeDriver(yaml.safe_load((flows / "fake" / "app.yaml").read_text()))  # --driver fake: no validate error
    out, _, _ = run(Pack.load(flows), fake, tmp_path)
    assert out.status == "failed" and "needs the maestro driver" in out.message


def test_launch_default_only_changes_for_a_journey_with_only_flows(flows):
    f = {"flow": "team/buy.yaml"}
    assert journey(flows, f, {"see": "Hi"}).journeys["buy"].launch
    assert journey(flows, f, start={"launch": True}).journeys["buy"].launch
    assert journey(flows, f, start={"clear_state": True}).journeys["buy"].launch


@pytest.mark.parametrize("tool", ["maestro", "appium"])
def test_a_flow_journey_is_not_exported_as_an_empty_test(flows, tool, capsys):
    journey(flows, {"flow": "team/buy.yaml"})
    assert cli(flows, "export", tool, "buy") == 2
    assert "already runs the team's own Maestro file" in capsys.readouterr().err


# the crash check

def crash_in_flow(d, phone, line=None):
    real = d._run

    def go(*a, **k):
        phone.app.crashes += line is None and a[0] == "test"  # not on the screen read after it
        if line:
            phone.events.append(line)
        return real(*a, **k)
    d._run = go


def test_a_crash_the_flow_did_not_see_fails_the_journey_with_the_log(flows, tmp_path, monkeypatch):
    pack = journey(flows, {"flow": "team/buy.yaml"})
    d, phone = maestro(tmp_path, monkeypatch, "exit 0")
    crash_in_flow(d, phone)
    out, store, saved = run(pack, d, tmp_path)
    assert (out.status, saved["status"]) == ("failed", "failed") and "crashed" in out.message
    assert f"am_crash: [123,0,{APP}" in store.failure(out.failure)["log"]
    del d._run  # the crash in the log is now before the next journey's start
    out, _, _ = run(pack, d, tmp_path)
    assert out.status == "passed", out.message


@pytest.mark.parametrize("event, status", [
    (f"am_anr  : [0,55,{APP},123,Input dispatching timed out]", "failed"),
    (f"am_crash: [55,0,{APP}:remote,0,Native crash,Segmentation fault,unknown,0]", "failed"),
    (f"am_crash: [55,0,{APP}.other,0,java.lang.Error,about {APP},A.java,1]", "passed"),
    (f"am_proc_start: [0,55,10001,{APP},,]", "passed"),
])
def test_which_events_count_as_the_apps(flows, tmp_path, monkeypatch, event, status):
    import time
    pack = journey(flows, {"flow": "team/buy.yaml"})
    d, phone = maestro(tmp_path, monkeypatch, "exit 0")
    crash_in_flow(d, phone, f"{time.time() + 5:.3f}  1000  1200 I {event}")
    assert run(pack, d, tmp_path)[0].status == status


def _adb(rc=0, out=b""):
    return lambda *a, **k: subprocess.CompletedProcess(a, rc, out, b"gone")


@pytest.mark.parametrize("what, rc, text", [
    ("logcat", 1, b""), ("logcat", 0, b""), ("logcat", 0, b"not a log\n"),
    ("logcat", 0, b"9999999999.000  1  1 I am_proc_start: [0]\n"),  # wrapped: the oldest line is after the start
    ("shell", 1, b""), ("shell", 0, b"date: bad format\n"),
])
def test_a_read_that_fails_is_unverified_never_passed(flows, tmp_path, monkeypatch, what, rc, text):
    pack = journey(flows, {"flow": "team/buy.yaml"})
    d, phone = maestro(tmp_path, monkeypatch, "exit 0")
    d._adb = lambda *a, **k: _adb(rc, text)() if a[0] == what else phone.adb(*a, **k)
    out, store, saved = run(pack, d, tmp_path)
    assert (out.status, saved["status"]) == ("unverified", "unverified")
    assert "cannot be ruled out" in out.message and store.history() == {}


def test_a_driver_that_cannot_tell_is_unverified_and_the_run_exits_1(pack_dir, monkeypatch, capsys):
    def no(self, *a):
        raise DriverError("no log here")
    monkeypatch.setattr(FakeDriver, "app_errors", no)
    assert cli(pack_dir, "run", "open-display", "--driver", "fake") == 1
    out = capsys.readouterr().out
    assert "unverified open-display  unverified: every step passed" in out and "0/1 passed" in out


def test_droid_lite_shows_unverified_as_failed(pack_dir, monkeypatch, capsys, tmp_path):
    from journeys import droidlite
    monkeypatch.setattr(FakeDriver, "app_errors", lambda self, *a: (_ for _ in ()).throw(DriverError("no log")))
    monkeypatch.setattr(droidlite, "on_kill", lambda: None)
    monkeypatch.setenv("JOURNEYS_DRIVER", "fake")
    monkeypatch.setenv("JOURNEYS_STATE", str(tmp_path / "st"))
    assert droidlite.cmd_run(Pack.load(pack_dir), "open-display") == 1
    last = [json.loads(x) for x in capsys.readouterr().out.splitlines()][-1]
    assert last["status"] == "failed" and last["message"].startswith("unverified:")


def test_a_failed_step_keeps_its_message_and_gets_the_crash_log(pack_dir, tmp_path):
    app = yaml.safe_load((pack_dir / "fake" / "app.yaml").read_text())
    for e in app["screens"]["HOME"]["elements"]:
        if e["text"].startswith("Display"):
            e["to"] = "CRASH"
    out, store, _ = run(Pack.load(pack_dir), FakeDriver(app), tmp_path, name="open-display")
    assert out.status == "failed" and "SETTINGS-DISPLAY" in out.message and "crashed" in out.message
    assert "FATAL EXCEPTION" in store.failure(out.failure)["log"]


def test_the_log_reads_never_clear_or_resize_a_buffer(tmp_path):
    phone, calls = Phone({"app": APP, "start": "A", "screens": {"A": {"elements": []}}}), []
    d = hooked("maestro", phone, tmp_path)
    d._adb = lambda *a, **k: calls.append(a) or phone.adb(*a, **k)
    mark = d.errors_mark()
    phone.app.crashes += 1
    assert d.app_errors(mark, {APP})
    assert not [c for c in calls if c[0] == "logcat" and {"-c", "-G", "--clear"} & set(c)] and len(calls) == 3


# lossy drafts

def test_promote_refuses_a_lossy_import_unless_accepted(pack_dir, tmp_path, capsys):
    f = tmp_path / "pay.yaml"
    f.write_text(f"appId: {APP}\n---\n- launchApp\n- runFlow: login.yaml\n- tapOn: Pay\n")
    assert cli(pack_dir, "import", "maestro", str(f)) == 0
    d = pack_dir / "drafts" / "pay.yaml"
    assert len(yaml.safe_load(d.read_text())["left_out"]) == 1 and cli(pack_dir, "validate") == 0
    capsys.readouterr()
    assert cli(pack_dir, "promote-journey", "pay") == 2
    err = capsys.readouterr().err
    assert "pay.yaml command 2" in err and "--accept-lossy" in err and d.exists()
    assert cli(pack_dir, "promote-journey", "pay", "--accept-lossy") == 0
    assert (pack_dir / "journeys" / "pay.yaml").exists()


def test_a_whole_import_is_promoted_as_before(pack_dir, tmp_path):
    f = tmp_path / "pay.yaml"
    f.write_text(f"appId: {APP}\n---\n- launchApp\n- tapOn: Pay\n")
    assert cli(pack_dir, "import", "maestro", str(f)) == 0
    assert "left_out" not in (pack_dir / "drafts" / "pay.yaml").read_text()
    assert cli(pack_dir, "promote-journey", "pay") == 0


def test_a_sync_import_marks_the_draft_and_a_clean_reimport_clears_it(pack_dir):
    from journeys.sync import sync
    f = pack_dir / "pack.yaml"
    f.write_text(f.read_text() + "sync: {source: framework, dir: flows}\n")
    (pack_dir / "flows").mkdir()
    flow = pack_dir / "flows" / "pay.yaml"
    flow.write_text(f"appId: {APP}\n---\n- runFlow: login.yaml\n- tapOn: Pay\n")
    sync(Pack.load(pack_dir))
    assert cli(pack_dir, "promote-journey", "pay") == 2
    flow.write_text(f"appId: {APP}\n---\n- tapOn: Pay\n")
    sync(Pack.load(pack_dir))
    assert Pack.load(pack_dir).drafts["pay"].left_out == [] and cli(pack_dir, "promote-journey", "pay") == 0
