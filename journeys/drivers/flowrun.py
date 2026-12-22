"""Runs a team's Maestro flow file as it is, on a screen that is not Maestro's: the apksim simulator on this computer.

Strict: a command, or an option key of a command, that is not implemented here is UNSUPPORTED, both in the check of
the whole file before the first command runs and if it is reached anyway. UNSUPPORTED is a failed flow, never a pass.
Text in `${...}` is JavaScript, as in Maestro: it runs in node, in a fresh context with no require, process or file
access and no code from strings, and the env values reach node on stdin, never on its command line. Node's vm is not a
security boundary against hostile code: the flows are the team's own, as with Maestro itself.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import yaml


LOOKUP_S, OPTIONAL_S = 17.0, 7.0  # Maestro's waits for an element (A35)
POLL_S = 0.5

# Each command: the option keys implemented. A selector map's own keys are in SELECTOR.
SELECTOR = {"text", "id", "index", "checked", "enabled", "below", "above", "containsChild"}
KEYS = {
    "launchApp": {"appId", "stopApp", "clearState", "arguments"},
    "stopApp": {"appId"},
    "extendedWaitUntil": {"visible", "notVisible", "timeout", "optional"},
    "assertVisible": SELECTOR | {"optional"},
    "assertNotVisible": SELECTOR | {"optional"},
    "tapOn": SELECTOR | {"point", "optional", "retryTapIfNoChange", "repeat"},
    "longPressOn": SELECTOR | {"point", "optional"},
    "scrollUntilVisible": {"element", "direction", "timeout", "optional"},
    "swipe": {"start", "end", "direction", "duration"},
    "inputText": {"text"},
    "hideKeyboard": set(),
    "back": set(),
    "pressKey": set(),
    "repeat": {"times", "while", "commands"},
    "runFlow": {"file", "when", "commands", "env"},
    "takeScreenshot": {"path"},
    "copyTextFrom": SELECTOR,
    "evalScript": set(),
    "assertTrue": {"condition"},
    "waitForAnimationToEnd": {"timeout"},
}
CONDITION = {"visible", "notVisible", "true", "platform"}
KEY_NAMES = {"back", "home", "enter", "backspace", "tab", "volume up", "volume down"}
EXPR = re.compile(r"\$\{(.*?)\}", re.S)
PLAIN_NAME = re.compile(r"[A-Za-z_]\w*")
MAESTRO_RE = re.I | re.S | re.M  # Maestro matches a selector's text as a regex with these options (A35)


def text_matches(pattern: str, text: str) -> bool:
    """A Maestro selector's text: the same text, or a regex that matches the whole text, case ignored."""
    if pattern == text:
        return True
    try:
        return re.fullmatch(pattern, text, MAESTRO_RE) is not None
    except re.error:
        return pattern.lower() == text.lower()


@dataclass(frozen=True)
class Node:
    text: str = ""
    desc: str = ""
    hint: str = ""
    id: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    clickable: bool = False
    enabled: bool = True
    checked: bool | None = None  # None: the screen does not tell
    parent: int = -1  # index of the parent node in the same list, -1 for a root

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.bounds
        return (l + r) // 2, (t + b) // 2


class Screen(Protocol):
    """What the reader needs from a device. Every method raises ScreenError when the device cannot do it."""
    size: tuple[int, int]

    def nodes(self) -> list[Node]: ...
    def tap(self, x: int, y: int, long: bool = False) -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int) -> None: ...
    def type(self, text: str) -> None: ...
    def key(self, name: str) -> None: ...
    def hide_keyboard(self) -> None: ...
    def launch(self, app: str, stop: bool, clear: bool, arguments: dict) -> None: ...
    def stop(self, app: str) -> None: ...
    def shot(self, path: Path) -> None: ...


class ScreenError(Exception):
    """The device cannot do a command (an UNSUPPORTED reason when it says so)."""


class Unsupported(Exception):
    pass


class FlowFailed(Exception):
    pass


# ---------------------------------------------------------------- the check of a whole file


def _cmd(c) -> tuple[str, object]:
    if isinstance(c, str):
        return c, None
    if isinstance(c, dict) and len(c) == 1:
        return next(iter(c.items()))
    raise Unsupported(f"not a command: {c!r}")


def load(path: Path) -> tuple[dict, list]:
    """A flow file: its header (appId, env, onFlowStart, ...) and its commands."""
    docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    if len(docs) == 1 and isinstance(docs[0], list):
        return {}, docs[0]
    if len(docs) != 2 or not isinstance(docs[0], dict) or not isinstance(docs[1], list):
        raise Unsupported(f"{path.name}: not a header and a list of commands")
    return docs[0], docs[1]


def unsupported(path: Path, _seen=None) -> list[str]:
    """Every command and option in the file, its runFlow files and nested commands that this reader cannot run."""
    seen = _seen if _seen is not None else set()
    path = path.resolve()
    if path in seen:
        return []
    seen.add(path)
    try:
        head, cmds = load(path)
    except (OSError, yaml.YAMLError, Unsupported) as e:
        return [f"{path.name}: {e}"]
    out = [f"{path.name}: header {k}" for k in head if k not in ("appId", "name", "env", "tags", "onFlowStart",
                                                                   "onFlowComplete")]
    for hook in ("onFlowStart", "onFlowComplete"):
        out += _walk(path, head.get(hook) or [], seen)
    return out + _walk(path, cmds, seen)


def _walk(path: Path, cmds, seen) -> list[str]:
    out = []
    for c in cmds if isinstance(cmds, list) else [cmds]:
        try:
            name, arg = _cmd(c)
        except Unsupported as e:
            out.append(f"{path.name}: {e}")
            continue
        at = f"{path.name}: {name}"
        if name not in KEYS:
            out.append(f"{at}: command not implemented")
            continue
        if isinstance(arg, dict):
            out += [f"{at}.{k}" for k in arg if k not in KEYS[name]]
            if name in SELECTOR_COMMANDS:
                out += _bad_selector(arg, at, top=True)
            for k in ("visible", "notVisible", "element"):
                if k in arg:
                    out += _bad_selector(arg[k], f"{at}.{k}")
            for k in ("when", "while"):
                if isinstance(arg.get(k), dict):
                    out += [f"{at}.{k}.{kk}" for kk in _keys(arg[k]) if kk not in CONDITION]
                    for kk in ("visible", "notVisible"):
                        if kk in arg[k]:
                            out += _bad_selector(arg[k][kk], f"{at}.{k}.{kk}")
            if "commands" in arg:
                out += _walk(path, arg["commands"], seen)
            if isinstance(arg.get("file"), str):
                out += unsupported(path.parent / arg["file"], seen)
        elif name == "runFlow" and isinstance(arg, str):
            out += unsupported(path.parent / arg, seen)
        elif name == "pressKey" and str(arg).lower() not in KEY_NAMES:
            out.append(f"{at} {arg}: key not implemented")
    return out


SELECTOR_COMMANDS = {"assertVisible", "assertNotVisible", "tapOn", "longPressOn", "copyTextFrom"}


def _bad_selector(sel, at: str, top: bool = False) -> list[str]:
    """Selector keys this reader does not match on, at any depth (below:, above:, containsChild:)."""
    if isinstance(sel, (str, int, float)) and not isinstance(sel, bool):
        return []
    if not isinstance(sel, dict):
        return [f"{at}: a selector of type {type(sel).__name__}"]
    own = KEYS[at.rsplit(": ", 1)[-1]] if top else SELECTOR
    out = [f"{at}.{k}" for k in sel if k not in own]
    for k in ("below", "above", "containsChild"):
        if k in sel:  # present but null is a selector of no type: refused
            out += _bad_selector(sel[k], f"{at}.{k}")
    return out


def _keys(c: dict) -> list:
    """A condition's keys: YAML reads a bare `true:` key as the boolean True."""
    return ["true" if k is True else k for k in c]


# ---------------------------------------------------------------- JavaScript

_NODE_JS = r"""'use strict';
// Host side, strict: its stack frames give a flow no `this` and no function (CallSite.getThis/getFunction).
const vm = require('vm'); let s = ''; process.stdin.on('data', d => s += d).on('end', () => {
  let out;
  try {
    const q = JSON.parse(s);
    // No prototype, only text: no host object is inside. No code from strings and no wasm: Function('...'), eval and
    // x.constructor.constructor fail. Promise jobs run inside the time limit.
    const box = Object.create(null); box.__q = s;
    const ctx = vm.createContext(box, {codeGeneration: {strings: false, wasm: false}, microtaskMode: 'afterEvaluate'});
    const run = (code) => new vm.Script(code).runInContext(ctx, {timeout: 2000});
    run("'use strict'; (() => { const q = JSON.parse(__q); delete globalThis.__q; for (const k in q.env) " +
        "globalThis[k] = q.env[k]; globalThis.output = q.output; globalThis.maestro = {copiedText: q.copied}; })()");
    let r;
    try { box.__r = run(q.expr); r = run("(() => { const v = globalThis.__r; delete globalThis.__r; return JSON.stringify(" +
      "{truthy: !!v, text: v === undefined ? 'undefined' : v === null ? 'null' : typeof v === 'object' ? " +
      "JSON.stringify(v) : String(v), output: globalThis.output}); })()"); }
    catch (e) { box.__e = e; r = run("(() => { const e = globalThis.__e; delete globalThis.__e; " +
      "return JSON.stringify({error: String(e), output: globalThis.output}); })()"); }
    out = typeof r === 'string' ? r : JSON.stringify({error: 'no answer'});
  } catch (e) { out = JSON.stringify({error: 'the script could not run, or ran past its time'}); }  // reads nothing of e
  process.stdout.write(out); });
"""


JS_DEADLINE_S = 5  # the process is killed then, whatever runs: the deadline does not depend on vm's own timeout


class Js:
    """One `output` object for the whole flow, as in Maestro, and the text of the last copyTextFrom."""

    def __init__(self, env: dict[str, str], node: str | None = None):
        self.env, self.output, self.copied = dict(env), {}, ""
        self.node = node or shutil.which("node")

    def run(self, expr: str) -> tuple[str, bool]:
        """The expression's value as text and whether it is truthy; FlowFailed on an error, never an empty text."""
        if PLAIN_NAME.fullmatch(expr.strip()) and expr.strip() in self.env:
            v = self.env[expr.strip()]
            return v, bool(v)
        if not self.node:
            raise Unsupported("JavaScript in ${...} needs node, and node is not on PATH")
        q = json.dumps({"expr": expr, "env": self.env, "output": self.output, "copied": self.copied})
        try:
            p = subprocess.run([self.node, "--permission", "-e", _NODE_JS], input=q, capture_output=True, text=True,
                               timeout=JS_DEADLINE_S, env={"PATH": "/usr/bin:/bin"}, cwd=tempfile.gettempdir())
            r = json.loads(p.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            raise FlowFailed(f"JavaScript ${{{expr}}} did not run: {e}") from None
        if "error" in r:
            raise FlowFailed(f"JavaScript ${{{expr}}}: {r['error']}")
        self.output = r.get("output") if isinstance(r.get("output"), dict) else self.output
        return r["text"], r["truthy"]

    def text(self, value) -> str:
        """A flow value with each ${...} replaced by its value."""
        s = "" if value is None else str(value)
        return EXPR.sub(lambda m: self.run(m[1])[0], s)


# ---------------------------------------------------------------- running


@dataclass
class Result:
    ok: bool
    message: str = ""
    unsupported: bool = False
    steps: list[str] = field(default_factory=list)


class Flow:
    def __init__(self, screen: Screen, app: str, env: dict[str, str], timeout_s: float, shots: Path | None = None,
                 clock=time.monotonic, sleep=time.sleep, node: str | None = None, slow: float = 1.0):
        self.screen, self.app, self.shots = screen, app, shots
        self.clock, self.sleep = clock, sleep
        self.js = Js(env, node)
        self.slow = slow  # every wait times this: a simulator is slower than a phone, and its results claim no speed
        self.deadline = clock() + timeout_s * slow
        self.steps: list[str] = []

    # -- the file

    def run(self, path: Path) -> Result:
        if bad := unsupported(path):
            return Result(False, "UNSUPPORTED: " + "; ".join(bad[:8]) + (f" (+{len(bad) - 8} more)" if len(bad) > 8 else ""),
                          True)
        try:
            self._file(path, {})
            return Result(True, steps=self.steps)
        except Unsupported as e:
            return Result(False, f"UNSUPPORTED: {e}", True, self.steps)
        except (FlowFailed, ScreenError) as e:
            return Result(False, f"{self.steps[-1] if self.steps else 'start'}: {e}", False, self.steps)

    def _file(self, path: Path, env: dict) -> None:
        head, cmds = load(path)
        saved = dict(self.js.env)
        for k, v in {**(head.get("env") or {}), **env}.items():
            if k not in saved or k in env:  # a value given from outside wins over the file's default
                self.js.env[k] = self.js.text(v)
        app = head.get("appId")
        if app and app != self.app:
            raise Unsupported(f"{path.name} is for {app}, not {self.app}")
        here, self._path = self._path, path.parent  # a runFlow file is found from the file that names it
        try:
            self._all(head.get("onFlowStart") or [])
            self._all(cmds)
        finally:
            try:
                self._all(head.get("onFlowComplete") or [])
            finally:
                self.js.env, self._path = saved, here

    def _all(self, cmds: list) -> None:
        for c in cmds:
            if self.clock() > self.deadline:
                raise FlowFailed("the flow's time is up")
            self._one(c)

    # -- one command

    def _one(self, c) -> None:
        name, arg = _cmd(c)
        self.steps.append(name if arg is None else f"{name} {json.dumps(arg, ensure_ascii=False, default=str)[:80]}")
        if name not in KEYS:
            raise Unsupported(f"{name}: command not implemented")
        a = arg if isinstance(arg, dict) else {}
        if bad := [k for k in a if k not in KEYS[name]]:
            raise Unsupported(f"{name}.{bad[0]}: option not implemented")
        try:
            getattr(self, "_" + name)(arg)
        except (AttributeError, TypeError, ValueError, KeyError) as e:  # a shape this reader does not take
            raise Unsupported(f"{name} {json.dumps(arg, default=str)[:60]}: {type(e).__name__}: {e}") from None

    def _launchApp(self, arg) -> None:
        a = arg if isinstance(arg, dict) else {}
        app = self.js.text(a.get("appId") or (arg if isinstance(arg, str) else self.app))
        args = {k: (self.js.text(v) if isinstance(v, str) else v) for k, v in (a.get("arguments") or {}).items()}
        self.screen.launch(app, bool(a.get("stopApp", True)), bool(a.get("clearState", False)), args)

    def _stopApp(self, arg) -> None:
        self.screen.stop(self.js.text((arg or {}).get("appId") if isinstance(arg, dict) else arg) or self.app)

    def _extendedWaitUntil(self, a) -> None:
        if ("visible" in a) == ("notVisible" in a):
            raise Unsupported("extendedWaitUntil needs exactly one of visible and notVisible")
        t = float(self.js.text(a.get("timeout", LOOKUP_S * 1000))) / 1000 * self.slow
        ok = self._wait(a["visible"], t) if "visible" in a else self._gone(a["notVisible"], t)
        if not ok and not self._optional(a):
            raise FlowFailed(f"{'not ' if 'visible' in a else 'still '}visible after {t:.0f} s")

    def _assertVisible(self, arg) -> None:
        if not self._wait(arg, (OPTIONAL_S if self._optional(arg) else LOOKUP_S) * self.slow) and not self._optional(arg):
            raise FlowFailed("not visible")

    def _assertNotVisible(self, arg) -> None:
        if not self._gone(arg, LOOKUP_S * self.slow) and not self._optional(arg):
            raise FlowFailed("still visible")

    def _tapOn(self, arg, long: bool = False) -> None:
        a = arg if isinstance(arg, dict) else {}
        if "point" in a:
            x, y = self._point(self.js.text(a["point"]))
        else:
            n = self._find(arg, (OPTIONAL_S if self._optional(arg) else LOOKUP_S) * self.slow)
            if n is None:
                if self._optional(arg):
                    return
                raise FlowFailed("no element to tap")
            x, y = n.center
        times = int(a.get("repeat", 1))
        before = self._tree() if a.get("retryTapIfNoChange") else None
        for _ in range(times):
            self.screen.tap(x, y, long)
        if before is not None:
            self.sleep(1.0)
            if self._tree() == before:
                self.screen.tap(x, y, long)
        self.sleep(0.3)

    def _longPressOn(self, arg) -> None:
        self._tapOn(arg, long=True)

    def _scrollUntilVisible(self, a) -> None:
        t = float(self.js.text(a.get("timeout", 20000))) / 1000 * self.slow
        d = str(a.get("direction", "DOWN")).upper()
        if d not in ("UP", "DOWN", "LEFT", "RIGHT"):
            raise Unsupported(f"scrollUntilVisible direction {d}")
        w, h = self.screen.size
        # the finger moves against the direction the content scrolls to
        moves = {"DOWN": (w // 2, h * 7 // 10, w // 2, h * 3 // 10), "UP": (w // 2, h * 3 // 10, w // 2, h * 7 // 10),
                 "RIGHT": (w * 7 // 10, h // 2, w * 3 // 10, h // 2), "LEFT": (w * 3 // 10, h // 2, w * 7 // 10, h // 2)}
        end = self.clock() + t
        while True:
            if self._match(a["element"]):
                return
            if self.clock() > end:
                if self._optional(a):
                    return
                raise FlowFailed(f"not visible after scrolling {d.lower()} for {t:.0f} s")
            self.screen.swipe(*moves[d], 400)
            self.sleep(POLL_S)

    def _swipe(self, a) -> None:
        w, h = self.screen.size
        ms = int(a.get("duration", 400))
        if "direction" in a:
            d = str(a["direction"]).upper()
            moves = {"UP": (w // 2, h * 7 // 10, w // 2, h * 3 // 10), "DOWN": (w // 2, h * 3 // 10, w // 2, h * 7 // 10),
                     "LEFT": (w * 8 // 10, h // 2, w * 2 // 10, h // 2), "RIGHT": (w * 2 // 10, h // 2, w * 8 // 10, h // 2)}
            if d not in moves:
                raise Unsupported(f"swipe direction {d}")
            self.screen.swipe(*moves[d], ms)
        elif "start" in a and "end" in a:
            self.screen.swipe(*self._point(self.js.text(a["start"])), *self._point(self.js.text(a["end"])), ms)
        else:
            raise Unsupported("swipe needs direction, or start and end")
        self.sleep(0.3)

    def _inputText(self, arg) -> None:
        self.screen.type(self.js.text(arg["text"] if isinstance(arg, dict) else arg))

    def _hideKeyboard(self, _arg) -> None:
        self.screen.hide_keyboard()

    def _back(self, _arg) -> None:
        self.screen.key("back")
        self.sleep(0.3)

    def _pressKey(self, arg) -> None:
        k = str(arg).lower()
        if k not in KEY_NAMES:
            raise Unsupported(f"pressKey {arg}")
        self.screen.key(k)
        self.sleep(0.3)

    def _repeat(self, a) -> None:
        if "times" not in a and "while" not in a:
            raise Unsupported("repeat needs times or while")
        n = int(self.js.text(a["times"])) if "times" in a else None
        i = 0
        while (n is None or i < n) and ("while" not in a or self._cond(a["while"])):
            if self.clock() > self.deadline:
                raise FlowFailed("the flow's time is up")
            self._all(a.get("commands") or [])
            if not a.get("commands"):
                self.sleep(POLL_S)  # an empty loop still waits: no busy spin until the deadline
            i += 1

    def _runFlow(self, arg) -> None:
        a = {"file": arg} if isinstance(arg, str) else arg
        if "when" in a and not self._cond(a["when"]):
            self.steps.append("  (skipped: when is false)")
            return
        env = {k: self.js.text(v) for k, v in (a.get("env") or {}).items()}
        if "file" in a:
            if "commands" in a:
                raise Unsupported("runFlow with both file and commands")
            self._file(self._path / self.js.text(a["file"]), env)
        else:
            saved = dict(self.js.env)
            self.js.env.update(env)
            try:
                self._all(a.get("commands") or [])
            finally:
                self.js.env = saved

    def _takeScreenshot(self, arg) -> None:
        name = self.js.text(arg["path"] if isinstance(arg, dict) else arg)
        if self.shots is not None:
            self.screen.shot(self.shots / (Path(name).name + ".png"))

    def _copyTextFrom(self, arg) -> None:
        n = self._find(arg, LOOKUP_S * self.slow)
        if n is None:
            raise FlowFailed("no element to copy text from")
        self.js.copied = n.text or n.desc or n.hint

    def _evalScript(self, arg) -> None:
        m = EXPR.fullmatch(str(arg).strip())
        if not m:
            raise Unsupported("evalScript is only a ${...} expression here")
        self.js.run(m[1])

    def _assertTrue(self, arg) -> None:
        c = arg["condition"] if isinstance(arg, dict) else arg
        if not self._truthy(c):
            raise FlowFailed(f"false: {c}")

    def _waitForAnimationToEnd(self, a) -> None:
        end = self.clock() + float((a or {}).get("timeout", 15000)) / 1000 * self.slow
        last = self._tree()
        while self.clock() < end:
            self.sleep(POLL_S)
            now = self._tree()
            if now == last:
                return
            last = now

    # -- helpers

    _path = Path(".")

    def _truthy(self, value) -> bool:
        s = str(value).strip()
        m = EXPR.fullmatch(s)
        if m:
            return self.js.run(m[1])[1]
        if isinstance(value, bool):
            return value
        return self.js.text(s).lower() not in ("", "false", "0", "null", "undefined")

    def _cond(self, c) -> bool:
        if not isinstance(c, dict):
            raise Unsupported(f"condition {c!r}")
        c = dict(zip(_keys(c), c.values()))
        if "platform" in c and str(c["platform"]).lower() != "android":
            return False
        ok = True
        if "visible" in c:
            ok = ok and self._match(c["visible"]) is not None
        if "notVisible" in c:
            ok = ok and self._match(c["notVisible"]) is None
        if "true" in c:
            ok = ok and self._truthy(c["true"])
        return ok

    def _optional(self, arg) -> bool:
        return isinstance(arg, dict) and bool(arg.get("optional"))

    def _point(self, s: str) -> tuple[int, int]:
        parts = [p.strip() for p in s.split(",")]
        if len(parts) != 2:
            raise FlowFailed(f"point {s!r} is not x, y")
        w, h = self.screen.size
        try:
            return tuple(int(float(p[:-1]) * size / 100) if p.endswith("%") else int(p)
                         for p, size in zip(parts, (w, h)))  # type: ignore[return-value]
        except ValueError:
            raise FlowFailed(f"point {s!r} is not x, y in pixels or %") from None

    def _tree(self) -> list[Node]:
        return self.screen.nodes()

    def _wait(self, sel, t: float) -> bool:
        return self._find(sel, t) is not None

    def _gone(self, sel, t: float) -> bool:
        end = self.clock() + t
        while self._match(sel) is not None:
            if self.clock() > end:
                return False
            self.sleep(POLL_S)
        return True

    def _find(self, sel, t: float) -> Node | None:
        end = self.clock() + t
        while (n := self._match(sel)) is None:
            if self.clock() > end:
                return None
            self.sleep(POLL_S)
        return n

    def _match(self, sel) -> Node | None:
        """The node the selector names on the screen now (A35: index counts matches in tree order)."""
        nodes = self._tree()
        hits = self._all_matching(sel, nodes)
        i = int(self.js.text(sel.get("index", 0))) if isinstance(sel, dict) else 0
        return hits[i] if 0 <= i < len(hits) else None

    def _matching_at(self, sel, nodes: list[Node]) -> list[tuple[int, Node]]:
        w, h = self.screen.size
        on = [(i, n) for i, n in enumerate(nodes) if n.bounds[2] > 0 and n.bounds[3] > 0 and n.bounds[0] < w and n.bounds[1] < h
              and n.bounds[2] > n.bounds[0] and n.bounds[3] > n.bounds[1]]
        if isinstance(sel, (list, bool)) or not isinstance(sel, (str, int, float, dict)):
            raise Unsupported(f"selector of type {type(sel).__name__}")
        s = {"text": sel} if not isinstance(sel, dict) else sel
        if bad := [k for k in s if k not in SELECTOR | {"optional", "point", "retryTapIfNoChange", "repeat"}]:
            raise Unsupported(f"selector key {bad[0]}")
        if not any(k in s for k in ("text", "id", "below", "above", "containsChild", "checked", "enabled")):
            raise Unsupported(f"selector {sel!r} names nothing this reader can match")
        if any(k in s and not str(s[k]).strip() for k in ("text", "id")):
            raise Unsupported(f"selector {sel!r}: an empty text or id")
        if bad := [k for k in s if k in getattr(self.screen, "unverified", ())]:
            raise Unsupported(f"selector key {bad[0]}: this screen does not confirm it")
        out = []
        for me, n in on:
            if "text" in s and not any(text_matches(self.js.text(s["text"]), t) for t in (n.text, n.desc, n.hint) if t):
                continue
            if "id" in s and not (n.id and text_matches(self.js.text(s["id"]), n.id)):
                continue
            if "enabled" in s and n.enabled != bool(s["enabled"]):
                continue
            if "checked" in s:
                if n.checked is None:
                    raise Unsupported("checked: the screen does not tell whether an element is checked")
                if n.checked != bool(s["checked"]):
                    continue
            if "below" in s and not any(n.bounds[1] >= o.bounds[3] for o in self._all_matching(s["below"], nodes)):
                continue
            if "above" in s and not any(n.bounds[3] <= o.bounds[1] for o in self._all_matching(s["above"], nodes)):
                continue
            if "containsChild" in s:
                kids = self._matching_at(s["containsChild"], nodes)
                if not any(self._under(nodes, k, me) for k, _ in kids):
                    continue
            out.append((me, n))
        return out

    def _all_matching(self, sel, nodes: list[Node]) -> list[Node]:
        return [n for _, n in self._matching_at(sel, nodes)]

    @staticmethod
    def _under(nodes: list[Node], i: int, parent: int) -> bool:
        seen = 0
        while i >= 0 and seen <= len(nodes):
            i = nodes[i].parent
            if i == parent:
                return True
            seen += 1
        return False


def run(screen: Screen, path: Path, app: str, env: dict[str, str], timeout_s: float, shots: Path | None = None,
        **kw) -> Result:
    return Flow(screen, app, env, timeout_s, shots, **kw).run(path)
