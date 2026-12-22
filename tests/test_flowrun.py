"""The flow reader for screens that are not Maestro's: strict about what it cannot do, never a pass by mistake."""
import re
import shutil
import subprocess
import textwrap

import pytest

from journeys.drivers import flowrun
from journeys.drivers.flowrun import Node, Result, ScreenError, run, unsupported

APP = "com.example.app"
HAS_NODE = shutil.which("node") is not None


def node(text="", y=100, **kw):
    return Node(text=text, bounds=kw.pop("bounds", (0, y, 200, y + 50)), **kw)


class Stand:
    """A stand-in screen: named screens of nodes, and taps that go from one screen to another."""
    size = (1000, 2000)

    def __init__(self, screens: dict, start="home", taps=None, scroll_to=None):
        self.screens, self.now, self.taps = screens, None, taps or {}
        self.start, self.scroll_to = start, scroll_to or {}
        self.log, self.typed, self.shots = [], [], []

    def nodes(self):
        return list(self.screens.get(self.now, [])) if self.now else []

    def tap(self, x, y, long=False):
        self.log.append(("long" if long else "tap", x, y))
        for n in self.nodes():
            l, t, r, b = n.bounds
            if l <= x < r and t <= y < b and (self.now, n.text) in self.taps:
                self.now = self.taps[(self.now, n.text)]
                return

    def swipe(self, x1, y1, x2, y2, ms):
        self.log.append(("swipe", x1, y1, x2, y2))
        if self.now in self.scroll_to:
            self.now = self.scroll_to[self.now]

    def type(self, text):
        self.typed.append(text)

    def key(self, name):
        self.log.append(("key", name))

    def hide_keyboard(self):
        self.log.append(("hide",))

    def launch(self, app, stop, clear, arguments):
        self.log.append(("launch", app, stop, clear, dict(arguments)))
        self.now = self.start

    def stop(self, app):
        self.now = None

    def shot(self, path):
        self.shots.append(path.name)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def flow(tmp_path, body: str, name="f.yaml", head=f"appId: {APP}\n") -> object:
    p = tmp_path / name
    p.write_text(head + "---\n" + textwrap.dedent(body))
    return p


def go(screen, path, env=None, timeout=600, **kw) -> Result:
    c = Clock()
    return run(screen, path, APP, env or {}, timeout, clock=c, sleep=c.sleep, **kw)


HOME = {"home": [node("Play now", 100, clickable=True), node("How to play", 200)],
        "table": [node("Your turn", 300), node("Draw", 400, clickable=True)]}


def test_a_flow_runs_and_a_planted_fault_fails(tmp_path):
    body = """\
    - launchApp:
        stopApp: true
    - extendedWaitUntil:
        visible: "Play n.w"
        timeout: 10000
    - tapOn: "Play now"
    - assertVisible: "Your turn"
    - assertVisible: "YOUR TURN"
    - assertNotVisible: "Play now"
    """
    s = Stand(HOME, taps={("home", "Play now"): "table"})
    r = go(s, flow(tmp_path, body))
    assert r.ok and not r.unsupported and s.now == "table" and s.log[0][:3] == ("launch", APP, True)
    bad = go(Stand(HOME, taps={("home", "Play now"): "table"}), flow(tmp_path, body.replace("Your turn", "Their turn")))
    assert not bad.ok and not bad.unsupported and "not visible" in bad.message  # a plain FAIL, not UNSUPPORTED


def test_what_it_cannot_do_is_unsupported_before_anything_runs(tmp_path):
    s = Stand(HOME)
    for body, why in [("- launchApp\n- runScript: x.js\n", "runScript: command not implemented"),
                      ("- tapOn:\n    text: Play\n    rightOf: x\n", "tapOn.rightOf"),
                      ("- pressKey: Power\n", "pressKey Power"),
                      ("- runFlow:\n    when:\n      platform: Android\n      weird: 1\n    commands: [back]\n", "when.weird"),
                      ("- repeat:\n    times: 2\n    commands:\n      - setLocation: {}\n", "setLocation")]:
        r = go(s, flow(tmp_path, body))
        assert not r.ok and r.unsupported and why in r.message and r.message.startswith("UNSUPPORTED"), body
        assert s.log == [] and r.steps == []  # nothing ran
    sub = tmp_path / "sub.yaml"
    sub.write_text("- travel: {}\n")
    assert unsupported(flow(tmp_path, "- runFlow: sub.yaml\n")) == ["sub.yaml: travel: command not implemented"]
    assert unsupported(flow(tmp_path, "- runFlow:\n    when:\n      true: ${1}\n    commands: [back]\n")) == []


def test_runtime_unsupported_is_never_a_pass(tmp_path):
    s = Stand({"home": [node("Sound", 100)]})  # the screen does not tell checked
    r = go(s, flow(tmp_path, "- launchApp\n- assertVisible:\n    text: Sound\n    checked: true\n"))
    assert not r.ok and r.unsupported and "checked" in r.message


def test_selectors_index_point_below_and_child(tmp_path):
    rows = [Node("Day 1", bounds=(0, 100, 500, 150)), Node("Day 2", bounds=(0, 200, 500, 250)),
            Node("", bounds=(0, 300, 1000, 500), clickable=True), Node("Start", bounds=(10, 310, 300, 350), parent=2),
            Node("Start", bounds=(10, 600, 300, 650))]
    s = Stand({"home": rows})
    r = go(s, flow(tmp_path, """\
    - launchApp
    - tapOn:
        text: "Day [0-9]+"
        index: 1
    - tapOn:
        point: "50%, 25%"
    - tapOn:
        text: Start
        below: Day 2
        index: 1
    - tapOn:
        containsChild: Start
    - longPressOn: Day 1
    - tapOn:
        text: Gone
        optional: true
    """))
    assert r.ok, r.message
    assert [e for e in s.log if e[0] in ("tap", "long")] == [("tap", 250, 225), ("tap", 500, 500), ("tap", 155, 625),
                                                                ("tap", 500, 400), ("long", 250, 125)]


def test_scroll_until_visible_and_its_timeout(tmp_path):
    s = Stand({"top": [node("A")], "mid": [node("B")], "end": [node("Settings")]}, start="top",
              scroll_to={"top": "mid", "mid": "end"})
    body = "- launchApp\n- scrollUntilVisible:\n    element: Settings\n    direction: DOWN\n"
    assert go(s, flow(tmp_path, body)).ok and sum(e[0] == "swipe" for e in s.log) == 2
    stuck = Stand({"top": [node("A")]}, start="top")
    r = go(stuck, flow(tmp_path, body + "    timeout: 3000\n"))
    assert not r.ok and "after scrolling down for 3 s" in r.message


def test_swipe_input_keys_and_screenshot(tmp_path):
    s = Stand(HOME)
    r = go(s, flow(tmp_path, """\
    - launchApp:
        arguments:
          level: ${LEVEL}
    - swipe:
        start: "10%, 50%"
        end: 900, 1000
        duration: 300
    - inputText: "hi ${NAME}"
    - hideKeyboard
    - back
    - pressKey: Home
    - takeScreenshot: menu
    """), env={"LEVEL": "3", "NAME": "Ann"}, shots=tmp_path)
    assert r.ok, r.message
    assert s.log[0] == ("launch", APP, True, False, {"level": "3"}) and ("swipe", 100, 1000, 900, 1000) in s.log
    assert s.typed == ["hi Ann"] and ("key", "back") in s.log and ("key", "home") in s.log and s.shots == ["menu.png"]


def test_run_flow_file_env_when_and_repeat_times(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "inner.yaml").write_text("- inputText: ${WHO}\n- runFlow: deeper.yaml\n")
    (tmp_path / "sub" / "deeper.yaml").write_text("- inputText: deep\n")  # found from inner.yaml's folder
    s = Stand(HOME)
    r = go(s, flow(tmp_path, """\
    - launchApp
    - runFlow:
        file: sub/inner.yaml
        env:
          WHO: me
    - runFlow:
        when:
          visible: Nothing here
        commands:
          - inputText: never
    - repeat:
        times: 2
        commands:
          - inputText: again
    """, head=f"appId: {APP}\nenv:\n  WHO: default\n"))
    assert r.ok, r.message
    assert s.typed == ["me", "deep", "again", "again"]


def test_a_flow_for_another_app_and_the_time_limit(tmp_path):
    r = go(Stand(HOME), flow(tmp_path, "- launchApp\n", head="appId: com.other\n"))
    assert not r.ok and r.unsupported and "com.other" in r.message
    r = go(Stand(HOME), flow(tmp_path, "- launchApp\n- assertVisible: Nope\n- back\n"), timeout=5)
    assert not r.ok and not r.unsupported


def test_a_screen_error_fails_the_flow(tmp_path):
    class Broken(Stand):
        def tap(self, x, y, long=False):
            raise ScreenError("the instance stopped")
    r = go(Broken(HOME), flow(tmp_path, "- launchApp\n- tapOn: Play now\n"))
    assert not r.ok and "the instance stopped" in r.message and r.message.startswith("tapOn")


@pytest.mark.skipif(not HAS_NODE, reason="node is not installed")
def test_javascript_output_copied_text_and_assert_true(tmp_path):
    s = Stand({"home": [node("Week 3 of 9", 100), node("Play", 300)]})
    body = """\
    - launchApp
    - evalScript: ${output.played = false}
    - copyTextFrom:
        text: "Week [0-9]+ of [0-9]+"
    - evalScript: ${output.week = maestro.copiedText}
    - repeat:
        while:
          true: ${!output.played}
        commands:
          - evalScript: ${output.played = true}
    - assertTrue: ${Number(output.week.match(/[0-9]+/)[0]) >= 3 && output.played}
    - inputText: "${output.week} for ${SECRET}"
    """
    r = go(s, flow(tmp_path, body), env={"SECRET": "hunter2"})
    assert r.ok, r.message
    assert s.typed == ["Week 3 of 9 for hunter2"]
    r = go(Stand(s.screens), flow(tmp_path, body.replace(">= 3", ">= 4")))
    assert not r.ok and not r.unsupported and "false:" in r.message
    r = go(Stand(s.screens), flow(tmp_path, "- launchApp\n- assertTrue: ${nope.x}\n"))
    assert not r.ok and "ReferenceError" in r.message  # a JS error is a FAIL, never an empty text


# Every way out of the JavaScript context we know of: each must fail, or reach nothing of the host.
ESCAPES = [
    ("require", "require('child_process')"),
    ("process", "process.pid"),
    ("module", "module.require('fs')"),
    ("global process", "globalThis.process.pid"),
    ("this constructor", "this.constructor.constructor('return process')().pid"),
    ("globalThis constructor", "globalThis.constructor.constructor('return process')().pid"),
    ("output constructor", "output.constructor.constructor('return process')().pid"),
    ("maestro constructor", "maestro.constructor.constructor('return process')().pid"),
    ("env string constructor", "SECRET.constructor.constructor('return process')().pid"),
    ("arrow constructor", "(() => 1).constructor('return process')().pid"),
    ("caught error constructor", "(() => { try { null.x } catch (e) { return e.constructor.constructor('return process')().pid } })()"),
    ("eval", "eval('1 + 1')"),
    ("Function", "Function('return 1')()"),
    ("stack frames this", "(() => { Error.prepareStackTrace = (e, f) => f.map(c => c.getThis()).find(t => t && t.process);"
                          " const t = new Error().stack; return t.process.pid })()"),
    ("stack frames function", "(() => { Error.prepareStackTrace = (e, f) => f.map(c => c.getFunction()).filter(Boolean);"
                              " return new Error().stack.find(fn => fn('return process')).pid })()"),
    ("wasm", "new WebAssembly.Module(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0])).constructor.name"),
    ("endless loop", "(() => { for (;;) {} })()"),
    ("endless promise jobs", "(() => { const f = () => Promise.resolve().then(f); f(); return 1 })()"),
    ("thrown value with an endless toString", "(() => { throw {toString() { for (;;) {} }} })()"),
    ("thrown value with an endless getter", "(() => { throw Object.defineProperty({}, 'message', {get() { for (;;) {} }}) })()"),
    ("a value with an endless toJSON", "({toJSON() { for (;;) {} }})"),
    ("a proxy that never answers", "new Proxy({}, {get() { for (;;) {} }, ownKeys() { for (;;) {} }})"),
    ("a setter on the host's slot", "(() => { Object.defineProperty(globalThis, '__e', {set() { for (;;) {} }}); throw 1 })()"),
    ("an endless getter on output", "(() => { Object.defineProperty(output, 'y', {get() { for (;;) {} }, enumerable:true}); return 1 })()"),
    ("Atomics wait", "Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0)"),
]

# What a test must see: the protection itself, not any failure.
EXPECT = {
    "require": "ReferenceError", "process": "ReferenceError", "module": "ReferenceError", "global process": "TypeError",
    "eval": "EvalError", "Function": "EvalError", "wasm": "CompileError|EvalError|WebAssembly", "Atomics wait": "", "thrown value with an endless getter": r"\[object Object\]",  # its getter is never read
}


@pytest.mark.skipif(not HAS_NODE, reason="node is not installed")
@pytest.mark.parametrize("way, expr", ESCAPES, ids=[w for w, _ in ESCAPES])
def test_no_way_out_of_the_javascript_context(tmp_path, way, expr):
    r = go(Stand(HOME), flow(tmp_path, f"- launchApp\n- evalScript: ${{output.x = 1}}\n- evalScript: ${{{expr}}}\n"),
           env={"SECRET": "s3cret"})
    assert not r.ok and not r.unsupported and "JavaScript" in r.message, (way, r.message)
    want = EXPECT.get(way, "EvalError" if "constructor" in way else
                      "TypeError|ReferenceError|RangeError" if "stack" in way else "time|did not run|Timeout")
    assert re.search(want, r.message), (way, want, r.message)


@pytest.mark.skipif(not HAS_NODE, reason="node is not installed")
def test_a_dynamic_import_loads_nothing(tmp_path):
    body = ("- launchApp\n- evalScript: ${import('fs').then(m => { output.fs = typeof m.readFileSync })}\n"
            "- assertTrue: ${output.fs === undefined}\n")
    r = go(Stand(HOME), flow(tmp_path, body))
    assert r.ok, r.message


def test_env_values_reach_node_on_stdin_not_its_command_line(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, input=None, **kw):
        seen.update(argv=argv, input=input)
        return subprocess.CompletedProcess(argv, 0, '{"text": "1", "truthy": true, "output": {}}', "")
    monkeypatch.setattr(flowrun.subprocess, "run", fake_run)
    js = flowrun.Js({"TOKEN": "s3cret"}, node="/bin/node")
    assert js.run("TOKEN.length") == ("1", True)
    assert "s3cret" not in " ".join(seen["argv"]) and "s3cret" in seen["input"]
    assert js.run("TOKEN") == ("s3cret", True) and len(seen) == 2  # a plain name needs no node


def test_no_node_is_unsupported(tmp_path, monkeypatch):
    monkeypatch.setattr(flowrun.shutil, "which", lambda n: None)
    r = go(Stand(HOME), flow(tmp_path, "- launchApp\n- assertTrue: ${1 == 1}\n"))
    assert not r.ok and r.unsupported and "node" in r.message


def test_a_slow_screen_waits_longer_but_still_fails(tmp_path):
    class Late(Stand):
        def nodes(self):
            return super().nodes() if self.clock.t >= 25 else []
    c = Clock()
    s = Late(HOME)
    s.clock = c
    body = "- launchApp\n- extendedWaitUntil:\n    visible: Play now\n    timeout: 10000\n"
    assert not run(s, flow(tmp_path, body), APP, {}, 600, clock=c, sleep=c.sleep).ok  # 10 s: too soon
    c.t = 0
    assert run(s, flow(tmp_path, body), APP, {}, 600, clock=c, sleep=c.sleep, slow=3).ok  # 30 s
    c.t = 0
    r = run(s, flow(tmp_path, body.replace("Play now", "Nowhere")), APP, {}, 600, clock=c, sleep=c.sleep, slow=3)
    assert not r.ok and "after 30 s" in r.message


def test_selector_keys_are_checked_at_any_depth_and_wrong_shapes_are_unsupported(tmp_path):
    s = Stand(HOME, taps={("home", "Play now"): "table"})
    for body in ["- extendedWaitUntil:\n    visible: {text: Play now, below: {text: x, width: 5}}\n",
                 "- runFlow:\n    when:\n      visible: {text: Play now, traits: zzz}\n    commands: [{tapOn: Play now}]\n",
                 "- repeat:\n    times: 1\n    while:\n      notVisible: {id: x, focused: true}\n    commands: [back]\n",
                 "- scrollUntilVisible:\n    element: Play now\n    visibilityPercentage: 50\n",
                 "- tapOn:\n    text: Play now\n    waitToSettleTimeoutMs: 100\n"]:
        r = go(s, flow(tmp_path, "- launchApp\n" + body))
        assert not r.ok and r.unsupported, body
        assert s.log == [] and s.now != "table"  # nothing ran, the tap above all
    for body in ["- swipe\n", "- tapOn:\n    text: Play now\n    index: x\n", "- scrollUntilVisible: Play now\n",
                 "- assertNotVisible: ''\n"]:
        r = go(Stand(HOME), flow(tmp_path, "- launchApp\n" + body))
        assert not r.ok and r.unsupported, (body, r.message)


def test_an_endless_while_meets_the_flow_time(tmp_path):
    r = go(Stand(HOME), flow(tmp_path, "- launchApp\n- repeat:\n    while:\n      visible: Play now\n    commands: []\n"),
           timeout=30)
    assert not r.ok and "time is up" in r.message


def test_node_runs_with_its_permission_model_and_a_clean_env(tmp_path, monkeypatch):
    import subprocess as sp
    seen = {}

    def fake(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return sp.CompletedProcess(cmd, 0, '{"truthy": true, "text": "1", "output": {}}', "")
    monkeypatch.setattr(flowrun.subprocess, "run", fake)
    flowrun.Js({"SECRET": "s"}, node="/x/node").run("1 + 1")
    assert seen["cmd"][1] == "--permission" and "SECRET" not in " ".join(seen["cmd"])
    assert seen["env"] == {"PATH": "/usr/bin:/bin"} and seen["timeout"] == flowrun.JS_DEADLINE_S


@pytest.mark.skipif(not HAS_NODE, reason="node is not installed")
def test_a_way_out_still_meets_node_permissions():
    # if the vm were ever left, the process itself may not read files or start programs
    p = subprocess.run([shutil.which("node"), "--permission", "-e",
                        "try { require('fs').readFileSync('/etc/hosts') } catch (e) { console.log(e.code) }"
                        "; try { require('child_process').execSync('true') } catch (e) { console.log(e.code) }"],
                       capture_output=True, text=True, timeout=20)
    assert p.stdout.split() == ["ERR_ACCESS_DENIED", "ERR_ACCESS_DENIED"]


def test_selectors_of_a_wrong_type_are_unsupported(tmp_path):
    for body in ["- assertNotVisible:\n    below: [{width: 5}]\n",
                 "- assertNotVisible:\n    containsChild: [{unknown: 1}]\n",
                 "- runFlow:\n    when:\n      visible: [{bogus: 1}]\n    commands: [back]\n",
                 "- assertNotVisible: [Play now]\n", "- tapOn: true\n",
                 "- assertNotVisible:\n    text: absent\n    below: null\n",
                 "- assertNotVisible:\n    text: absent\n    containsChild: null\n",
                 "- runFlow:\n    when:\n      visible: null\n    commands: [back]\n"]:
        r = go(Stand(HOME), flow(tmp_path, "- launchApp\n" + body))
        assert not r.ok and r.unsupported, (body, r.message)
