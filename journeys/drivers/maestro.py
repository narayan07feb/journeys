"""The Maestro driver, for teams that use Maestro: each step runs as a one-off flow through its CLI
(a JVM start per call).

`do` writes the commands as a one-off flow and runs `maestro test`; `look` reads `maestro hierarchy`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml


from ..actions import ActionError, dump, escape, keep_scripts
from ..regex_parity import JAVA, check
from ..results import mask
from .adb import AdbDriver
from .base import CommandResult, DriverError, Element, Screen, id_tail, kind_of


def parse_hierarchy(data: dict) -> Screen:
    """Flatten Maestro's hierarchy tree into the elements a user can see or act on, in order."""
    out: list[Element] = []

    def walk(node: dict) -> None:
        a = node.get("attributes") or {}
        text = a.get("text") or a.get("accessibilityText") or a.get("hintText") or ""
        rid = a.get("resource-id") or ""  # the whole id, so a package in a selector or map rule counts
        clickable = a.get("clickable") == "true"
        if text or id_tail(rid) or clickable:  # an id with an empty name ("group/") is no id
            state = tuple(s for s in ("checked", "selected", "focused") if a.get(s) == "true")
            if a.get("enabled") == "false":
                state += ("disabled",)
            kind = kind_of(a.get("class", ""), clickable, text)
            out.append(Element(f"@{len(out) + 1}", kind, text, rid, state))
        for ch in node.get("children") or []:
            walk(ch)

    walk(data)
    return Screen(out, header=f"{len(out)} elements")


# Maestro compiles text and id selectors with IGNORE_CASE, DOT_MATCHES_ALL and MULTILINE (Orchestra.kt
# REGEX_OPTIONS, maestro cli-2.12.1). This inline flag turns all three off again, so Maestro matches a
# selector exactly as the other drivers do: case-sensitive, `.` not across a line break, ^ and $ at the ends.
SAME = "(?-ims)"


def _java(rx: str) -> str:
    check(rx, JAVA)  # refuses a pattern Java reads differently
    return SAME + rx


def _maestro_id(want: str) -> str:
    """An id as plain text, so Maestro matches it as id_matches does. Maestro reads an id as a pattern and
    matches it against the whole resource-id and against the part after its last "/" (Filters.idMatches,
    maestro cli-2.12.1). So a bare name goes alone (any package's view with that name), and pkg:id/name goes
    whole (only that resource-id: the part after the last "/" never holds ":id/")."""
    pkg, sep, name = want.rpartition(":id/")
    if not name or "/" in name or "/" in pkg or (sep and not pkg):
        raise ActionError(f"id {want!r}: Maestro can match only name or pkg:id/name, each part not empty and "
                          "with no /")
    if "${" in want:
        raise ActionError(f"id {want!r}: Maestro would read the variable's value as a pattern; write the id "
                          "in the journey, or set it in the flow by hand")
    return SAME + escape(want)


def _maestro_sel(sel):
    """The drivers' selector -> Maestro's (text is a whole-text regex in both; SAME keeps the case)."""
    out = {"text": sel} if isinstance(sel, str) else dict(sel)
    return {k: _java(v) if k == "text" and isinstance(v, str) else _maestro_id(v) if k == "id" and isinstance(v, str)
            else v for k, v in out.items()}


def to_maestro(cmd):
    """One command in the drivers' shared form -> Maestro flow syntax."""
    if isinstance(cmd, str):
        return cmd
    (name, arg), = cmd.items()
    if name == "pressKey" and arg == "Search":
        raise ActionError("press search: Maestro has no Search key (its KeyCode list); use another driver, "
                          "or type and press enter")
    if name in ("tapOn", "assertVisible", "assertNotVisible"):
        sel = _maestro_sel(arg)
        return {name: sel["text"] if isinstance(arg, str) else sel}
    if name == "scrollUntilVisible":
        opts = arg if isinstance(arg, dict) and "element" in arg else {"element": arg}
        return {name: {"element": _maestro_sel(opts["element"]), "direction": opts.get("direction", "DOWN")}}
    return cmd


def flow_text(app: str, commands: list) -> str:
    """The one-off flow `do` runs. Maestro runs ${...} as JavaScript (Env.evaluateScripts), so each one keeps a
    \\ in front and Maestro types or matches it as written. The export (formats/maestro.py) leaves ${NAME} as is:
    there it is a Maestro variable the team sets with -e."""
    return f"appId: {app}\n---\n" + dump(keep_scripts([to_maestro(c) for c in commands]))


# A flow step's fill value: a whole number or a point "x,y" in pixels, written in the journey (never ${...}). These are
# the two shapes Maestro reads while it parses a flow, before -e values are known.
FILL = r"\d+|\d+, ?\d+"
# Where a fill goes: a line whose whole value is ${NAME} (`start: ${FROM}`, `- count: ${N}  # note`).
FILL_AT = re.compile(r"^([ \t]*(?:- +)?[\w.-]+: +)\$\{(\w+)\}((?:[ \t]+#.*)?[ \t]*)$", re.M)


def fill_unsure(text: str, names) -> list[str]:
    """The names whose FILL_AT lines are not exactly the lines where YAML reads a plain ${NAME} value: one sits in a
    script, in quoted or block text, or the file does not parse. Fill writes none of those, so no script or text changes."""
    if not names:
        return []
    if any(c in text for c in "\x85\u2028\u2029"):  # YAML breaks lines there too: line numbers would not agree
        return sorted(names)
    want, at, seen, done = {f"${{{n}}}": n for n in names}, {}, {}, set()
    for m in FILL_AT.finditer(text):
        if m[2] in names:
            at.setdefault(m[2], set()).add(text.count("\n", 0, m.start()))

    def walk(node) -> None:
        if id(node) in done:  # an alias: its node is read once, so no loop and no blow-up
            return
        done.add(id(node))
        if isinstance(node, yaml.ScalarNode) and node.style is None and node.value in want:
            seen.setdefault(want[node.value], set()).add(node.start_mark.line)
        for ch in node.value if isinstance(node, (yaml.SequenceNode, yaml.MappingNode)) else ():
            for n in ch if isinstance(ch, tuple) else (ch,):
                walk(n)

    try:
        docs = list(yaml.compose_all(text, Loader=yaml.SafeLoader))  # all kept alive: done holds ids, never reused
        for doc in docs:
            if doc is not None:
                walk(doc)
    except (yaml.YAMLError, RecursionError):
        return sorted(names)
    return sorted(n for n in names if at.get(n) != seen.get(n))


def filled(path: Path, fill: dict[str, str]) -> Path:
    """A copy of the flow with fill written in at FILL_AT lines, next to the file so its runFlow and runScript paths
    still work. Hidden (sync skips dot files), only for this user, and the caller deletes it."""
    if bad := [k for k, v in fill.items() if not re.fullmatch(FILL, v)]:
        raise DriverError(f"flow fill {', '.join(bad)}: a whole number or a point x,y in pixels, nothing else")
    try:
        if unsure := fill_unsure(text := path.read_text(encoding="utf-8"), set(fill)):
            raise DriverError(f"flow {path.name}: fill {', '.join(unsure)}: not only plain `key: ${{NAME}}` lines")
        text = FILL_AT.sub(lambda m: m[1] + fill[m[2]] + m[3] if m[2] in fill else m[0], text)
        fd, name = tempfile.mkstemp(prefix=f".{path.stem}.journeys-", suffix=path.suffix, dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
        except BaseException:  # a stop while writing too: no copy stays
            Path(name).unlink(missing_ok=True)
            raise
    except OSError as e:
        raise DriverError(f"flow {path.name}: cannot write its filled copy next to it ({e.strerror})") from None
    return Path(name)


class MaestroDriver(AdbDriver):
    def __init__(self, binary: str | None = None, timeout_s: int = 180):
        self.bin = binary or shutil.which("maestro")
        if not self.bin:
            raise DriverError("maestro not found on PATH")
        self.timeout, self.serial, self.app = timeout_s, None, ""

    def _run(self, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess:
        dev = ["--device", self.serial] if self.serial else []
        try:
            return subprocess.run([self.bin, *dev, *args], capture_output=True, text=True,
                                  timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired as e:  # its own text holds the whole command, -e values too
            raise DriverError(f"maestro {args[0]}: no result in {e.timeout:g} s") from None
        except OSError as e:
            raise DriverError(f"maestro {args[0]}: {e}") from None

    def start(self, app_id: str, serial: str | None = None) -> None:
        self.app, self.serial = app_id, serial

    def look(self) -> Screen:
        p = self._run("hierarchy")
        m = re.search(r"\{.*\}", p.stdout, re.S)  # skip any banner lines before the JSON
        if p.returncode != 0 or not m:
            raise DriverError(f"maestro hierarchy failed: {(p.stderr or p.stdout).strip()[-300:]}")
        try:
            return parse_hierarchy(json.loads(m.group(0)))
        except (ValueError, AttributeError, TypeError, KeyError) as e:
            raise DriverError(f"maestro hierarchy: unreadable output ({e})") from None

    def do(self, commands: list) -> CommandResult:
        flow = flow_text(self.app, commands)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(flow)
        try:
            return self._result(self._run("test", f.name))
        finally:
            Path(f.name).unlink(missing_ok=True)

    def run_flow(self, path: Path, env: dict[str, str], timeout_s: int, fill: dict[str, str] | None = None) -> CommandResult:
        """The file runs where it is: its runFlow and runScript paths start at its own folder. fill values are written
        into a copy of it first (see filled); env values reach Maestro with -e."""
        given = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        run = path
        try:  # filled inside it: a stop right after the copy is made still removes it
            run = filled(path, fill) if fill else path
            return self._result(self._run("test", *given, str(run), timeout=timeout_s), [*env.values(), *(fill or {}).values()])
        finally:
            if run != path:
                run.unlink(missing_ok=True)

    @staticmethod
    def _result(p: subprocess.CompletedProcess, hide=()) -> CommandResult:
        out = mask((p.stdout + p.stderr).strip())  # first: a short value hidden inside a secret would split it
        for v in sorted((v for v in hide if len(v) >= 3), key=len, reverse=True):
            out = out.replace(v, "•••")  # before the cut, which could leave half a value
        return CommandResult(p.returncode == 0, out[-500:] if p.returncode else "")

    def stop(self) -> None:
        pass
