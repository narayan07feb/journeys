"""What the stored runs say: the last result of every journey, and one run as a JUnit file for CI."""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET

from .drivers import DEVICE_DRIVERS, SIMULATORS
from .results import Store, build_text, mask
from .tracker import _journeys, _t

DONE = ("passed", "failed", "unverified")
_SHA = re.compile("[0-9a-fA-F]{64}")
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")  # XML 1.0 has no form for these


def _runs(store: Store, pack: str) -> list[dict]:
    """The pack's runs, oldest first: packs may share a state folder."""
    return [r for r in store.runs() if r.get("pack") == pack]


def coverage(pack: str, names, store: Store) -> list[dict]:
    """One row per journey of the pack, with its last finished result; a journey that never ran has none. A
    simulator's result has its own column: it never shows as the journey's last result."""
    last, sim = {}, {}
    for r in _runs(store, pack):
        into = sim if r.get("driver") in SIMULATORS else last
        for j in _journeys(r):
            when, name = _t(j.get("ended")) or _t(r.get("started")), j.get("name")  # runs on two devices overlap
            if j.get("status") in DONE and isinstance(name, str) and when >= into.get(name, {"time": 0})["time"]:
                into[name] = {"result": j["status"], "build": _xml(build_text(mask(j.get("build")))), "time": when}
    return [{"journey": n, **last.get(n, {"result": "never run", "build": "", "time": 0.0}),
             "simulator": sim[n]["result"] if n in sim else "-"} for n in sorted(names)]


def proven(pack: str, names, store: Store, not_covered: list | None) -> dict:
    """How much is proven: journeys whose last result on the newest build a team driver ran (never the fake one) is
    passed. A build counts only by its SHA-256, so "covered" never means only "written". `not_covered`: the features
    the pack lists as having no journey; None when it lists none, and then no share of the features is told.
    shortcut: one journey counts as one feature, and a journey edited after its pass still counts; when the results
    keep a hash of each journey, drop passes from before its last change."""
    seen, untimed = [], []
    for r in _runs(store, pack):
        if r.get("driver") not in DEVICE_DRIVERS:
            continue
        for j in _journeys(r):
            b, name = j.get("build"), j.get("name")
            if j.get("status") not in DONE or not isinstance(name, str):
                continue
            sha = b.get("sha256") if isinstance(b, dict) else None
            sha = sha.lower() if isinstance(sha, str) and _SHA.fullmatch(sha) else None  # no sha: no build to prove
            when = _t(j.get("ended")) or _t(r.get("started"))
            (seen if when else untimed).append((when, sha, name, j["status"], b))
    newest = max(seen, key=lambda x: x[0], default=(0.0, None, None, None, None))
    sha = newest[1]
    # A pass proves the newest build only when it is later than every result on any other build: an old build that
    # comes back (a second phone) must not bring its old passes back. An untimed result may be the newest of all.
    other = max((w for w, h, *_ in seen if h != sha), default=0.0)
    last = {}
    for w, h, name, status, _ in sorted(seen, key=lambda x: x[0]):
        if h == sha:
            last[name] = (w, status)
    blocked = {name for _, h, name, *_ in untimed}
    passed = 0 if not sha or any(h != sha for _, h, *_ in untimed) else sum(
        n not in blocked and last.get(n, (0, ""))[1] == "passed" and last[n][0] > other for n in names)
    text = " ".join(_xml(build_text(mask(newest[4]))).split())  # one line: a name must not print a line of its own
    return {"passed": passed, "journeys": len(names), "not_covered": None if not_covered is None else len(not_covered),
            "build": " ".join(x for x in (text, "" if sha or not seen else "with no sha") if x)}


def proven_line(c: dict) -> str:
    on = f"on build {c['build']}" if c["build"] else "on no device build yet"
    if c["not_covered"] is None:
        return (f"proven: {c['passed']} of {c['journeys']} journeys passed on a device {on}; the share of all features "
                f"is unknown: pack.yaml has no valid not_covered list")
    total = c["journeys"] + c["not_covered"]
    pct = f" ({100 * c['passed'] // total} %)" if total else ""
    return (f"proven: {c['passed']} of {total} features{pct} passed on a device {on}; "
            f"{c['journeys']} have a journey, {c['not_covered']} none (not_covered)")


def coverage_table(rows: list[dict]) -> str:
    cells = [("JOURNEY", "LAST RESULT", "BUILD", "SIMULATOR", "DATE")] + [
        (r["journey"], r["result"], r["build"] or "-", r.get("simulator", "-"),
         time.strftime("%Y-%m-%d %H:%M", time.localtime(r["time"])) if r["time"] else "-") for r in rows]
    wide = [max(len(c[i]) for c in cells) for i in range(4)]
    return "\n".join("  ".join([*(c[i].ljust(wide[i]) for i in range(4)), c[4]]) for c in cells)


def last_run(pack: str, store: Store) -> dict | None:
    """The newest run of journeys, also one that was killed: an older pass must not hide it. A tap-all is not one
    (it has a dka field; a journey may have its name)."""
    return next((r for r in reversed(_runs(store, pack)) if not (r.get("target") == "tap-all" and {"dka", "tap_all"} & set(r))), None)


def junit(run: dict, store: Store) -> tuple[bytes, dict[str, int]]:
    """The run as JUnit XML, and its counts. Only `passed` is a pass: failed is a failure, and unverified or never
    finished an error."""
    run = mask(run)  # a value may have become a secret since the run was written
    suite = ET.Element("testsuite", name=_xml(run.get("pack") or "journeys"))
    count = {"tests": 0, "failures": 0, "errors": 0}

    def case(name, status, message="", log="", ms=0.0, out="") -> None:
        c = ET.SubElement(suite, "testcase", classname=suite.get("name"), name=_xml(name), time=f"{ms / 1000:.3f}")
        count["tests"] += 1
        if status != "passed":
            tag = "failure" if status == "failed" else "error"
            count[f"{tag}s"] += 1
            message = (mask(message) if isinstance(message, str) else "") or f"{status}: it did not finish"
            ET.SubElement(c, tag, message=_xml(message)).text = _xml(f"{message}\n{log}" if log else message)
        if out:
            ET.SubElement(c, "system-out").text = _xml(out)

    for j in _journeys(run):
        steps = j.get("steps") if isinstance(j.get("steps"), list) else []
        log = mask(store.failure(j["failure"]) or {}).get("log") if j.get("failure") else ""
        case(j.get("name"), j.get("status"), j.get("message"), log, sum(_t(s.get("ms")) for s in steps if isinstance(s, dict)),
             f"start: {j.get('start') or 'unknown'}\nbuild: {build_text(j.get('build')) or 'unknown'}")
    for h in run.get("hooks") if isinstance(run.get("hooks"), list) else []:
        if isinstance(h, dict) and h.get("status") != "passed":
            case(f"set {h.get('phase')}: hook {mask(h.get('hook'), plain=False)}", h.get("status"), h.get("message"))
    if run.get("status") != "passed" and not count["failures"] + count["errors"]:  # stopped between journeys
        case("run", run.get("status"), run.get("error"))
    for k, v in count.items():
        suite.set(k, str(v))
    if start := _t(run.get("started")):
        suite.set("timestamp", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(start)))
        suite.set("time", f"{max(_t(run.get('ended')) - start, 0):.3f}")
    root = ET.Element("testsuites")
    root.append(suite)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), count


def _xml(v) -> str:
    return _NOT_XML.sub("�", str(v))
