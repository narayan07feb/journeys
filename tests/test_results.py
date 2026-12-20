"""Which build a result is about, the table of last results, and a run as JUnit XML."""
import xml.etree.ElementTree as ET

import pytest

from journeys.cli import main
from journeys.drivers.base import DriverError
from journeys.drivers.fake import FakeDriver
from journeys.pack import Pack
from journeys.report import coverage, junit, last_run
from journeys.results import Store, mask, set_secrets
from journeys.runner import Runner
from phone_sim import Phone, hooked

APP = {"app": "com.example.app", "start": "HOME", "screens": {"HOME": {"elements": [{"text": "Hi"}]}}}
SHA = "ab" * 32
FAKE = {"version_name": "fake", "version_code": None, "sha256": None}


@pytest.fixture(autouse=True)
def no_secrets():
    yield
    set_secrets([])


@pytest.mark.parametrize("kind", ["speedrun", "maestro", "appium"])
def test_every_real_driver_reads_the_installed_build(tmp_path, kind):
    phone = Phone(APP)
    d = hooked(kind, phone, tmp_path)
    d.start("com.example.app", "emulator-5554")
    whole = {"version_name": "1.2 beta", "version_code": 34, "sha256": SHA}
    assert d.build() == whole  # not com.example.app.other's, nor the factory version's
    phone.apks = ["/data/app/x y/base.apk"]
    phone.package = phone.package.replace("\n", "\r\n")  # an old adb
    assert d.build() == whole
    phone.apks.append("/data/app/x y/split_config.en.apk")
    assert d.build() == {**whole, "sha256": None}
    phone.apks, phone.package = [], "Unable to find package: com.example.app\n"
    assert d.build() == {"version_name": None, "version_code": None, "sha256": None}


def _cli(pack_dir, tmp_path, *args):
    return main(["--pack", str(pack_dir), "--state", str(tmp_path / "s"), *args])


def test_a_run_then_its_table_and_junit_file(pack_dir, tmp_path, capsys):
    out = tmp_path / "junit.xml"
    assert _cli(pack_dir, tmp_path, "results", "--junit", str(out)) == 2 and not out.exists()  # no run yet
    name = sorted(Pack.load(pack_dir).journeys)[0]
    _cli(pack_dir, tmp_path, "run", name, "--driver", "fake")
    assert "[build: fake]" in capsys.readouterr().out
    (run,) = Store(tmp_path / "s").runs()
    assert run["journeys"][0]["build"] == FAKE
    assert _cli(pack_dir, tmp_path, "results") == 0
    table = capsys.readouterr().out.splitlines()
    assert table[0].split() == ["JOURNEY", "LAST", "RESULT", "BUILD", "DATE"]
    assert len(table) == 1 + len(Pack.load(pack_dir).journeys) and any("never run" in ln for ln in table)
    (row,) = [ln for ln in table if ln.startswith(f"{name} ")]
    assert run["journeys"][0]["status"] in row and "fake" in row
    assert _cli(pack_dir, tmp_path, "results", "--junit", str(out)) == 0
    (case,) = ET.parse(out).getroot().iter("testcase")
    assert case.get("name") == name and "build: fake" in case.findtext("system-out")


def test_a_build_that_cannot_be_read_never_fails_the_journey(pack_dir, tmp_path, monkeypatch):
    def gone(self):
        raise DriverError("no link")
    monkeypatch.setattr(FakeDriver, "build", gone)
    pack, store = Pack.load(pack_dir), Store(tmp_path / "s")
    d = FakeDriver.from_file(pack_dir / "fake" / "app.yaml")
    j = next(iter(pack.journeys.values()))
    (out,) = Runner(pack, d, store, store.new_run(), variables={}, sleep=lambda s: None).run_all([j])
    assert out.build is None and out.status == "passed"


def test_a_secret_never_breaks_the_sha_and_never_hides_in_its_field():
    set_secrets(["abab"])
    assert mask({"build": {"version_name": "abab", "sha256": SHA}}) == {"build": {"version_name": "•••", "sha256": SHA}}
    assert mask({"sha256": "my abab"}) == {"sha256": "my •••"}


def _run(store, *journeys, **data):
    run = store.new_run(pack="p", target=data.pop("target", "all"))
    run.data.update({"status": "passed", "journeys": list(journeys), "ended": run.data["started"] + 2, **data})
    run.save()
    return run.data


def test_the_table_shows_the_last_finished_result(tmp_path):
    store = Store(tmp_path)
    new = {"version_name": "2.0", "version_code": 7, "sha256": SHA}
    _run(store, {"name": "a", "status": "passed"}, {"name": "b", "status": "passed"}, started=1000)
    _run(store, {"name": "a", "status": "unverified", "build": new}, {"name": "gone", "status": "passed"}, started=2000)
    _run(store, {"name": "a", "status": "running"}, "odd", started=3000)
    assert coverage(["c", "b", "a"], store) == [
        {"journey": "a", "result": "unverified", "build": "2.0 (7) abababababab", "time": 2000.0},
        {"journey": "b", "result": "passed", "build": "", "time": 1000.0},  # a run from before builds were kept
        {"journey": "c", "result": "never run", "build": "", "time": 0.0}]


def _junit(store, run):
    xml, count = junit(run, store)
    suite = ET.fromstring(xml).find("testsuite")
    assert {k: int(suite.get(k)) for k in count} == count
    return count, {c.get("name"): [(e.tag, e.get("message"), e.text) for e in c if e.tag != "system-out"] for c in suite}


def test_junit_tells_failed_unverified_and_passed_apart(tmp_path):
    store = Store(tmp_path)
    fid = store.add_failure({"log": "FATAL \x1b[31m<main>"})
    count, cases = _junit(store, _run(
        store, {"name": "ok", "status": "passed", "steps": [{"ms": 1500}]},
        {"name": "bad", "status": "failed", "message": "boom \x00", "failure": fid},
        {"name": "unsure", "status": "unverified", "message": "no log"}, {"name": "cut", "status": "running"}, status="failed"))
    assert count == {"tests": 4, "failures": 1, "errors": 2} and cases["ok"] == []
    assert cases["bad"] == [("failure", "boom �", "boom �\nFATAL �[31m<main>")]
    assert cases["unsure"][0][:2] == ("error", "no log") and cases["cut"][0][0] == "error"


def test_junit_is_never_green_for_a_run_that_did_not_pass(tmp_path):
    store = Store(tmp_path)
    hooks = [{"phase": "before", "hook": "seed", "status": "failed", "message": "exit 1"}]
    assert _junit(store, _run(store, status="failed", hooks=hooks))[1] == {
        "set before: hook seed": [("failure", "exit 1", "exit 1")]}
    killed = _run(store, {"name": "a", "status": "passed"}, status="running")
    assert _junit(store, killed)[0] == {"tests": 2, "failures": 0, "errors": 1}
    _run(store, target="tap-all")
    assert last_run(store)["id"] == killed["id"]  # the newest one, also when it never finished
