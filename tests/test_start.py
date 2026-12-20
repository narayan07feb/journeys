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
    ({"launch": False}, [], "none"), ("auto", [], "current"), ({"clear_state": False}, [], "current")])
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
    ("same", True), ("other build", False), ("split", False), ("absent", False), ("no sha256sum", False)])
def test_install_skips_only_the_very_same_build(pack_dir, tmp_path, capsys, device, skips):
    (pack_dir / "app.apk").write_bytes(b"new build")
    sha = hashlib.sha256(b"old" if device == "other build" else b"new build").hexdigest()
    path = {"absent": "exit 1", "split": "echo package:/d/base.apk; echo package:/d/split.apk"}.get(
        device, "echo 'package:/d/a b/base.apk'")
    hashed = "exit 127" if device == "no sha256sum" else f"echo '{sha}  /d/a b/base.apk'"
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
