"""What the stored runs say: the last result of every journey, and one run as a JUnit file for CI."""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET

from .results import Store, build_text, mask
from .tracker import _journeys, _t

DONE = ("passed", "failed", "unverified")
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")  # XML 1.0 has no form for these


def _runs(store: Store, pack: str) -> list[dict]:
    """The pack's runs, oldest first: packs may share a state folder."""
    return [r for r in store.runs() if r.get("pack") == pack]


def coverage(pack: str, names, store: Store) -> list[dict]:
    """One row per journey of the pack, with its last finished result; a journey that never ran has none."""
    last = {}
    for r in _runs(store, pack):
        for j in _journeys(r):
            when, name = _t(j.get("ended")) or _t(r.get("started")), j.get("name")  # runs on two devices overlap
            if j.get("status") in DONE and isinstance(name, str) and when >= last.get(name, {"time": 0})["time"]:
                last[name] = {"result": j["status"], "build": _xml(build_text(mask(j.get("build")))), "time": when}
    return [{"journey": n, **last.get(n, {"result": "never run", "build": "", "time": 0.0})} for n in sorted(names)]


def coverage_table(rows: list[dict]) -> str:
    cells = [("JOURNEY", "LAST RESULT", "BUILD", "DATE")] + [
        (r["journey"], r["result"], r["build"] or "-",
         time.strftime("%Y-%m-%d %H:%M", time.localtime(r["time"])) if r["time"] else "-") for r in rows]
    wide = [max(len(c[i]) for c in cells) for i in range(3)]
    return "\n".join("  ".join([*(c[i].ljust(wide[i]) for i in range(3)), c[3]]) for c in cells)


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
