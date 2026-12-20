"""start: auto (the default) goes on from the screen the app is on; install skips a build the device has."""
import hashlib

import pytest
import yaml

from journeys.cli import main
from journeys.drivers.base import DriverError
from journeys.drivers.fake import FakeDriver
from journeys.journey import load_journeys
from journeys.pack import Pack
from journeys.results import Store
from journeys.runner import Runner

LAUNCHES = ("launchApp", {"launchApp": {"clearState": True}})


@pytest.fixture
def go(tappable_pack_dir, tmp_path):
    """go(steps, start=...) runs one journey on `go.d`, whose state stays between calls; go.launches: its starts."""
    f = tappable_pack_dir / "fake" / "app.yaml"
    d = FakeDriver(yaml.safe_load(f.read_text()))
    store = Store(tmp_path / "state")

    def run(*steps, heal=False, after=(), same_run=None, **keys):
        j = {"name": "j", "steps": list(steps), "after": list(after), **keys}
        (tappable_pack_dir / "journeys" / "j.yaml").write_text(yaml.safe_dump(j))
        pack = Pack.load(tappable_pack_dir)
        assert pack.errors == []
        d.log.clear()
        r = same_run or Runner(pack, d, store, store.new_run(), variables={}, sleep=lambda s: None, heal=heal)
        run.runner = r
        (out,) = r.run_all([pack.journeys["j"]])
        run.launches = [c for c in d.log if c in LAUNCHES]
        return out
    run.d, run.store, run.root = d, store, tappable_pack_dir
    return run


def test_auto_goes_on_from_the_current_screen(go):
    out = go({"expect": "SETTINGS-DISPLAY"})  # not running yet
    assert (out.status, out.start, go.launches) == ("passed", "restart", ["launchApp"])
    out = go({"expect": "SETTINGS-ABOUT"})  # Display -> Home -> About, no launch and no proposal
    assert (out.status, out.start, go.launches) == ("passed", "current", [])
    assert out.changes == [] and go.store.proposals() == [] and [s.text for s in out.steps][0] == "start: auto"
    out = go({"goto": "SETTINGS-ABOUT"})  # already there
    assert (out.status, out.start, go.d.log) == ("passed", "current", [])
    run = go.store.run(go.runner.run.id)
    assert run["journeys"][0]["start"] == "current"


@pytest.mark.parametrize("lost", ["unknown screen", "no path", "behind the launcher", "another app", "no look", "broken way"])
def test_auto_restarts_once_when_it_cannot_go_on(go, lost, monkeypatch):
    assert go({"expect": "SETTINGS-ABOUT"}).status == "passed"
    d = go.d
    if lost == "unknown screen":
        d.app["screens"]["ODD"] = {"elements": [{"text": "Hi"}]}
        d.stack = ["ODD"]
    elif lost == "no path":
        f = go.root / "map" / "edges.yaml"
        edges = [e for e in yaml.safe_load(f.read_text())["edges"] if e["from"] != "SETTINGS-ABOUT"]
        f.write_text(yaml.safe_dump({"edges": edges}))
    elif lost == "behind the launcher":
        d.home = True
    elif lost == "another app":
        d.app["screens"]["ABOUT"]["package"] = "com.other"
    elif lost == "no look":
        real, calls = d.look, []

        def look():
            calls.append(1)
            if len(calls) == 1:
                raise DriverError("no hierarchy")
            return real()
        monkeypatch.setattr(d, "look", look)
    elif lost == "broken way":
        d.app["screens"]["ABOUT"]["back"] = "ABOUT"
    out = go({"expect": "SETTINGS-DISPLAY"})
    assert (out.status, out.start, go.launches) == ("passed", "restart", ["launchApp"]), out.message


def test_still_lost_after_the_restart_names_the_screen(go):
    f = go.root / "map" / "edges.yaml"
    edges = [e for e in yaml.safe_load(f.read_text())["edges"] if e["to"] != "SETTINGS-SEARCH"]
    f.write_text(yaml.safe_dump({"edges": edges}))
    out = go({"expect": "SETTINGS-SEARCH"})
    assert out.status == "failed" and go.launches == ["launchApp"]
    assert "expected screen SETTINGS-SEARCH, on SETTINGS-HOME" in out.message
    out = go({"expect": "SETTINGS-SEARCH"}, heal=True)  # explore still finds the way and proposes it
    assert go.store.proposal(go.store.failure(out.failure)["proposal"])["change"]["kind"] == "new-edge"


def test_a_crash_on_the_way_fails_the_journey_even_after_the_restart(go):
    go({"expect": "SETTINGS-ABOUT"})
    go.d.app["screens"]["ABOUT"]["back"] = "CRASH"
    out = go({"expect": "SETTINGS-DISPLAY"})
    assert (out.status, out.start) == ("failed", "restart") and "crashed" in out.message


@pytest.mark.parametrize("start,launches,said", [
    ("restart", ["launchApp"], "restart"), ({"launch": True}, ["launchApp"], "restart"),
    ("clean", [LAUNCHES[1]], "clean"), ({"clear_state": True}, [LAUNCHES[1]], "clean"),
    ({"launch": False}, [], "none"), ("auto", [], "current"), ({"clear_state": False}, ["launchApp"], "restart"), ({}, ["launchApp"], "restart")])
def test_restart_and_clean_only_when_asked(go, start, launches, said):
    go({"expect": "SETTINGS-HOME"})
    out = go({"expect": "SETTINGS-HOME"}, start=start)
    assert (out.status, go.launches, out.start) == ("passed", launches, said)


def test_a_first_step_that_names_no_screen_restarts(go):
    go({"expect": "SETTINGS-HOME"})
    out = go({"see": "Search settings"}, {"goto": "SETTINGS-ABOUT"})
    assert (out.status, out.start, go.launches) == ("passed", "restart", ["launchApp"])


def test_after_a_hook_the_app_restarts_to_read_what_it_changed(go):
    out = go({"expect": "SETTINGS-HOME"}, after=["note"])
    assert out.status == "passed"
    out = go({"expect": "SETTINGS-HOME"}, same_run=go.runner)
    assert (out.status, out.start) == ("passed", "restart")
    assert go({"expect": "SETTINGS-HOME"}, same_run=go.runner).start == "current"


@pytest.mark.parametrize("start", ["", "start: auto\n"])
def test_a_flow_only_journey_keeps_the_start_of_its_file(tmp_path, start):
    f = tmp_path / "j.yaml"
    f.write_text(f"name: j\n{start}steps:\n  - flow: x.yaml\n")
    ((j,), errors) = load_journeys(f)
    assert errors == [] and not j.launch and not j.auto


@pytest.mark.parametrize("bad", ["fresh", "false", "[auto]", "''"])
def test_a_wrong_start_is_an_error(tmp_path, bad):
    f = tmp_path / "j.yaml"
    f.write_text(f"name: j\nstart: {bad}\nsteps:\n  - see: Hi\n")
    assert "start is auto, restart or clean" in load_journeys(f)[1][0]


@pytest.mark.parametrize("device,skips", [
    ("same", True), ("other build", False), ("split", False), ("absent", False), ("no sha256sum", False),
    ("two sums", False)])
def test_install_skips_only_the_very_same_build(pack_dir, tmp_path, capsys, device, skips):
    (pack_dir / "app.apk").write_bytes(b"new build")
    sha = hashlib.sha256(b"old" if device == "other build" else b"new build").hexdigest()
    path = {"absent": "exit 1", "split": "echo package:/d/base.apk; echo package:/d/split.apk"}.get(
        device, "echo 'package:/d/a b/base.apk'")
    hashed = "exit 127" if device == "no sha256sum" else f"echo '{sha}  /d/a b/base.apk'"
    if device == "two sums":
        hashed += "; echo more"
    adb = pack_dir / "adb"  # never the real one on PATH
    adb.write_text(f"""#!/bin/sh
echo "$*" >> calls
case "$*" in
  "-s emu-1 shell pm path com.android.settings") {path};;
  "-s emu-1 shell sha256sum '/d/a b/base.apk'") {hashed};;
esac
""")
    adb.chmod(0o755)
    f = pack_dir / "pack.yaml"
    f.write_text(f.read_text() + "install:\n  - [./adb, -s, '{serial}', install, -r, app.apk]\n"
                                 "  - [./adb, -s, '{serial}', shell, echo, ready]\n")
    assert main(["--pack", str(pack_dir), "--state", str(tmp_path / "s"), "install", "--serial", "emu-1"]) == 0
    calls = (pack_dir / "calls").read_text().splitlines()
    assert ("-s emu-1 install -r app.apk" not in calls) is skips
    assert calls[-1] == "-s emu-1 shell echo ready"  # the other steps always run
    assert ("skipped: app.apk is already on emu-1" in capsys.readouterr().out) is skips


def _edges(go, change):
    f = go.root / "map" / "edges.yaml"
    f.write_text(yaml.safe_dump({"edges": change(yaml.safe_load(f.read_text())["edges"])}))


@pytest.mark.parametrize("heal", [False, True])
@pytest.mark.parametrize("act", ["launch", {"launch": {"clear_state": True}}, "stop"])
def test_the_walk_to_the_first_screen_never_launches_stops_or_clears(go, act, heal):
    go({"expect": "SETTINGS-HOME"})
    _edges(go, lambda es: [{**e, "do": [act, *e["do"]]} if e["to"] == "SETTINGS-SEARCH" else e for e in es])
    out = go({"expect": "SETTINGS-SEARCH"}, heal=heal)
    assert out.status == "failed" and "expected screen SETTINGS-SEARCH, on SETTINGS-HOME" in out.message
    assert go.launches[0] == "launchApp" and LAUNCHES[1] not in go.launches


def test_another_app_that_looks_like_the_first_screen_fails(go):
    go.d.app["screens"]["HOME"]["package"] = "com.other"
    for goal in ("SETTINGS-HOME", "SETTINGS-ABOUT"):
        out = go({"expect": goal})
        assert out.status == "failed" and "com.other is on screen, not com.android.settings" in out.message
        assert not [c for c in go.d.log if isinstance(c, dict) and "tapOn" in c]


def test_a_broken_way_after_the_restart_names_both_screens(go):
    go.d.app["screens"]["HOME"]["elements"] = [e for e in go.d.app["screens"]["HOME"]["elements"]
                                               if not e["text"].startswith("About")]
    out = go({"expect": "SETTINGS-ABOUT"})
    assert "on SETTINGS-HOME after a restart, on the way to SETTINGS-ABOUT: Element not found" in out.message


def test_a_launch_step_after_the_hook_is_enough_and_a_failed_launch_is_not(go, monkeypatch):
    go({"hook": "note"}, {"do": ["launch"]}, {"expect": "SETTINGS-HOME"}, start={"launch": False})
    assert go({"expect": "SETTINGS-HOME"}, same_run=go.runner).start == "current"
    go({"expect": "SETTINGS-HOME"}, after=["note"], same_run=go.runner)
    from journeys.drivers.base import CommandResult
    with monkeypatch.context() as m:
        m.setattr(go.d, "do", lambda cmds: CommandResult(False, "no"))
        assert go({"expect": "SETTINGS-HOME"}, start="restart", same_run=go.runner).status == "failed"
    assert go({"expect": "SETTINGS-HOME"}, same_run=go.runner).start == "restart"


def test_a_stop_before_the_start_is_decided_says_none_and_a_secret_never_changes_the_word(go, monkeypatch):
    from journeys.results import mask, set_secrets
    monkeypatch.setattr(go.d, "foreground_app", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        go({"expect": "SETTINGS-HOME"})
    assert go.store.run(go.runner.run.id)["journeys"][0]["start"] == "none"
    set_secrets(["start"])
    try:
        assert mask({"start": "restart"}) == {"start": "restart"} and "start" not in mask({"start": "my start"})["start"]
    finally:
        set_secrets([])


def test_sync_sees_a_changed_start_and_keeps_old_hashes(tmp_path):
    from journeys.sync import journey_hash

    def load(start):
        f = tmp_path / "j.yaml"
        f.write_text(f"name: j\nstart: {start}\nsteps:\n  - see: Hi\n")
        return journey_hash(load_journeys(f)[0][0])
    assert load("restart") == load("{launch: true, clear_state: false}") != load("auto")


def test_export_says_that_auto_is_lost(go, capsys):
    go({"expect": "SETTINGS-HOME"})
    for start, said in (("auto", True), ("restart", False)):
        go({"expect": "SETTINGS-HOME"}, start=start)
        capsys.readouterr()
        assert main(["--pack", str(go.root), "export", "maestro", "j"]) == 0
        assert ("start: auto walks to SETTINGS-HOME" in capsys.readouterr().err) is said


@pytest.mark.parametrize("step", [
    "[./adb, -s, '{serial}', shell, touch, install, app.apk]", "[./adb, -s, '{serial}', install, --user, '10', -r, app.apk]"])
def test_install_never_probes_for_a_step_that_is_not_a_plain_install(pack_dir, tmp_path, step):
    (pack_dir / "app.apk").write_bytes(b"x")
    (pack_dir / "adb").write_text('#!/bin/sh\necho "$*" >> calls\n')
    (pack_dir / "adb").chmod(0o755)
    f = pack_dir / "pack.yaml"
    f.write_text(f.read_text() + f"install:\n  - {step}\n")
    assert main(["--pack", str(pack_dir), "--state", str(tmp_path / "s"), "install", "--serial", "emu-1"]) == 0
    assert len((pack_dir / "calls").read_text().splitlines()) == 1


def _to_other(go, screen="ABOUT", package="com.other"):
    go.d.app["screens"][screen]["package"] = package


@pytest.mark.parametrize("heal", [False, True])
def test_no_command_of_an_edge_runs_in_another_app(go, heal):
    _to_other(go)  # the tap on About opens another app; the text after it must not be typed there
    _edges(go, lambda es: [{**e, "do": [*e["do"], {"type": "private"}]} if e["to"] == "SETTINGS-ABOUT" else e for e in es])
    for steps, start in (([{"expect": "SETTINGS-ABOUT"}], "auto"),
                         ([{"expect": "SETTINGS-HOME"}, {"expect": "SETTINGS-ABOUT"}], "restart")):
        out = go(*steps, start=start, heal=heal)
        assert out.status == "failed" and {"inputText": "private"} not in go.d.log
        assert out.changes == []


def test_healing_does_not_pass_on_another_apps_screen(go):
    _to_other(go)
    out = go({"expect": "SETTINGS-HOME"}, {"expect": "SETTINGS-ABOUT"}, heal=True)
    assert out.status == "failed" and out.changes == [] and "com.other is on screen" in out.message


@pytest.mark.parametrize("front", [None, DriverError("gone"), "com.google.android.permissioncontroller"])
def test_the_walk_needs_to_know_that_the_app_is_in_front(go, monkeypatch, front):
    def fg():
        if isinstance(front, Exception):
            raise front
        return front
    monkeypatch.setattr(go.d, "foreground_app", fg)
    out = go({"expect": "SETTINGS-ABOUT"})
    assert out.status == "failed" and "on screen" in out.message
    assert not [c for c in go.d.log if isinstance(c, dict)]  # no tap, no scroll
    assert go({"expect": "SETTINGS-HOME"}).status == "passed"  # nothing to walk: the launch was enough


def test_explore_never_taps_in_another_app(go):
    _to_other(go, "HOME")
    out = go({"expect": "SETTINGS-ABOUT"}, heal=True)
    assert out.status == "failed" and not [c for c in go.d.log if isinstance(c, dict) and "tapOn" in c]


def test_a_promoted_detour_changes_the_edge_that_ran(go):
    from journeys.heal import PromoteError, promote
    _edges(go, lambda es: [{"from": "SETTINGS-HOME", "to": "SETTINGS-DISPLAY", "do": ["launch"]}, *es,
                           {"from": "SETTINGS-ABOUT", "to": "SETTINGS-SEARCH", "do": [{"tap": "Find"}]},
                           {"from": "SETTINGS-SEARCH", "to": "SETTINGS-DISPLAY", "do": [{"tap": "Show"}]}])
    s = go.d.app["screens"]
    next(e for e in s["HOME"]["elements"] if e["text"].startswith("Display"))["to"] = "SEARCH"
    s["SEARCH"]["elements"].append({"kind": "Button", "text": "Show", "to": "DISPLAY"})
    out = go({"expect": "SETTINGS-DISPLAY"}, heal=True)
    assert out.status == "passed" and len(out.changes) == 1, out.message
    f = go.root / "map" / "edges.yaml"
    promote(Pack.load(go.root), go.store, out.changes[0])
    edges = [e for e in yaml.safe_load(f.read_text())["edges"] if e["from"] == "SETTINGS-HOME"]
    assert [e["to"] for e in edges if e["do"] == ["launch"]] == ["SETTINGS-DISPLAY"]
    assert [e["to"] for e in edges if e["do"][-1] == {"tap": "/Display.*/"}] == ["SETTINGS-SEARCH"]
    twin = {"from": "SETTINGS-HOME", "to": "SETTINGS-ABOUT", "do": ["back"]}
    _edges(go, lambda es: [*es, twin, twin])
    pid = go.store.add_proposal({"summary": "s", "run": "r", "journey": "j", "change": {
        "kind": "edge-to", "src": "SETTINGS-HOME", "old": "SETTINGS-ABOUT", "new": "SETTINGS-SEARCH"}})
    with pytest.raises(PromoteError, match="3 such edges"):
        promote(Pack.load(go.root), go.store, pid)


def test_a_failed_command_after_the_launch_does_not_undo_the_start(go):
    go({"hook": "note"}, {"do": ["launch", {"tap": "Missing"}]}, start={"launch": False})
    assert go({"expect": "SETTINGS-HOME"}, same_run=go.runner).start == "current"


def test_a_lost_driver_on_the_way_keeps_the_screens_in_the_message(go, monkeypatch):
    real = go.d.do

    def do(cmds):
        if cmds != ["launchApp"]:
            raise DriverError("hierarchy unavailable")
        return real(cmds)
    monkeypatch.setattr(go.d, "do", do)
    out = go({"expect": "SETTINGS-ABOUT"})
    assert "on SETTINGS-HOME after a restart, on the way to SETTINGS-ABOUT: hierarchy unavailable" in out.message


def test_a_synced_flow_and_the_live_panel_tell_the_start(go):
    from journeys.live import panel
    from journeys.results import read_json
    from journeys.sync import render
    go({"expect": "SETTINGS-HOME"})
    assert ["Start", "restart"] in panel(read_json(go.store.root / "live.json", {}))["rows"]
    pack = Pack.load(go.root)
    assert "# note: j.yaml:" in render(pack, pack.journeys["j"])
