"""A pretend phone for driver tests: answers adb, speedrun, maestro and appium calls from one FakeDriver app,
so every driver can run the same contract tests without a device."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

import yaml

from journeys.drivers.base import text_matches
from journeys.drivers.fake import FakeDriver

ROW = 100  # each element is a full-width row, ROW px high, in screen order


def _done(out: bytes | str = b"", rc: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, out.encode() if isinstance(out, str) else out, b"")


_SR_ESCAPE = re.compile(r'\\(?:[0btnfre"\\ /]|x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8})')


def speedrun_refuses(flow: str) -> str:
    """What real Speedrun's YAML reader (host/yaml.odin) does not read as PyYAML does, so the sim refuses
    it too: a line break other than \\n, a blank line (it ends a quoted text), an escape it does not know, and
    @<digit> (`speedrun do` swaps it for a look ref before reading; the sim refuses it even in quotes), anchors,
    aliases, tags and duplicate keys; and a ${...} Speedrun would run as JavaScript."""
    if re.search(r"@\d", flow):
        return "No element @N: refs come from speedrun look"
    if any(c in flow for c in "\r\x85\u2028\u2029"):
        return "a line break Speedrun does not read"
    if any(not ln.strip() for ln in flow.rstrip("\n").split("\n")):
        return "a blank line ends a quoted text in Speedrun"
    try:
        if any(isinstance(e, yaml.AliasEvent) or getattr(e, "anchor", None) or getattr(e, "tag", None)
               for e in yaml.parse(flow)):
            return "YAML anchors, aliases and tags are not supported"
        nodes = [yaml.compose(flow)]
    except yaml.YAMLError as e:
        return f"Speedrun cannot read this YAML: {e}"
    while nodes:
        n = nodes.pop()
        if isinstance(n, yaml.ScalarNode):
            if n.style == '"' and "\\" in _SR_ESCAPE.sub("", flow[n.start_mark.index:n.end_mark.index]):
                return "unsupported escape"
        elif isinstance(n, yaml.SequenceNode):
            nodes += n.value
        elif n is not None:
            keys = [k.value for k, _ in n.value]
            if len(keys) != len(set(keys)):
                return "duplicate key"
            nodes += [x for kv in n.value for x in kv]
    try:
        speedrun_reads(yaml.safe_load(flow))
    except _RunsScript as e:
        return f"{e.args[0]!r}: Speedrun would run its ${{...}} as JavaScript (or drop a blank one)"
    return ""


class _RunsScript(Exception):
    pass


def _script_at(s: str, start: int):
    rest = s[start:].split("$", 1)[0]  # up to the last } before the next $
    return rest[:rest.rfind("}")] if "}" in rest else None


def _sr_eval(s: str) -> str:
    """Speedrun's eval (host/runner.odin): ${script} runs as JavaScript (the sim raises _RunsScript), then
    \\${...} loses its backslash."""
    for j in (m.start() for m in re.finditer(r"\$\{", s)):
        if _script_at(s, j + 2) is not None and s[j - 1:j] != "\\":
            raise _RunsScript(s)
    out, i = [], 0
    while (j := s.find("\\${", i)) >= 0:
        script = _script_at(s, j + 3)
        end = j + 1 if script is None else j + 4 + len(script)
        out.append(s[i:end] if script is None else s[i:j] + s[j + 1:end])
        i = end
    return "".join(out) + s[i:]


def speedrun_reads(x, log_line: bool = True):
    """Each text as Speedrun's commands see it after eval; its log line ("text", id: id) is evaluated too.
    Maestro's Env.evaluateScripts runs the same rule on each field, and never on a description (log_line=False)."""
    if isinstance(x, str):
        return _sr_eval(x)
    if isinstance(x, list):
        return [speedrun_reads(v, log_line) for v in x]
    if isinstance(x, dict):
        if log_line and isinstance(x.get("text"), str) and isinstance(x.get("id"), str):
            _sr_eval(f'"{x["text"]}", id: {x["id"]}')
        return {k: speedrun_reads(v, log_line) for k, v in x.items()}
    return x


class Phone:
    def __init__(self, app: dict, busy: str = "", ps_works: bool = True, page: int | None = None):
        self.app = FakeDriver(app)
        self.pkg = app["app"]
        self.busy = busy          # a process name `ps` shows, e.g. dev.mobile.maestro
        self.ps_works = ps_works
        self.shell_log: list[str] = []
        self.typed: list[str] = []
        self.page, self.offset = page, 0   # page: rows on screen at once (None: all); a swipe moves one row
        self.focus: str | None = None      # a window other than the app's, e.g. a dialog
        self.keyboard = False
        self.settings: dict[str, str] = {}
        self.events = [f"{time.time() - 60:.3f}  1000  1200 I am_proc_start: [0,122,10001,com.other,,]"]
        self.crashes_seen = 0
        self.apks, self.sha = ["/data/app/x/base.apk"], "ab" * 32
        self.package = (f"Packages:\n  Package [{self.pkg}.other] (1a):\n    versionCode=9 minSdk=23\n    versionName=9.9\n"
                        f"  Package [{self.pkg}] (2b):\n    userId=10001\n    versionCode=34 minSdk=23 targetSdk=35\n"
                        f"    versionName=1.2 beta\n\nHidden system packages:\n  Package [{self.pkg}] (3c):\n"
                        f"    versionCode=1 minSdk=23\n    versionName=0.1\n")

    # what the phone shows
    def _elements(self):
        els = self.app.look().elements
        return els if self.page is None else els[self.offset:self.offset + self.page]

    # adb
    def adb(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        if args[:2] == ("exec-out", "screencap"):
            return _done(b"\x89PNG fake")
        if args[0] == "logcat" and "events" in args:
            for _ in range(self.app.crashes - self.crashes_seen):
                self.events.append(f"{time.time():.3f}  1000  1200 I am_crash: [123,0,{self.pkg},0,java.lang.Error,x,A.java,1]")
            self.crashes_seen = self.app.crashes
            return _done("--------- beginning of events\n" + "\n".join(self.events) + "\n")
        if args[0] == "logcat":
            return _done(self.app.crash_log())
        if args[0] != "shell":
            return _done(b"", 1)
        cmd = " ".join(args[1:])
        self.shell_log.append(cmd)
        if cmd == "date +%s.%N":
            return _done(f"{time.time():.9f}\n")
        if cmd == "ps -A -o NAME" and not self.ps_works:
            return _done(b"", 1)
        if cmd == "ps -A -o NAME":
            return _done("NAME\ninit\nsystem_server\ncom.android.systemui\n" + self.busy)
        if cmd.startswith("pidof "):
            return _done(b"123\n" if self.app.alive else b"", 0 if self.app.alive else 1)
        if cmd == "dumpsys window":
            fg = self.app.foreground_app()
            if self.focus == "null":  # nothing focused for a moment; the app task is behind
                return _done(f"  mCurrentFocus=null\n  mFocusedApp=ActivityRecord{{12 u0 {fg}/.Main t5}}\n")
            return _done(f"  mCurrentFocus=Window{{1a u0 {self.focus or f'{fg}/{fg}.Main'}}}\n")
        if cmd == f"dumpsys package {self.pkg}":
            return _done(self.package)
        if cmd == f"pm path {self.pkg}":
            return _done("".join(f"package:{p}\n" for p in self.apks))
        if cmd.startswith("sha256sum "):
            return _done(f"{self.sha}  {shlex.split(cmd)[1]}\n")
        if cmd.startswith("getprop"):
            return _done(b"")
        if cmd == "wm size":
            return _done("Physical size: 1080x2400\n")
        if cmd.startswith("cmd package resolve-activity"):
            return _done(f"priority=0\n{self.pkg}/.Main\n")
        if cmd.startswith("am start"):
            self.app.do(["launchApp"])
            return _done("Status: ok\n")
        if cmd.startswith("am force-stop"):
            self.app.do(["stopApp"])
            return _done()
        if cmd.startswith("input tap"):
            x, y = map(int, cmd.split()[2:4])
            self.app.do([{"tapOn": f"@{self.offset + y // ROW + 1}"}])
            self.offset = 0
            return _done()
        if cmd.startswith("input keyevent"):
            if cmd.split()[2] == "4":
                self.app.do(["back"])
            elif cmd.split()[2] == "3":
                self.app.do([{"pressKey": "Home"}])
            return _done()
        if cmd.startswith("input text"):
            self.typed.append(cmd[len("input text "):])
            return _done()
        if cmd.startswith("input swipe") and self.page is None:
            return _done()  # everything is on screen: nothing moves
        if cmd.startswith("input swipe"):
            y1, y2 = int(cmd.split()[3]), int(cmd.split()[5])
            last = max(len(self.app.look().elements) - (self.page or 0), 0)
            self.offset = min(self.offset + 1, last) if y1 > y2 else max(self.offset - 1, 0)
            return _done()
        if cmd == "dumpsys input_method":
            return _done(f"  mInputShown={str(self.keyboard).lower()}\n")
        if cmd.startswith("settings get global "):
            return _done(self.settings.get(cmd.split()[3], "null") + "\n")
        if cmd.startswith("settings put global "):
            self.settings[cmd.split()[3]] = cmd.split()[4]
            return _done()
        if cmd.startswith("pm clear"):
            return _done()
        return _done(f"unknown: {cmd}", 1)

    # speedrun's session CLI
    def speedrun(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        if args[0] == "session":
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "look":
            n = Counter(e.id for e in self.app.look().elements if e.id)  # the whole screen, not one page
            els = [replace(e, id=e.id if n[e.id] == 1 else "") for e in self._elements()]  # session.odin:777
            # :778-780: a Text with no label and no id that names it (an Android ":id/" id does not) gets no line
            els = [e for e in els if e.text or e.kind != "Text" or (e.id and ":id/" not in e.id)]
            lines = [f"android 1080x2400, {len(els)} elements"] + [e.line() for e in els]
            return subprocess.CompletedProcess(args, 0, "\n".join(lines) + "\n", "")
        if args[0] == "do":
            if refused := speedrun_refuses(stdin):
                return subprocess.CompletedProcess(args, 1, "", f"FAILED\n  {refused}")
            res = self.app.do(speedrun_reads(yaml.safe_load(stdin)))
            return subprocess.CompletedProcess(args, 0 if res.ok else 1, "" if res.ok else f"FAILED\n  {res.message}", "")
        raise AssertionError(args)

    # maestro's CLI
    def maestro(self, *args: str) -> subprocess.CompletedProcess:
        if args[0] == "hierarchy":
            kids = [{"attributes": {"text": e.text, "resource-id": e.id,
                                    "class": "android.widget.EditText" if e.kind == "Field" else f"android.widget.{e.kind}",
                                    "clickable": str(e.kind == "Button").lower()}} for e in self._elements()]
            return subprocess.CompletedProcess(args, 0, json.dumps({"attributes": {}, "children": kids}), "")
        if args[0] == "test":
            flow = Path(args[1]).read_text().split("---\n", 1)[1]
            res = self.app.do([])
            try:
                cmds = speedrun_reads(yaml.safe_load(flow), log_line=False)
            except _RunsScript as e:
                why = f"{e.args[0]!r}: Maestro would run its ${{...}} as JavaScript (or drop a blank one)"
                return subprocess.CompletedProcess(args, 1, "", why)
            for c in cmds:  # one at a time: an id resolves on the screen its command sees
                res = self.app.do([_as_maestro_matches(c, self.app.look().elements)])
                if not res.ok:
                    break
            return subprocess.CompletedProcess(args, 0 if res.ok else 1, "", "" if res.ok else res.message)
        raise AssertionError(args)


def _as_maestro_matches(cmd, elements=()):
    """Maestro matches text and ids with IGNORE_CASE, DOT_MATCHES_ALL and MULTILINE (Orchestra.kt, cli-2.12.1)
    unless the pattern turns them off with a leading (?-ims), as java.util.regex allows. Python's re has
    no global "off" group, so: with the prefix, drop it (plain matching); without, add (?ims).
    A selector with an id is resolved here as Maestro does: the id pattern matches the whole resource-id or
    the part after its last "/" (Filters.idMatches), one that does not compile is escaped (toRegexSafe), then
    the text and the index pick among those views; the result is the "@N" of the view (or of none). Python's re
    decides what compiles, so this models only the escaped ids the maestro driver writes, not every Java form."""
    def one(v):
        return v[len("(?-ims)"):] if v.startswith("(?-ims)") else f"(?ims:{v})"

    def compiled(v):
        try:
            return re.compile(one(v))
        except re.error:
            return re.compile(re.escape(v))

    def sel(a):
        if isinstance(a, str):
            return one(a)
        a = {k: one(v) if k == "text" and isinstance(v, str) else v for k, v in a.items()}
        if not isinstance(a.get("id"), str):
            return a
        rx = compiled(a["id"])
        hits = [i for i, e in enumerate(elements) if e.id and (rx.fullmatch(e.id) or rx.fullmatch(e.id.rsplit("/", 1)[-1]))
                and ("text" not in a or text_matches(a["text"], e.text))]
        k = int(a.get("index", 0))
        return f"@{hits[k] + 1}" if k < len(hits) else "@0"  # "@0" names no view

    if not isinstance(cmd, dict) or len(cmd) != 1:
        return cmd
    (name, arg), = cmd.items()
    if name in ("tapOn", "assertVisible", "assertNotVisible"):
        return {name: sel(arg)}
    if name == "scrollUntilVisible" and isinstance(arg, dict):
        return {name: {**arg, "element": sel(arg["element"])}}
    return cmd


def _appium(self, method: str, path: str, body: dict | None = None) -> dict:
    """The phone as an Appium (UiAutomator2) server would answer W3C WebDriver calls."""
    from xml.sax.saxutils import quoteattr
    body = body or {}
    if method == "POST" and path == "/session":
        return {"value": {"sessionId": "s1", "capabilities": {}}}
    assert path.startswith("/session/s1"), path
    path = path[len("/session/s1"):]
    if method == "DELETE" and path == "":
        return {"value": None}
    if path == "/source":
        rows = []
        for i, e in enumerate(self._elements()):
            cls = "android.widget.EditText" if e.kind == "Field" else f"android.widget.{e.kind}"
            rows.append(f"<{cls} class={quoteattr(cls)} text={quoteattr(e.text)} resource-id={quoteattr(e.id)} "
                        f"clickable=\"{str(e.kind == 'Button').lower()}\" enabled=\"true\" "
                        f"bounds=\"[0,{i * ROW}][1080,{(i + 1) * ROW}]\"/>")
        return {"value": "<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation=\"0\">" + "".join(rows) + "</hierarchy>"}
    if path == "/window/rect":
        return {"value": {"x": 0, "y": 0, "width": 1080, "height": 2400}}
    if path == "/screenshot":
        import base64
        return {"value": base64.b64encode(b"\x89PNG fake").decode()}
    if path == "/actions":
        acts = body["actions"][0]["actions"]
        pts = [(a["x"], a["y"]) for a in acts if a["type"] == "pointerMove"]
        if len(pts) == 1:
            els = self._elements()
            row = pts[0][1] // ROW
            self.field = 0 <= row < len(els) and els[row].kind == "Field"  # a tapped field takes the focus
            return {"value": self.adb("shell", "input", "tap", str(pts[0][0]), str(pts[0][1])) and None}
        (x1, y1), (x2, y2) = pts[0], pts[-1]
        self.adb("shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2))
        return {"value": None}
    if path == "/back":
        self.app.do(["back"])
        return {"value": None}
    if path == "/execute/sync":
        script, args = body["script"], (body.get("args") or [{}])[0]
        if script == "mobile: activateApp":  # like Appium: a running app only comes to the front
            if self.app.alive:
                self.app.home = False
            else:
                self.app.do(["launchApp"])
        elif script == "mobile: terminateApp":
            self.app.do(["stopApp"])
        elif script == "mobile: pressKey":
            self.adb("shell", "input", "keyevent", str(args["keycode"]))
        elif script == "mobile: hideKeyboard":
            self.keyboard = False
        elif script == "mobile: clearApp":
            self.shell_log.append(f"pm clear {args['appId']}")  # what Appium's clearApp does on the device
        else:
            raise AssertionError(script)
        return {"value": None}
    if path == "/element/active":  # like Appium: nothing focused is a 404 "no such element"
        if not getattr(self, "field", False):
            from journeys.drivers.appium import AppiumError
            raise AppiumError("appium GET /session/s1/element/active: 404 no such element: no focused element",
                              "no such element")
        return {"value": {"element-6066-11e4-a52e-4f735466cecf": "e1"}}
    if path == "/element/e1/value":
        self.typed.append(body["text"])
        return {"value": None}
    if path == "/appium/device/hide_keyboard":
        self.keyboard = False
        return {"value": None}
    raise AssertionError((method, path))


Phone.appium = _appium


def hooked(kind: str, phone: Phone, tmp: Path):
    """A real driver of the given kind, wired to the pretend phone."""
    if kind == "fake":
        return phone.app
    if kind == "speedrun":
        from journeys.drivers.speedrun import SpeedrunDriver
        d = SpeedrunDriver("/bin/true", tmp / "srhome", allow_changes="any")
        d._sr = phone.speedrun
    elif kind == "appium":
        from journeys.drivers.appium import AppiumDriver
        d = AppiumDriver(allow_changes="any", wait_s=0, scroll_s=0.5)
        d._http = phone.appium
    elif kind == "maestro":
        from journeys.drivers.maestro import MaestroDriver
        d = MaestroDriver("/bin/true")
        d._run = phone.maestro
    else:
        raise ValueError(kind)
    d._adb = phone.adb
    return d


def ids(elements) -> list[str]:
    return [re.sub(r".*[:/]", "", e.id) for e in elements]
