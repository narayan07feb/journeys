"""flow: steps, the crash check after each journey, and lossy drafts."""
import json
import subprocess

from pathlib import Path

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


FILLED = ("appId: {app}\n---\n- swipe:\n    start: ${{P}}\n    end: \\${{P}}\n- launchApp:\n    arguments:\n"
          "      n: ${{N}}  # a number\n      t: \"${{N}}\"\n- evalScript: ${{output.x = '${{N}}' + ${{Q}}}}\n- inputText: ${{Q}}\n")


def fill_flow(flows, tmp_path, monkeypatch, script, fill):
    """A flow with fill names, run by a stand-in maestro that keeps its arguments and the file it was given."""
    (flows / "team" / "fill.yaml").write_text(FILLED.format(app=APP))
    pack = journey(flows, {"flow": {"path": "team/fill.yaml", "env": {"Q": "a b"}, "fill": fill}})
    assert pack.errors == []
    d, _ = maestro(tmp_path, monkeypatch, f'case "$*" in *hierarchy*) echo "{{}}"; exit;; esac; '
                                          f'for a in "$@"; do echo "$a"; done > {tmp_path}/args; '
                                          f'for a in "$@"; do f="$a"; done; cp "$f" {tmp_path}/seen; ls -a {flows}/team '
                                          f'> {tmp_path}/ls; {script}')
    out, _, _ = run(pack, d, tmp_path)
    return out


def test_fill_writes_numbers_and_points_into_a_copy_next_to_the_flow(flows, tmp_path, monkeypatch):
    out = fill_flow(flows, tmp_path, monkeypatch, "", {"P": "10, 20", "N": "7"})
    assert out.status == "passed", out.message
    # only plain `key: ${NAME}` lines: \${P}, the quoted and script ${N} and ${Q} (an env name) stay
    assert (tmp_path / "seen").read_text() == FILLED.format(app=APP).replace("start: ${P}", "start: 10, 20").replace(
        "n: ${N}", "n: 7")
    args = (tmp_path / "args").read_text().splitlines()
    copy = Path(args[-1])
    assert args[:-1] == ["--device", "S1", "test", "-e", "Q=a b"] and copy.parent == flows / "team"
    assert copy.name.startswith(".fill.journeys-") and copy.name in (tmp_path / "ls").read_text()
    assert sorted(x.name for x in (flows / "team").iterdir()) == ["buy.yaml", "fill.yaml"]  # the copy is gone


@pytest.mark.parametrize("script, says", [('echo "no swipe at 10, 20"; exit 1', "no swipe at •••"),
                                          ("exec sleep 30", "no result in")])
def test_a_failed_or_slow_filled_flow_leaves_no_copy(flows, tmp_path, monkeypatch, script, says):
    monkeypatch.setattr("journeys.runner.FLOW_TIMEOUT_S", 1)
    out = fill_flow(flows, tmp_path, monkeypatch, script, {"P": "10, 20", "N": "3"})
    assert out.status == "failed" and says in out.message and "10, 20" not in out.message
    assert sorted(x.name for x in (flows / "team").iterdir()) == ["buy.yaml", "fill.yaml"]


@pytest.mark.parametrize("text, fill, says", [
    ("- swipe:\n    start: ${P}\n", {"P": "1\n- x"}, "fill P: a whole number"),
    ("- evalScript: |\n    ${output.m = `\n    count: ${P}\n    `}\n", {"P": "1"}, "fill P: not only plain"),
])
def test_the_driver_refuses_what_it_cannot_fill_safely_and_writes_nothing(tmp_path, text, fill, says):
    from journeys.drivers.maestro import filled
    (tmp_path / "f.yaml").write_text(text)
    with pytest.raises(DriverError, match=says):
        filled(tmp_path / "f.yaml", fill)
    assert [x.name for x in tmp_path.iterdir()] == ["f.yaml"]


@pytest.mark.parametrize("text", [
    "- evalScript: |\n    ${output.m = `\n    count: ${A}\n    `}\n",  # a script in block text
    "- swipe:\n    start: ${A}\n- inputText: \"a\n    count: ${A}\n    b\"\n",  # quoted text over three lines
    "# c\u2028\u2028\n- ${A}\n- evalScript: |\n    count: ${A}\n",  # a line break only YAML counts
    "- swipe:\n    start: ${A}\n- swipe: {start: ${B}}\n",  # does not parse
    "- swipe:\n    start: ${A}\n---\n- ${A}\n",  # a later document, not a key line
])
def test_validate_refuses_a_fill_line_that_is_inside_text(flows, text):
    (flows / "team" / "f.yaml").write_text(f"appId: {APP}\n---\n{text}")
    (e,) = journey(flows, {"flow": {"path": "team/f.yaml", "fill": {"A": "1"}}}).errors
    assert "fill A is also on a line YAML does not read" in e


@pytest.mark.parametrize("arg, error", [
    ("team/none.yaml", "is not a file"), ("team", "is not a file"), (5, "flow is a path"),
    ({"timeout_s": 5}, "flow is a path"), ({"path": "team/buy.yaml", "retries": 1}, "flow is a path"),
    ({"path": "team/buy.yaml", "timeout_s": 0}, "whole number of seconds"),
    ({"path": "team/buy.yaml", "timeout_s": True}, "whole number of seconds"),
    ({"path": "team/buy.yaml", "env": {"A=B": "x"}}, "flow env is"), ({"path": "team/buy.yaml", "env": {"A": 1}}, "flow env is"),
    ({"path": "team/buy.yaml", "env": None}, "flow env is"),
    ({"path": "team/buy.yaml", "env": {"A": "${NOPE}"}}, "${NOPE} is not declared"),
    ("team/other.yaml", "is for com.other"), ("team/bad.yaml", "cannot be read"),
    ({"path": "team/fill.yaml", "fill": {"A": "x"}}, "flow fill is"), ({"path": "team/fill.yaml", "fill": {"A": 5}}, "flow fill is"),
    ({"path": "team/fill.yaml", "fill": {"A": "1\n2"}}, "flow fill is"), ({"path": "team/fill.yaml", "fill": ["A"]}, "flow fill is"),
    ({"path": "team/fill.yaml", "fill": {"A": "1,2,3"}}, "flow fill is"), ({"path": "team/fill.yaml", "fill": {"A": "5%,5%"}}, "flow fill is"),
    ({"path": "team/fill.yaml", "fill": {"A": "${DEMO_SEARCH}"}}, "not ${...}: A is not"),
    ({"path": "team/esc.yaml", "fill": {"A": "1"}}, "has no line `key: ${NAME}` for fill A"),
    ({"path": "team/fill.yaml", "env": {"A": "1"}, "fill": {"A": "1"}}, "A is in env and in fill"),
    ({"path": "team/buy.yaml", "fill": {"A": "1"}}, "has no line `key: ${NAME}` for fill A"),
    ({"path": "team/suffix.yaml", "fill": {"A": "1"}}, "has no line `key: ${NAME}` for fill A"),
])
def test_validate_checks_a_flow_step(flows, arg, error):
    (flows / "team" / "other.yaml").write_text("appId: com.other\n---\n- back\n")
    (flows / "team" / "bad.yaml").write_text("appId: [\n---\n- back\n")
    (flows / "team" / "fill.yaml").write_text(f"appId: {APP}\n---\n- swipe:\n    start: ${{A}}\n")
    (flows / "team" / "suffix.yaml").write_text(f"appId: {APP}\n---\n- swipe:\n    start: ${{A}}#x\n")
    (flows / "team" / "esc.yaml").write_text(f"appId: {APP}\n---\n- inputText: \\${{A}}\n- swipe: {{start: ${{A}}}}\n# a: ${{A}}\n")
    (e,) = journey(flows, {"flow": arg}).errors
    assert error in e and "buy.yaml:" in e


def test_a_flow_with_an_alias_loop_is_reported_not_a_crash(flows):
    (flows / "team" / "f.yaml").write_text(f"appId: {APP}\n---\n- swipe:\n    start: ${{A}}\n- &a [*a]\n")
    assert journey(flows, {"flow": "team/f.yaml"}).errors == []
    assert journey(flows, {"flow": {"path": "team/f.yaml", "fill": {"A": "1"}}}).errors == []  # read once, no loop


def test_a_secret_that_holds_a_fill_value_is_still_masked_whole(flows, tmp_path, monkeypatch):
    monkeypatch.setattr("journeys.drivers.maestro.mask", lambda t: t.replace("9810012345", "•••"))
    out = fill_flow(flows, tmp_path, monkeypatch, 'echo "no text 9810012345 at 100"; exit 1', {"P": "1, 2", "N": "100"})
    assert out.status == "failed" and "no text ••• at •••" in out.message


def test_validate_reports_names_that_are_not_text_without_breaking(flows):
    (flows / "team" / "fill.yaml").write_text(f"appId: {APP}\n---\n- swipe:\n    start: ${{A}}\n")
    errors = journey(flows, {"flow": {"path": "team/fill.yaml", "env": {1: "x", "A": "1"}, "fill": {1: "2", "A": "1"}}}).errors
    assert any("flow env is" in e for e in errors) and any("1, A is in env and in fill" in e for e in errors)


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
    h = {"hook": "note"}
    for steps in [(h, f), (f, h), (h,)]:  # with a hook, Journeys starts the app unless told not to
        assert journey(flows, *steps).journeys["buy"].launch, steps
    j = journey(flows, h, f, start={"launch": False}).journeys["buy"]
    assert not j.launch and not j.auto


def test_a_hook_then_a_flow_with_launch_false_runs_in_that_order_and_starts_nothing(flows, tmp_path, monkeypatch):
    (flows / "hooks" / "note.sh").write_text(f'#!/bin/sh\necho "hook $JOURNEYS_SERIAL $JOURNEYS_APP" >> {tmp_path}/order\n')
    pack = journey(flows, {"hook": "note"}, {"flow": "team/buy.yaml"}, start={"launch": False})  # a new install first
    assert pack.errors == []
    d, _ = maestro(tmp_path, monkeypatch, f'echo "maestro $*" >> {tmp_path}/order')
    out, _, _ = run(pack, d, tmp_path, serial="S1")
    assert out.status == "passed" and out.start == "none", out.message
    assert (tmp_path / "order").read_text().splitlines() == [
        f"hook S1 {pack.app}", f"maestro --device S1 test {pack.root / 'team' / 'buy.yaml'}"]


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
    (f"[30039] : [55,0,{APP},0,java.lang.Error,x,A.java,1]", "failed"),  # logcat had no names for the tags
    (f"[30008] : [0,55,{APP},0,Input dispatching timed out]", "failed"),
    ("am_crash: [55,0", "unverified"),  # cut: whose crash it is cannot be told
    ("am_crash: !", "unverified"),  # logcat could not decode it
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
    assert not [c for c in calls if c[0] == "logcat" and {"-c", "-G", "--clear"} & set(c)]
    box = [c for c in calls if c[:4] == ("shell", "dumpsys", "dropbox", "--print")]  # read-only: the log had no stack
    assert len(calls) - len(box) == 3 and len(box) == 3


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


# from the review

def display_app(pack_dir, crash=False):
    app = yaml.safe_load((pack_dir / "fake" / "app.yaml").read_text())
    for e in app["screens"]["HOME"]["elements"]:
        if crash and e["text"].startswith("Display"):
            e["to"] = "CRASH"
    return FakeDriver(app)


def test_a_crash_during_an_after_hook_fails_the_journey(pack_dir, tmp_path, monkeypatch):
    f = pack_dir / "journeys" / "display.yaml"
    pack = Pack.load(pack_dir)
    pack.journeys["open-display"].after = ["any"]
    d = display_app(pack_dir)
    monkeypatch.setattr(Runner, "_hook", lambda self, ref: setattr(d, "crashes", d.crashes + 1))
    out, store, saved = run(pack, d, tmp_path, name="open-display")
    assert (out.status, saved["status"]) == ("failed", "failed") and "crashed" in out.message
    assert "FATAL" in store.failure(out.failure)["log"] and f.exists()


def test_a_crash_in_the_same_millisecond_as_the_start_counts(tmp_path):
    d = hooked("maestro", Phone({"app": APP, "start": "A", "screens": {"A": {"elements": []}}}), tmp_path)
    d._adb = _adb(0, b"1700000000.123456789\n")
    mark = d.errors_mark()
    d._adb = _adb(0, f"1700000000.123  1  1 I am_crash: [55,0,{APP},0,E,x,A.java,1]\n".encode())
    assert d.app_errors(mark, {APP})


def test_the_crash_log_holds_only_the_apps_own_traces(tmp_path):
    d = hooked("maestro", Phone({"app": APP, "start": "A", "screens": {"A": {"elements": []}}}), tmp_path)
    logs = {"events": f"1700000001.000  1  1 I am_crash: [55,0,{APP},0,E,x,A.java,1]\n",
            "crash": "1700000001.000  55  55 E AndroidRuntime: FATAL mine\n"
                     "1700000001.000  66  66 E AndroidRuntime: FATAL theirs\n"
                     f"1700000001.000  77  77 F DEBUG   : pid: 56, name: x  >>> {APP} <<<\n"
                     "1700000001.000  77  77 F DEBUG   : native frame\n"}
    d._adb = lambda *a, **k: _adb(0, logs[a[3]].encode())()
    log = d.app_errors(1700000000.0, {APP})
    assert "mine" in log and "native frame" in log and "theirs" not in log
    logs["events"] = f"1700000001.000  1  1 I am_anr  : [66,55,{APP},0,Input]\n"  # user 66, pid 55
    log = d.app_errors(1700000000.0, {APP})
    assert "mine" in log and "theirs" not in log


HELPER = "com.google.android.webview:sandboxed_process1:org.chromium.content.app.SandboxedProcessService1:29635_0"


def phone_logs(tmp_path, events="", crash="", box=None):
    """The driver on a stand-in adb that answers like a real phone's events and crash logs and dropbox."""
    d = hooked("maestro", Phone({"app": APP, "start": "A", "screens": {"A": {"elements": []}}}), tmp_path)
    logs = {"events": "1600000000.000  1  1 I am_proc_start: [0]\n" + events, "crash": crash}

    def adb(*a, **k):
        if a[0] == "logcat":
            return subprocess.CompletedProcess(a, 0, logs[a[3]].encode(), b"")
        if a[:4] == ("shell", "dumpsys", "dropbox", "--print"):
            return subprocess.CompletedProcess(a, 0, (box or {}).get(a[4], "").encode(), b"")
        raise AssertionError(a)
    d._adb = adb
    return d, logs


def started(pid, process, component):
    return f"1650000000.000  990  1089 I am_proc_start: [0,{pid},99687,{process},,{{{component}}}]\n"


def test_a_crash_of_the_apps_webview_helper_is_the_apps_crash(tmp_path):
    crash = (f"1700000001.284 29693 29693 E AndroidRuntime: FATAL EXCEPTION: main\n"
             f"1700000001.284 29693 29693 E AndroidRuntime: Process: {HELPER}, PID: 29693\n"
             "1700000001.300 31000 31000 E AndroidRuntime: FATAL another app\n")
    d, logs = phone_logs(tmp_path, started(29693, HELPER, f"{APP}/org.chromium.content.app.SandboxedProcessService1:29635_0"), crash)
    log = d.app_errors(1700000000.0, {APP})
    assert "helper process" in log and "FATAL EXCEPTION" in log and "another app" not in log
    logs["crash"] = crash.replace(f"Process: {HELPER}", "Process: com.other")  # the pid's line names another process
    assert d.app_errors(1700000000.0, {APP}) == ""


@pytest.mark.parametrize("events, crash", [
    (started(29693, HELPER, f"{APP}/x.S"), ""),  # killed when not needed: no crash lines
    (started(29693, HELPER, f"{APP}/x.S"), "1600000001.000 29693 29693 E AndroidRuntime: FATAL before the start\n"),
    (started(29693, HELPER, "com.other/x.S"), "1700000001.000 29693 29693 E AndroidRuntime: FATAL theirs\n"),
    (started(29693, APP, f"{APP}/.Main"), "1700000001.000 29693 29693 E AndroidRuntime: FATAL no am_crash\n"),
])
def test_no_crash_of_a_helper_is_found_where_there_is_none(tmp_path, events, crash):
    d, _ = phone_logs(tmp_path, events, crash)
    assert d.app_errors(1700000000.0, {APP}) == ""


def test_an_unreadable_crash_log_with_a_helper_running_is_not_a_pass(tmp_path):
    d, _ = phone_logs(tmp_path, started(29693, HELPER, f"{APP}/x.S"))
    real = d._adb
    d._adb = lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"gone") if "crash" in a else real(*a, **k)
    with pytest.raises(DriverError, match="crash log could not be read"):
        d.app_errors(1700000000.0, {APP})


def test_the_stack_comes_from_the_dropbox_when_the_log_lost_it(tmp_path):
    entry = ("2023-11-15 03:43:21 data_app_crash (text, 2925 bytes)\nProcess: {app}\nPID: 3677\nUID: 19203\n"
             "Timestamp: {at}+0530\n\njava.lang.RuntimeException: {why}\n\tat android.app.ActivityThread.main\n")
    sep = "========================================\n"
    box = {"data_app_crash": sep.join(entry.format(app=a, at=t, why=w) for a, t, w in [
        (APP, "2023-11-15 03:43:21.017", "mine"), ("com.other", "2023-11-15 03:43:21.500", "theirs"),
        (APP, "2023-11-14 03:43:21.017", "yesterday")])}  # since 1700000000 is 2023-11-15 03:43:20 +0530
    d, _ = phone_logs(tmp_path, f"1700000001.000  990  1 I am_crash: [3677,0,{APP},0,E,x,A.java,1]\n", box=box)
    log = d.app_errors(1700000000.0, {APP})
    assert "from the dropbox, data_app_crash" in log and "RuntimeException: mine" in log
    assert "theirs" not in log and "yesterday" not in log


def test_a_dropbox_that_cannot_be_read_keeps_the_crash_and_what_was_found(tmp_path):
    entry = (f"Process: {APP}\nPID: 3677\nTimestamp: 2023-11-15 03:43:21.017+0530\n\njava.lang.RuntimeException: mine\n")
    d, _ = phone_logs(tmp_path, f"1700000001.000  990  1 I am_crash: [3677,0,{APP},0,E,x,A.java,1]\n", box={"data_app_crash": entry})
    real = d._adb
    d._adb = lambda *a, **k: (_ for _ in ()).throw(DriverError("no answer")) if "data_app_anr" in a else real(*a, **k)
    log = d.app_errors(1700000000.0, {APP})
    assert "am_crash" in log and "RuntimeException: mine" in log and "data_app_anr could not be read" in log


@pytest.mark.parametrize("process, at, why", [
    (f"{APP}:worker", "2023-11-15 03:43:21.017", "another process of the app with the pid"),
    (APP, "2023-11-15 03:43:19.500", "half a second before the start"),
    (APP, "2023-11-15 03:43:21.123456789", "a time that cannot be read"),
])
def test_a_dropbox_entry_must_be_that_process_since_the_start(tmp_path, process, at, why):
    entry = f"Process: {process}\nPID: 3677\nTimestamp: {at}+0530\n\njava.lang.RuntimeException: wrong\n"
    d, _ = phone_logs(tmp_path, f"1700000000.500  990  1 I am_crash: [3677,0,{APP},0,E,x,A.java,1]\n", box={"data_app_crash": entry})
    log = d.app_errors(1700000000.0, {APP})
    assert "am_crash" in log and "wrong" not in log, why


def test_a_helper_record_is_only_its_own_lines(tmp_path):
    crash = (f"1700000002.000 29693 29693 E AndroidRuntime: Process: {HELPER}, PID: 29693\n"
             "1700000002.000 29693 29693 E AndroidRuntime: at helper.Frame\n"
             "1700000008.000 29693 29693 E AndroidRuntime: Process: com.other, PID: 29693\n"  # the pid went on to another app
             "1700000008.000 29693 29693 E AndroidRuntime: at their.Secret\n")
    d, _ = phone_logs(tmp_path, started(29693, HELPER, f"{APP}/x.S"), crash)
    log = d.app_errors(1700000000.0, {APP})
    assert "helper.Frame" in log and "their.Secret" not in log


@pytest.mark.parametrize("odd", ["\r", "\x0b", "\u2028"])
def test_a_control_character_in_a_crash_log_row_keeps_the_crash(tmp_path, odd):
    crash = f"1700000001.000  55  55 E AndroidRuntime: java.lang.Error: bad{odd}7\n"  # Java: 'bad<CR>7'
    d, _ = phone_logs(tmp_path, f"1700000001.000  1  1 I am_crash: [55,0,{APP},0,E,x,A.java,1]\n", crash)
    log = d.app_errors(1700000000.0, {APP})
    assert "am_crash" in log and f"bad{odd}7" in log


def test_another_apps_helper_of_the_same_name_is_not_the_apps(tmp_path):
    name = "com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0"
    events = started(500, name, f"{APP}/x.S0:0") + started(700, name, "com.other/x.S0:0")
    crash = (f"1700000001.000 700 700 E AndroidRuntime: Process: {name}, PID: 700\n"
             "1700000001.000 700 700 E AndroidRuntime: their secret\n"
             f"1700000002.000 31000 31000 F DEBUG   : pid: 7000, tid: 7000, name: x  >>> {name} <<<\n")
    d, _ = phone_logs(tmp_path, events, crash)
    assert d.app_errors(1700000000.0, {APP}) == ""


@pytest.mark.parametrize("odd", ["\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028"])
def test_a_control_character_in_a_message_keeps_the_row_whole(tmp_path, odd):
    other = f"1600000001.000  1  1 I am_wtf: [0,a{odd}b]\n"  # another app's line, before the start
    d, _ = phone_logs(tmp_path, other + f"1700000001.000  990  1 I am_crash: [3677,0,{APP},0,E,bad{odd}header,A.java,1]\n")
    assert "am_crash" in d.app_errors(1700000000.0, {APP})
    d, _ = phone_logs(tmp_path, other)
    assert d.app_errors(1700000000.0, {APP}) == ""


def test_a_native_helper_crash_is_found_by_its_dump(tmp_path):
    crash = (f"1700000003.000 31000 31000 F DEBUG   : pid: 29693, tid: 29693, name: ervice1  >>> {HELPER} <<<\n"
             "1700000003.000 31000 31000 F DEBUG   : signal 5 (SIGTRAP)\n")
    d, _ = phone_logs(tmp_path, started(29693, HELPER, f"{APP}/x.S"), crash)
    log = d.app_errors(1700000000.0, {APP})
    assert "helper process" in log and "SIGTRAP" in log


def test_a_crash_log_that_cannot_be_read_with_a_helper_running_is_not_a_pass(tmp_path):
    for text in ("not a log\n", "1700000001.284 unreadable\n"):
        d, _ = phone_logs(tmp_path, started(29693, HELPER, f"{APP}/x.S"), text)
        with pytest.raises(DriverError, match="crash log has a line that cannot be read"):
            d.app_errors(1700000000.0, {APP})


def test_a_native_stack_in_the_log_needs_no_dropbox(tmp_path):
    crash = f"1700000001.000  77  77 F DEBUG   : pid: 55, tid: 55, name: x  >>> {APP} <<<\n"
    d, _ = phone_logs(tmp_path, f"1700000001.000  1  1 I am_crash: [55,0,{APP},0,E,x,A.java,1]\n", crash)
    real = d._adb
    d._adb = lambda *a, **k: pytest.fail("read the dropbox") if "dropbox" in a else real(*a, **k)
    assert ">>> " in d.app_errors(1700000000.0, {APP})


def test_a_message_of_several_lines_is_one_record(tmp_path):
    d = hooked("maestro", Phone({"app": APP, "start": "A", "screens": {"A": {"elements": []}}}), tmp_path)
    old, at = "1600000000.000  1  1 I am_proc_start: [0]\n", "1700000001.000  1  7 I am_crash: "
    d._adb = _adb(0, f"{old}{at}[55,0,com.other,0,E,one\n{at}two,A.java,1]\n".encode())
    assert d.app_errors(1700000000.0, {APP}) == ""
    d._adb = _adb(0, f"{old}{at}[55,0,com.other,0,E,one,A.java,1]\n{at.replace('  7 ', '  8 ')}!\n".encode())
    with pytest.raises(DriverError, match="cannot be read"):
        d.app_errors(1700000000.0, {APP})


def test_a_log_tag_filter_in_the_environment_is_overridden(tmp_path):
    phone, calls = Phone({"app": APP, "start": "A", "screens": {"A": {"elements": []}}}), []
    d = hooked("maestro", phone, tmp_path)
    d._adb = lambda *a, **k: calls.append(a) or phone.adb(*a, **k)
    phone.app.crashes += 1
    assert d.app_errors(0.0, {APP})
    assert [c[-1] for c in calls if c[0] == "logcat"] == ["*:V", "*:V"]


def test_a_crash_in_a_failed_journeys_hook_is_added_to_its_failure(pack_dir, tmp_path, monkeypatch):
    pack, d = Pack.load(pack_dir), display_app(pack_dir)
    d.app["screens"]["DISPLAY"]["elements"] = []
    pack.journeys["open-display"].after = ["any"]
    monkeypatch.setattr(Runner, "_hook", lambda self, ref: setattr(d, "crashes", d.crashes + 1))
    out, store, _ = run(pack, d, tmp_path, name="open-display")
    assert out.status == "failed" and "during after:" in out.message
    assert "FATAL" in store.failure(out.failure)["log"]


def test_validate_never_prints_a_flows_values(flows):
    (flows / "team" / "bad.yaml").write_text("appId: private-token [\n  : x: y\n")
    for arg in ({"path": "team/buy.yaml", "env": {"T": "private-token", "N": 3}},
                {"path": "team/buy.yaml", "x": 1, "env": {"T": "private-token"}}, "team/bad.yaml",
                {"path": "team/buy.yaml", "fill": {"T": "private-token"}}):
        errors = journey(flows, {"flow": arg}).errors
        assert errors and "private-token" not in "".join(errors)


@pytest.mark.parametrize("arg", ["flows/Pay.yaml", {"path": "flows/Pay.yaml", "timeout_s": 5}])
def test_sync_keeps_a_file_a_flow_step_runs(pack_dir, arg):
    from journeys.sync import sync
    f = pack_dir / "pack.yaml"
    f.write_text(f.read_text() + "sync: {dir: flows}\n")
    (pack_dir / "flows").mkdir()
    dev = pack_dir / "flows" / "Pay.yaml"
    dev.write_text(f"appId: {APP}\n---\n- tapOn: Pay\n")
    sync(Pack.load(pack_dir))
    assert cli(pack_dir, "promote-journey", "pay") == 0
    pack = journey(pack_dir, {"flow": arg})
    _, left = sync(pack)
    assert dev.read_text().endswith("- tapOn: Pay\n") and "referenced" in {x.kind for x in left}


def test_a_failed_journey_waits_for_the_log_before_the_crash_check(pack_dir, tmp_path):
    d, calls = display_app(pack_dir, crash=True), []
    d.log_delay_s = 1.0
    real = d.app_errors
    d.app_errors = lambda *a: calls.append("read") or real(*a)
    store = Store(tmp_path / "state")
    pack = Pack.load(pack_dir)
    Runner(pack, d, store, store.new_run(), variables={}, sleep=calls.append).run_all(pack.select("open-display"))
    assert calls[-2:] == [1.0, "read"]


def test_ctrl_c_while_the_clock_is_read_still_runs_the_cleanup(pack_dir, tmp_path, monkeypatch):
    pack, d, ran = Pack.load(pack_dir), display_app(pack_dir), []
    pack.journeys["open-display"].after = ["any"]
    monkeypatch.setattr(Runner, "_hook", lambda self, ref: ran.append(ref))

    def stop():
        raise KeyboardInterrupt
    d.errors_mark = stop
    with pytest.raises(KeyboardInterrupt):
        run(pack, d, tmp_path, name="open-display")
    assert ran == ["any"]


@pytest.mark.parametrize("method", ["errors_mark", "app_errors"])
def test_a_driver_error_without_a_text_is_unverified(pack_dir, tmp_path, method):
    def no(*a):
        raise DriverError
    d = display_app(pack_dir)
    setattr(d, method, no)
    assert run(Pack.load(pack_dir), d, tmp_path, name="open-display")[0].status == "unverified"


def test_another_driver_is_refused_before_anything_runs(flows, tmp_path, monkeypatch, capsys):
    from journeys import droidlite
    journey(flows, {"flow": "team/buy.yaml"})
    assert cli(flows, "run", "buy", "--driver", "fake") == 2
    assert "needs the maestro or apksim driver, not fake" in capsys.readouterr().err and not (flows / "s" / "runs").exists()
    for k, v in {"PACK": flows, "DRIVER": "fake", "STATE": tmp_path / "st"}.items():
        monkeypatch.setenv(f"JOURNEYS_{k}", str(v))
    assert droidlite.main(["run", "buy"]) == 1
    assert "needs the maestro or apksim driver" in capsys.readouterr().out and not (tmp_path / "st" / "runs").exists()


def test_flow_output_is_masked_before_it_is_cut_and_env_values_are_not_recorded(flows, tmp_path, monkeypatch):
    token = "S3CRETTOKEN1234567890"
    pack = journey(flows, {"flow": {"path": "team/buy.yaml", "env": {"T": "${DEMO_SEARCH}", "PIN": "839421"}}})
    d, _ = maestro(tmp_path, monkeypatch, f'case "$*" in *hierarchy*) echo "{{}}";; *) echo "bad PIN 839421"; printf "%s%0470d" {token} 0; exit 1;; esac')
    out, store, _ = run(pack, d, tmp_path, variables={"DEMO_SEARCH": token})
    saved = "".join(p.read_text() for p in (tmp_path / "state").rglob("*.json"))
    assert out.status == "failed" and token[-10:] not in saved and "839421" not in saved
    assert "flow: team/buy.yaml (env " in saved


def test_left_out_holds_no_values_and_a_second_launch_is_kept(pack_dir, tmp_path):
    f = tmp_path / "pay.yaml"
    f.write_text(f"appId: {APP}\n---\n- launchApp: {{clearState: true}}\n- launchApp\n"
                 "- launchApp: {arguments: {token: private-token}}\n- tapOn: Pay\n")
    assert cli(pack_dir, "import", "maestro", str(f)) == 0
    text = (pack_dir / "drafts" / "pay.yaml").read_text()
    d = yaml.safe_load(text)
    assert "private-token" not in text and d["left_out"] == ["pay.yaml command 3: launchApp"]
    assert d["start"] == {"launch": True, "clear_state": True} and d["steps"] == [{"do": ["launch", {"tap": "Pay"}]}]


def test_a_flow_that_only_launches_is_not_lossy(tmp_path):
    from journeys.formats.maestro import import_flow
    f = tmp_path / "open.yaml"
    f.write_text(f"appId: {APP}\n---\n- launchApp\n")
    assert "left_out" not in import_flow(f, APP)[0]
    f.write_text(f"appId: {APP}\n---\n- launchApp\n- runFlow: x.yaml\n")
    assert len(import_flow(f, APP)[0]["left_out"]) == 2


def test_a_lossy_sync_draft_from_before_the_mark_is_refused_too(pack_dir, capsys):
    from journeys.sync import sync
    f = pack_dir / "pack.yaml"
    f.write_text(f.read_text() + "sync: {dir: flows}\n")
    (pack_dir / "flows").mkdir()
    (pack_dir / "flows" / "pay.yaml").write_text(f"appId: {APP}\n---\n- runFlow: login.yaml\n- tapOn: Pay\n")
    sync(Pack.load(pack_dir))
    d = pack_dir / "drafts" / "pay.yaml"
    data = yaml.safe_load(d.read_text())
    del data["left_out"]
    data["steps"].append({"see": "Paid"})  # edited since: login is still not in it
    d.write_text(yaml.safe_dump(data))
    state = pack_dir / "sync-state.json"
    old = json.loads(state.read_text())
    del old["flows"]["pay.yaml"]["marked"]
    old["flows"]["pay.yaml"]["left_out"] = ["pay.yaml command 1: launchApp {'token': 'private-token'}: no; left out"]
    state.write_text(json.dumps(old))
    assert cli(pack_dir, "promote-journey", "pay") == 2
    err = capsys.readouterr().err
    assert "pay.yaml command 1" in err and "private-token" not in err
    assert cli(pack_dir, "promote-journey", "pay", "--accept-lossy") == 0


def test_the_tracker_counts_unverified_and_droid_lite_watch_shows_failed(tmp_path, monkeypatch, capsys, pack_dir):
    from journeys import droidlite
    from journeys.tracker import summary
    store = Store(tmp_path / "st")
    r = store.new_run()
    r.data["journeys"] = [{"name": "a", "status": "passed"}, {"name": "b", "status": "unverified"}]
    r.save()
    (row,) = summary(store)["runs"]
    assert (row["passed"], row["failed"], row["unverified"]) == (1, 0, 1)
    monkeypatch.setenv("JOURNEYS_PACK", str(pack_dir))
    monkeypatch.setenv("JOURNEYS_STATE", str(tmp_path / "st"))
    monkeypatch.setattr(droidlite, "watch", lambda s: iter([{"status": "unverified", "message": "why"}]))
    assert droidlite.main(["watch"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
