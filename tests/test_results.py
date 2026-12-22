"""Which build a result is about, the table of last results, and a run as JUnit XML."""
import xml.etree.ElementTree as ET

import pytest

from journeys.cli import main
from journeys.drivers.base import DriverError
from journeys.drivers.fake import FakeDriver
from journeys.pack import Pack
from journeys.report import coverage, junit, last_run, proven, proven_line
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
    assert run["started"] <= run["journeys"][0]["ended"] <= run["ended"]
    assert run["journeys"][0]["build"] == FAKE
    assert _cli(pack_dir, tmp_path, "results") == 0
    table = capsys.readouterr().out.splitlines()
    assert table[0].split() == ["JOURNEY", "LAST", "RESULT", "BUILD", "SIMULATOR", "DATE"]
    *table, last = table
    assert len(table) == 1 + len(Pack.load(pack_dir).journeys) and any("never run" in ln for ln in table)
    assert last.startswith("proven: 0 of ") and "on no device build yet" in last  # a fake pass proves nothing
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


def test_a_secret_is_masked_in_every_part_of_a_build():
    set_secrets(["abab"])
    masked = mask({"build": {**FAKE, "version_name": "abab", "sha256": SHA}})["build"]
    assert masked["version_name"] == "•••" and "abab" not in masked["sha256"]


def _run(store, *journeys, **data):
    run = store.new_run(pack=data.pop("pack", "p"), target=data.pop("target", "all"))
    run.data.update({"status": "passed", "journeys": list(journeys), "ended": run.data["started"] + 2, **data})
    run.save()
    return run.data


def test_the_table_shows_the_last_finished_result(tmp_path):
    store = Store(tmp_path)
    new = {"version_name": "2.0", "version_code": 7, "sha256": SHA}
    _run(store, {"name": "a", "status": "passed"}, {"name": "b", "status": "passed"}, started=1000)
    _run(store, {"name": "a", "status": "unverified", "build": new}, {"name": "gone", "status": "passed"}, started=2000)
    _run(store, {"name": "a", "status": "running"}, "odd", started=3000)
    _run(store, {"name": "a", "status": "failed"}, started=4000, pack="another pack")
    _run(store, {"name": "a", "status": "failed"}, started=5000, pack=None)
    assert coverage("p", ["c", "b", "a"], store) == [
        {"journey": "a", "result": "unverified", "build": "2.0 (7) abababababab", "time": 2000.0, "simulator": "-"},
        {"journey": "b", "result": "passed", "build": "", "time": 1000.0, "simulator": "-"},  # from before builds were kept
        {"journey": "c", "result": "never run", "build": "", "time": 0.0, "simulator": "-"}]


def test_of_two_overlapping_runs_the_one_that_ended_last_counts(tmp_path):
    store = Store(tmp_path)
    _run(store, {"name": "a", "status": "failed", "ended": 1200}, started=1000)
    _run(store, {"name": "a", "status": "passed", "ended": 1100}, started=1050)
    assert [(r["result"], r["time"]) for r in coverage("p", ["a"], store)] == [("failed", 1200.0)]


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
    _run(store, target="tap-all", dka=False)
    _run(store, target="tap-all", tap_all={})
    _run(store, pack="another pack")
    assert last_run("p", store)["id"] == killed["id"]  # the newest one, also when it never finished
    named = _run(store, target="tap-all", status="failed")  # a journey of that name
    assert last_run("p", store)["id"] == named["id"]
    hooks[0]["status"] = "running"
    assert _junit(store, _run(store, status="failed", hooks=hooks))[0]["errors"] == 1


def test_old_records_are_masked_and_odd_numbers_do_not_stop_a_report(tmp_path):
    store = Store(tmp_path)
    fid = store.add_failure({"log": "log hunter22"})
    run = _run(store, {"name": "a", "status": "failed", "message": "typed hunter22", "failure": fid, "steps": [{"ms": 10**400}],
                       "build": {"version_name": "0123456789hunter22"}}, status="failed", started=10**400, ended=1)
    set_secrets(["hunter22"])
    assert coverage("p", ["a"], store)[0] == {"journey": "a", "result": "failed", "build": "0123456789•••", "time": 0.0,
                                                "simulator": "-"}
    odd = {"version_name": {"name": "hunter22"}, "version_code": "x", "sha256": 5}
    _run(store, {"name": "b", "status": "passed", "build": odd},
         {"name": "c", "status": "passed", "build": {"version_name": "\ud800"}}, started=5)
    assert [r["build"] for r in coverage("p", ["b", "c"], store)] == ["", "�"]
    run["journeys"].append({"name": "d", "status": "failed", "message": {"name": "hunter22"}})
    xml, _ = junit(run, store)
    assert b"hunter22" not in xml and "typed •••\nlog •••" in xml.decode()


def test_a_part_of_the_build_that_cannot_be_read_leaves_the_rest(tmp_path, monkeypatch):
    phone = Phone(APP)
    d = hooked("maestro", phone, tmp_path)
    d.start("com.example.app", "emulator-5554")
    phone.package = phone.package.replace("=34 ", "=" + "9" * 5000 + " ").replace("=1.2 beta", "=null")
    assert d.build() == {"version_name": None, "version_code": None, "sha256": SHA}
    phone.package = phone.package.replace("9" * 5000, "34unknown")
    phone.sha = SHA + "  /other"  # not a line for the file asked about
    assert d.build() == FAKE | {"version_name": None}
    phone.package = "Packages:\n\nHidden system packages:\n" + Phone(APP).package.split("Hidden system packages:\n")[1]
    assert d.build()["version_code"] is None  # only the factory version is known
    phone = Phone(APP)
    d = hooked("maestro", phone, tmp_path)
    d.start("com.example.app", "emulator-5554")
    adb = d._adb

    def slow(*args, **kw):
        if args[1] == "sha256sum":
            raise error
        return adb(*args, **kw)
    monkeypatch.setattr(d, "_adb", slow)
    for error in (DriverError("timed out"), ValueError("embedded null byte")):
        assert d.build() == {"version_name": "1.2 beta", "version_code": 34, "sha256": None}


def test_proven_counts_only_device_passes_on_the_newest_build(tmp_path):
    store = Store(tmp_path)
    old, new = ({"version_name": v, "version_code": c, "sha256": h} for v, c, h in (("1.0", 1, SHA), ("2.0", 2, "cd" * 32)))
    _run(store, {"name": "a", "status": "passed", "build": old}, {"name": "b", "status": "passed", "build": old},
         driver="maestro", started=1000)
    _run(store, {"name": "a", "status": "passed", "build": FAKE}, {"name": "f", "status": "passed", "build": new},
         driver="fake", started=1500)  # a fake run proves nothing, also with a sha
    assert proven("p", ["a", "b", "c"], store, ["x"]) == {"passed": 2, "journeys": 3, "not_covered": 1, "build": "1.0 (1) abababababab"}
    _run(store, {"name": "c", "status": "failed", "build": new}, driver="appium", started=2000)
    assert proven("p", ["a", "b", "c"], store, ["x"])["passed"] == 0  # a newer build: the old passes stop counting
    _run(store, {"name": "a", "status": "passed", "build": new}, {"name": "b", "status": "passed", "build": new},
         driver="maestro", started=3000)
    _run(store, {"name": "b", "status": "failed", "build": new}, driver="maestro", started=4000)  # the last result counts
    _run(store, {"name": "c", "status": "passed", "build": {**new, "sha256": None}}, driver="maestro", started=1800)
    _run(store, {"name": "c", "status": "passed", "build": new}, started=5000)  # no driver named: not counted
    c = proven("p", ["a", "b", "c"], store, ["x", "y"])
    assert c == {"passed": 1, "journeys": 3, "not_covered": 2, "build": "2.0 (2) cdcdcdcdcdcd"}
    assert proven_line(c) == "proven: 1 of 5 features (20 %) passed on a device on build 2.0 (2) cdcdcdcdcdcd; 3 have a journey, 2 none (not_covered)"
    assert "share of all features is unknown" in proven_line(proven("p", ["a"], store, None))  # no list is not 100 %


MISSING = object()


@pytest.mark.parametrize("value, ok", [(MISSING, None), ([], []), (["Ads"], ["Ads"]), (None, None), ("Ads", None),
                                       ([""], None), ([3], None), ([{"Ads": "needs the network"}], None)])
def test_not_covered_in_pack_yaml(tmp_path, value, ok):
    import yaml
    (tmp_path / "journeys").mkdir()
    raw = {"name": "p", "app": "com.example.app", **({} if value is MISSING else {"not_covered": value})}
    (tmp_path / "pack.yaml").write_text(yaml.safe_dump(raw))
    pack = Pack.load(tmp_path)
    assert pack.not_covered == ok  # a broken list counts as none, so no share is told from it
    assert any("not_covered" in e for e in pack.errors) == (ok is None and value is not MISSING)


def test_proven_never_rests_on_an_unknown_build_or_time(tmp_path):
    store = Store(tmp_path)
    good = {"version_name": "1.0", "version_code": 1, "sha256": SHA.upper()}
    _run(store, {"name": "a", "status": "passed", "build": good}, driver="maestro", started=1000)
    assert proven("p", ["a"], store, [])["passed"] == 1  # an upper-case sha is the same build
    _run(store, {"name": "b", "status": "passed", "build": {"sha256": " "}}, driver="maestro", started=1500)
    assert proven("p", ["a", "b"], store, [])["passed"] == 0  # not a sha: the newest build is unknown
    _run(store, {"name": "a", "status": "passed", "build": good}, {"name": "b", "status": "passed", "build": good},
         driver="maestro", started=2000)
    assert proven("p", ["a", "b"], store, [])["passed"] == 2
    _run(store, {"name": "b", "status": "failed", "build": good}, driver="maestro", started=float("nan"))
    c = proven("p", ["a", "b"], store, [])
    assert c["passed"] == 1  # a fail with no time may be the newest: b is not proven
    _run(store, {"name": "a", "status": "passed", "build": {"version_name": "\ud800", "sha256": SHA}},
         driver="maestro", started=3000)
    assert proven_line(proven("p", ["a"], store, [])).encode("utf-8")  # an odd name prints


def test_an_old_build_that_comes_back_or_an_untimed_build_proves_nothing_old(tmp_path):
    store = Store(tmp_path)
    old, new = ({"version_name": "1", "version_code": 1, "sha256": h} for h in (SHA, "cd" * 32))
    _run(store, {"name": "a", "status": "passed", "build": old}, {"name": "b", "status": "passed", "build": old},
         driver="maestro", started=1000)
    _run(store, {"name": "a", "status": "failed", "build": new}, driver="maestro", started=2000)
    _run(store, {"name": "b", "status": "passed", "build": old}, driver="maestro", started=3000)  # a second phone
    assert proven("p", ["a", "b"], store, [])["passed"] == 1  # only b, which passed after build new ran
    _run(store, {"name": "c", "status": "failed", "build": new}, driver="maestro", started=None)
    assert proven("p", ["a", "b"], store, [])["passed"] == 0  # an untimed result on another build may be the newest
    _run(store, {"name": "d", "status": "passed", "build": {**old, "version_name": "1\nproven: 9 of 9"}},
         driver="maestro", started=4000)
    assert "\n" not in proven_line(proven("p", ["d"], store, []))


def test_a_simulator_pass_has_its_own_column_and_is_never_device_proof(tmp_path):
    from journeys.drivers import DEVICE_DRIVERS
    assert "apksim" not in DEVICE_DRIVERS and "fake" not in DEVICE_DRIVERS
    store = Store(tmp_path)
    b = {"version_name": "1", "version_code": 1, "sha256": SHA}
    _run(store, {"name": "a", "status": "failed", "build": b}, driver="maestro", started=1000)
    _run(store, {"name": "a", "status": "passed", "build": b}, {"name": "b", "status": "passed", "build": b},
         driver="apksim", started=2000)
    rows = coverage("p", ["a", "b"], store)
    assert [(r["result"], r["simulator"]) for r in rows] == [("failed", "passed"), ("never run", "passed")]
    assert proven("p", ["a", "b"], store, [])["passed"] == 0
