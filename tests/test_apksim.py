"""The apksim driver without a running simulator: its start rules, its screen reading and its own instance only."""
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from journeys.drivers import apksim, flowrun
from journeys.drivers.apksim import ApksimDriver, ApksimScreen, Channel, instances, memory_ok
from journeys.drivers.base import DriverError
from journeys.journey import Journey, Step
from journeys.runner import check_driver

NOW = time.mktime(time.strptime("2026-12-22 16:41:30", "%Y-%m-%d %H:%M:%S"))


def mem(tmp_path, *lines):
    p = tmp_path / "mem.tsv"
    p.write_text("".join(ln + "\n" for ln in lines))
    return p


def test_memory_must_be_ok_and_fresh(tmp_path):
    ok = "2026-12-22 16:41:00\tOk\tfree 39%\tswap used 8.7G"
    assert memory_ok(mem(tmp_path, ok, "2026-12-22 16:41:10\tnote\tunloaded a model"), NOW) == ""
    assert "Warn" in memory_ok(mem(tmp_path, ok, "2026-12-22 16:41:20\tWarn\tfree 12%"), NOW)
    assert "min old" in memory_ok(mem(tmp_path, "2026-12-22 16:00:00\tOk\tfree 40%"), NOW)
    assert memory_ok(mem(tmp_path, "nothing here"), NOW) == "no memory reading in the guard's log"
    assert memory_ok(tmp_path / "none.tsv", NOW).startswith("no memory reading")


def test_instances_are_found_by_owner(tmp_path):
    import os
    d = tmp_path / "tmp" / str(os.getpid())
    d.mkdir(parents=True)
    (d / "control.port").write_text("4567\n")
    (d / "launch.info").write_text("apk=/x/a.apk\nowner=journeys-abc\n")
    gone = tmp_path / "tmp" / "999999"
    gone.mkdir()
    (gone / "control.port").write_text("1\n")  # a pid that does not run
    assert instances(tmp_path) == [{"pid": os.getpid(), "port": 4567, "owner": "journeys-abc"}]


TREE = {"activity": "x.Main", "nodes": 5, "display": {"width": 1080, "height": 2340}, "windows": [{
    "id": "w0", "type": "view", "accessible": True, "bounds": [0, 0, 1080, 2340], "children": [
        {"id": "n1", "type": "view", "resId": "com.example.app:id/play", "text": "Play", "bounds": [0, 100, 500, 200],
         "clickable": True},
        {"id": "n2", "type": "compose", "bounds": [0, 300, 1080, 400], "semantics": {"testTag": "sound", "text": "Sound",
                                                                                     "checked": True}, "children": [
            {"id": "n3", "type": "compose", "bounds": [10, 310, 100, 390], "semantics": {"desc": "Icon"}}]},
        {"id": "n4", "type": "view", "text": "Hidden", "visibility": "gone", "bounds": [0, 500, 10, 510]}]}]}


def rec(depth, cls, rid, flags, bounds, text="", desc=""):
    """One record of `nodes tree` in the form apksim 0.102.0 answers (seen live 22 Dec): tab fields, then 0x1E."""
    return f"{depth}\t{cls}\t{rid}\t{flags}\t{bounds}\t{text}\t{desc}\t\x1e"


# the accessibility nodes of TREE (k: checkable, K: checked)
NODES = (rec(0, "android.widget.FrameLayout", "", "v", "0,0,1080,2340")
         + rec(1, "android.widget.Button", "com.example.app:id/play", "cfv", "0,100,500,200", "Play")
         + rec(1, "android.view.View", "sound", "ckKfv", "0,300,1080,400", "Sound")
         + rec(2, "android.view.View", "", "v", "10,310,100,390", desc="Icon"))


def screen_of(tree=TREE, nodes=NODES, **more):
    """A screen whose `ui tree` and `nodes` answer these; other commands answer from more, else ok."""
    answers = {"ui tree": json.dumps(tree), "nodes tree": nodes, **more}
    sent = []
    return ApksimScreen(lambda c: sent.append(c) or answers.get(c, "settled in 3 ms" if c.startswith("settle") else "ok")), sent


def test_the_tree_becomes_nodes():
    s, sent = screen_of()
    ns = s.nodes()
    assert s.size == (1080, 2340) and sent == ["ui tree", "nodes tree"]
    assert [(n.text, n.desc, n.id, n.parent, n.checked) for n in ns] == [
        ("", "", "", -1, None), ("Play", "", "play", 0, None), ("Sound", "", "sound", 0, True), ("", "Icon", "", 2, None)]


def test_commands_and_what_is_not_known_yet():
    s, sent = screen_of(restart="ok, x.Main")
    s.app = "a"
    s.tap(5, 6)
    s.tap(7, 8, long=True)  # a still swipe: it opened a long-press menu live
    s.swipe(1, 2, 3, 4, 300)
    s.type("hi there")
    s.key("back")
    s.key("enter")
    assert sent == ["tap 5 6", "settle 3000 300", "swipe 7 8 7 8 1200", "settle 3000 300", "swipe 1 2 3 4 300", "settle 3000 300", "type hi there", "back",
                    "settle 3000 300", "key ENTER", "settle 3000 300"]
    for call in (lambda: s.launch("a", True, True, {}), lambda: s.launch("a", True, False, {"x": 1}),
                 lambda: s.stop("a"), s.hide_keyboard):
        with pytest.raises(flowrun.Unsupported):
            call()
    s.launch("a", True, False, {})
    assert sent[-4:] == ["restart", "settle 3000 300", "ui tree", "nodes tree"]  # a restart must end on a real window
    unset = ApksimScreen(lambda c: "ok")
    for call in (lambda: s.launch("com.other", True, False, {}), lambda: s.launch("a", False, False, {}),
                 lambda: unset.launch("org.other.app", True, False, {})):
        with pytest.raises(flowrun.Unsupported):
            call()
    for answer in ("Usage: tap <x> <y>", "Error: bad point", "failed: no such key", "maybe", "okay", "oklahoma",
                   "ok: failed"):
        with pytest.raises(flowrun.ScreenError):
            ApksimScreen(lambda c, a=answer: a).tap(1, 2)  # only the known good answer counts
    for tree in ("{}", '{"windows": []}', "not json", '{"windows": [{}]}', '{"windows": [1]}',
                 '{"windows": [{"bounds": [2000, 3000, 2100, 3100]}]}',
                 '{"display": {"width": 0, "height": 0}, "windows": [{"bounds": [1, 1, 10, 10]}]}',
                 '{"windows": [{"bounds": [1, 1, 10, 10]}]}'):
        with pytest.raises(flowrun.ScreenError):
            ApksimScreen(lambda c, t=tree: t).nodes()  # no window is no screen, never an empty one


def test_the_channel_is_one_line_each_way():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = []

    def serve():
        c, _ = srv.accept()
        f = c.makefile("rw")
        for answer in ("ok", "error: no such command"):
            got.append(f.readline().strip())
            f.write(answer + "\n")
            f.flush()
        c.close()
    t = threading.Thread(target=serve)
    t.start()
    ch = Channel(srv.getsockname()[1], timeout=5)
    assert ch("tap 1 2") == "ok"
    with pytest.raises(flowrun.ScreenError, match="no such command"):
        ch("fly")  # also "unknown command: ..." is an error, not a success
    with pytest.raises(flowrun.ScreenError, match="one line"):
        ch("type a\nback")
    with pytest.raises(flowrun.ScreenError, match="closed|stopped answering"):
        ch("again")
    ch.close()
    t.join()
    srv.close()
    assert got == ["tap 1 2", "fly"]


def test_start_refuses_without_memory_room_or_with_two_instances(tmp_path, monkeypatch):
    apk = tmp_path / "a.apk"
    apk.write_bytes(b"PK")
    started = []
    monkeypatch.setattr(apksim.subprocess, "Popen", lambda *a, **k: started.append(a) or pytest.fail("started"))
    monkeypatch.setattr(apksim, "memory_ok", lambda: "memory is Warn: free 12%")
    with pytest.raises(DriverError, match="Warn"):
        ApksimDriver(apk, tmp_path / "w").start("com.example.app")
    monkeypatch.setattr(apksim, "memory_ok", lambda: "")
    monkeypatch.setattr(apksim, "instances", lambda state: [{"pid": 1}, {"pid": 2}])
    with pytest.raises(DriverError, match="2 instances"):
        ApksimDriver(apk, tmp_path / "w").start("com.example.app")
    assert started == []
    with pytest.raises(DriverError, match="no APK"):
        ApksimDriver(tmp_path / "none.apk", tmp_path / "w").start("com.example.app")


def test_start_runs_apksim_only_never_adb_and_stops_its_own_group(tmp_path, monkeypatch):
    import zipfile
    apk = tmp_path / "a.apk"
    with zipfile.ZipFile(apk, "w") as z:
        z.writestr("lib/arm64-v8a/libfilament-jni.so", b"x")
    calls, killed = [], []

    class Proc:
        pid = 4242

        def poll(self):
            return None if not killed else 0

        def wait(self, t=None):
            return 0

    def popen(cmd, **kw):
        calls.append((cmd, kw))
        kw["stdout"].write(b"first-frame 1.2s\n")
        kw["stdout"].flush()
        return Proc()
    monkeypatch.setattr(apksim.subprocess, "Popen", popen)
    monkeypatch.setattr(apksim, "memory_ok", lambda: "")
    d = ApksimDriver(apk, tmp_path / "w")
    monkeypatch.setattr(apksim, "instances", lambda state: [{"pid": 9, "port": 1, "owner": "someone"},
                                                            {"pid": 8, "port": 4567, "owner": d.owner}][:1 + bool(calls)])
    monkeypatch.setattr(apksim, "Channel", lambda port: ("channel", port))
    monkeypatch.setattr(apksim.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    d.start("com.example.app")
    (cmd, kw), = calls
    assert cmd[0] == "apksim" and "adb" not in " ".join(cmd) and "maestro" not in cmd
    assert {"--headless", "--no-network", "--fresh"} <= set(cmd) and cmd[cmd.index("--skip-library") + 1] == "filament-jni"
    assert kw["env"]["APKSIM_STANDBY"] == "0" and kw["env"]["APKSIM_OWNER"] == d.owner and kw["start_new_session"]
    assert d.channel == ("channel", 4567)  # its own instance's port, not the other one's
    assert Path(cmd[-1]).name == f"{d.owner}.apk" and Path(cmd[-1]).exists()  # a copy, not the team's file
    d.channel = None
    d.stop()
    assert killed and killed[0][0] == 4242 and not Path(cmd[-1]).exists()


def test_hooks_never_run_on_apksim(tmp_path):
    j = Journey("j", tmp_path / "j.yaml", [Step("hook", "new_install"), Step("flow", "f.yaml")])
    with pytest.raises(DriverError, match="hook"):
        check_driver("apksim", [j])
    check_driver("apksim", [Journey("k", tmp_path / "k.yaml", [Step("flow", "f.yaml")])])
    with pytest.raises(DriverError, match="hook"):
        check_driver("apksim", [Journey("m", tmp_path / "m.yaml", [Step("flow", "f.yaml")], after=["reset"])])


def test_fill_points_are_unsupported_on_the_simulator(tmp_path):
    d = ApksimDriver(tmp_path / "a.apk", tmp_path / "w")
    d.screen = ApksimScreen(lambda c: "ok")
    r = d.run_flow(tmp_path / "f.yaml", {}, 60, fill={"FROM": "1, 2"})
    assert not r.ok and r.message.startswith("UNSUPPORTED")


def test_the_cli_needs_an_apk(tmp_path):
    from journeys.cli import make_driver
    from journeys.results import Store

    class Args:
        apk = None
    with pytest.raises(DriverError, match="--apk"):
        make_driver("apksim", None, Args(), Store(tmp_path))


def test_a_sets_hooks_never_run_on_a_simulator(tmp_path):
    from journeys.runner import Runner

    class Pack:
        def set_hooks(self, target):
            return {"before": ["reset"]}

    class Sim:
        simulator = True
    r = Runner.__new__(Runner)
    r.pack, r.driver = Pack(), Sim()
    with pytest.raises(DriverError, match="hooks"):
        r.run_all([], "smoke")


def test_settle_forgives_only_its_own_timeout():
    ApksimScreen(lambda c: "error: not settled after 3000 ms").settle()
    ApksimScreen(lambda c: "error: not settled after 3020 ms: a frame is wanted").settle()  # seen live
    ApksimScreen(lambda c: "error: not settled after 3001 ms: a message is due: in 1 ms, a.b.c0 d.e0").settle()  # seen live
    for answer in ("error: not settled because disconnected", "error: app crashed", "settled", "settled in x ms",
                   "error: not settled after 3", "error: not settled after 3000 ms: app crashed",
                   "error: not settled after 3020 ms: a frame is wanted, app crashed",
                   "error: not settled after 3001 ms: a message is due: in 1 ms, a.b c, app crashed",
                   "error: not settled after 3001 ms: a message is due", "error: not settled after 3001 ms: a message is due: in 1 ms",
                   "error: not settled after 3001 ms: a message is due: in 1 ms, app crashed",
                   "error: not settled after 3001 ms: a message is due: in 1 ms, ... ...",
                   "error: not settled after 3001 ms: a frame is wanted" + " " * 120 + "app crashed"):
        with pytest.raises(flowrun.ScreenError):
            ApksimScreen(lambda c, a=answer: a).settle()


def test_a_restart_that_failed_or_shows_no_window_is_an_error():
    for answers in ({"restart": "error: no activity"}, {"restart": ""}, {"restart": "ok, x.Main", "ui tree": "{}"},
                    {"restart": "maybe"}, {"restart": "ok: failed"}, {"restart": "restarted: failed"},
                    {"restart": "ok"}, {"restart": "ok, "}, {"restart": "ok, x.Main failed"}, {"restart": "ok, Main"}):
        s = ApksimScreen(lambda c, a=answers: a.get(c, "settled in 1 ms"))
        s.app = "a"
        with pytest.raises(flowrun.ScreenError):
            s.launch("a", True, False, {})


def test_the_restart_answer_seen_live_counts():
    s, _ = screen_of(restart="ok, com.example.app.MainActivity")
    s.app = "a"
    s.launch("a", True, False, {})


def test_settle_through_a_real_channel(tmp_path):
    """The Channel raises on an "error: ..." line itself: the settle timeout must be forgiven in that shape too."""
    for line, forgiven in (("error: not settled after 3023 ms: a frame is wanted", True),
                           ("error: not settled after 3000 ms", True),
                           ("error: not settled after 3001 ms: a message is due: in 1 ms, a.b.c0 d.e0", True),
                           ("error: not settled after 3000 ms: app crashed", False), ("error: app crashed", False)):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        t = threading.Thread(target=lambda: (lambda c: (c.recv(100), c.sendall((line + "\n").encode()), c.close()))(srv.accept()[0]))
        t.start()
        s = ApksimScreen(Channel(srv.getsockname()[1]))
        if forgiven:
            s.settle()
        else:
            with pytest.raises(flowrun.ScreenError):
                s.settle()
        t.join(5)
        srv.close()


def test_the_accessibility_nodes_count_only_in_the_form_seen_live():
    assert apksim.a11y_items(NODES) == [(apksim.ROOT, "", "", None, (0, 0, 1080, 2340)), ("com.example.app:id/play", "Play", "", None, (0, 100, 500, 200)),
                                        ("sound", "Sound", "", True, (0, 300, 1080, 400)), ("", "", "Icon", None, (10, 310, 100, 390))]
    assert apksim.a11y_items("") is None  # review r3: no nodes is no evidence of an empty screen
    assert apksim.a11y_items(rec(1, "a.V", "", "ckfv", "0,1,2,3")) == [("", "", "", False, (0, 1, 2, 3))]
    assert apksim.a11y_items(rec(9, "a.V", "hand-card", "cdv", "0,1,2,3")) == [("hand-card", "", "", None, (0, 1, 2, 3))]  # live
    assert apksim.a11y_items(rec(9, "a.V", "flying-back", "", "0,1,2,3")) == [("flying-back", "", "", None, (0, 1, 2, 3))]  # live
    assert apksim.a11y_items(rec(9, "a.V", "", "c", "0,1,2,3", "Play")) is None  # never seen live: text on a node with no v
    for answer in (NODES[:-1], NODES + "x", rec(0, "a.V", "", "v", "0,1,2", "a"), rec("x", "a.V", "", "v", "0,1,2,3", "a"),
                   rec(0, "a.V", "", "v!", "0,1,2,3", "a"), rec(0, "a.V", "", "v", "0,1,2,3", "a\tb"),
                   rec(0, "a.V", "", "v", "0,1,2,3", "a")[:-2] + "\x1e", "error: no window", "[0,1,2,3] text=\"a\" ; ",
                   rec(0, "", "", "v", "0,1,2,3", "a"), rec(0, "a.V", "", "garbage", "0,1,2,3", "a"), rec(0, "V", "", "v", "0,1,2,3", "a"),
                   rec(0, "a.V", "", "vv", "0,1,2,3", "a"), rec(0, "a.V", "", "Kv", "0,1,2,3", "a")):
        assert apksim.a11y_items(answer) is None  # a form not seen live never agrees


def test_a_tree_that_disagrees_with_the_screen_fails_the_read(monkeypatch):
    monkeypatch.setattr(apksim, "FRESH_S", 0.2, raising=False)
    for nodes in (NODES.replace("\tPlay\t", "\tStop\t"), NODES.replace("0,100,500,200", "0,150,500,250"),
                  NODES + rec(1, "a.V", "", "v", "0,600,90,700", "New"), NODES.split("\x1e", 2)[2],
                  NODES.replace("ckKfv", "ckfv"), NODES.replace("com.example.app:id/play", "com.example.app:id/stop"),
                  NODES.replace("\tsound\t", "\t\t"), "not nodes",
                  # the same nodes in another order (Play and Sound swapped)
                  "\x1e".join([NODES.split("\x1e")[i] for i in (0, 2, 1, 3)]) + "\x1e"):
        with pytest.raises(flowrun.ScreenError, match="does not agree"):
            screen_of(nodes=nodes)[0].nodes()
    behind = {**TREE, "windows": [{**TREE["windows"][0], "accessible": False}, {
        "id": "w1", "accessible": True, "bounds": [0, 0, 1080, 2340], "children": [
            {"id": "d", "type": "view", "text": "Leave?", "bounds": [0, 900, 1080, 1000]}]}]}
    ns = screen_of(tree=behind, nodes=rec(0, "a.F", "", "v", "0,0,1080,2340") + rec(1, "a.V", "", "v", "0,900,1080,1000", "Leave?"))[0].nodes()
    assert [n.text for n in ns if n.text] == ["Leave?"]  # the window behind a dialog is not read


def test_a_stale_tree_never_passes_a_flow(tmp_path, monkeypatch):
    """Through flowrun and a real socket: `ui tree` keeps an old screen ("Play") while the screen shows "Go"."""
    monkeypatch.setattr(apksim, "FRESH_S", 0.5, raising=False)
    new = NODES.replace("\tPlay\t", "\tGo\t")

    def serve(srv, answers):
        c, _ = srv.accept()
        f = c.makefile("rw", encoding="utf-8", newline="\n")
        for line in f:
            f.write(answers.get(line.strip(), "ok") + "\n")
            f.flush()
        c.close()

    def flow(body, nodes):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        t = threading.Thread(target=serve, args=(srv, {"ui tree": json.dumps(TREE), "nodes tree": nodes}), daemon=True)
        t.start()
        ch = Channel(srv.getsockname()[1], timeout=5)
        path = tmp_path / "f.yaml"
        path.write_text("appId: com.example.app\n---\n" + body)
        try:
            return flowrun.run(ApksimScreen(ch), path, "com.example.app", {}, 30)
        finally:
            ch.close()
            srv.close()

    for body in ('- assertVisible: "Play"\n', '- assertNotVisible: "Go"\n',
                 '- runFlow:\n    when:\n      visible: "Play"\n    commands:\n      - assertTrue: ${true}\n'):
        r = flow(body, new)
        assert not r.ok and not r.unsupported and "does not agree" in r.message, (body, r)
    assert flow('- assertVisible: "Play"\n', NODES).ok  # the same tree passes once the screen agrees


def test_a_compose_switch_says_its_state_and_it_must_agree():
    """Seen live 22 Dec: a Compose switch is `"toggle": "On"|"Off"` in the tree and flag K (checked) in `nodes tree`."""
    def tree(state):
        return {**TREE, "windows": [{"id": "w", "accessible": True, "bounds": [0, 0, 1080, 2340], "children": [
            {"id": "s", "type": "compose", "bounds": [0, 0, 500, 100], "semantics": {"testTag": "t", "toggle": state}}]}]}
    for state, flags in (("On", "ckKfv"), ("Off", "ckfv")):
        ns = screen_of(tree=tree(state), nodes=rec(0, "a.F", "", "v", "0,0,1080,2340") + rec(1, "a.V", "t", flags, "0,0,500,100"))[0].nodes()
        assert [n.checked for n in ns if n.id == "t"] == [state == "On"]
    with pytest.raises(flowrun.ScreenError, match="does not agree"):
        apksim.FRESH_S, old = 0.1, apksim.FRESH_S
        try:
            screen_of(tree=tree("On"), nodes=rec(0, "a.F", "", "v", "0,0,1080,2340") + rec(1, "a.V", "t", "ckfv", "0,0,500,100"))[0].nodes()  # an old switch state
        finally:
            apksim.FRESH_S = old


def test_what_the_accessibility_nodes_do_not_confirm_is_unsupported(tmp_path):
    """Review r2: a hint, a parent and the enabled state are not in `nodes tree`, so an old one could pass."""
    tree = {**TREE, "windows": [{**TREE["windows"][0], "children": [
        {"id": "h", "type": "view", "hint": "Play", "bounds": [0, 0, 100, 100]}]}]}
    s, _ = screen_of(tree=tree, nodes=rec(0, "a.F", "", "v", "0,0,1080,2340") + rec(1, "a.E", "", "cfv", "0,0,100,100"))
    path = tmp_path / "f.yaml"
    path.write_text('appId: com.example.app\n---\n- assertVisible: "Play"\n')
    assert not flowrun.run(s, path, "com.example.app", {}, 5).ok  # a hint is not read
    s, _ = screen_of()
    for sel in ('{id: "sound", containsChild: {text: "Icon"}}', '{text: "Play", enabled: true}'):
        for cmd in ("assertVisible", "assertNotVisible"):
            path.write_text(f"appId: com.example.app\n---\n- {cmd}: {sel}\n")
            r = flowrun.run(s, path, "com.example.app", {}, 5)
            assert not r.ok and r.unsupported, (cmd, sel, r)


def test_values_swapped_between_two_nodes_at_the_same_bounds_do_not_agree(monkeypatch):
    monkeypatch.setattr(apksim, "FRESH_S", 0.1, raising=False)
    tree = {**TREE, "windows": [{"id": "w", "accessible": True, "bounds": [0, 0, 1080, 2340], "children": [
        {"id": "a", "type": "view", "resId": "a", "checked": True, "bounds": [0, 0, 100, 100]},
        {"id": "b", "type": "view", "resId": "b", "checked": False, "bounds": [0, 0, 100, 100]}]}]}
    fresh = rec(0, "a.F", "", "v", "0,0,1080,2340") + rec(1, "a.V", "a", "kKv", "0,0,100,100") + rec(1, "a.V", "b", "kv", "0,0,100,100")
    assert [n.id for n in screen_of(tree=tree, nodes=fresh)[0].nodes() if n.id] == ["a", "b"]
    with pytest.raises(flowrun.ScreenError, match="does not agree"):
        screen_of(tree=tree, nodes=rec(0, "a.F", "", "v", "0,0,1080,2340") + rec(1, "a.V", "a", "kv", "0,0,100,100") + rec(1, "a.V", "b", "kKv", "0,0,100,100"))[0].nodes()


def test_the_window_and_display_size_must_agree_too(monkeypatch):
    """Review r3: a stale window size with the same nodes passed assertNotVisible; each window root is compared, and
    the display may not change during a run (the accessibility nodes do not give it)."""
    monkeypatch.setattr(apksim, "FRESH_S", 0.1, raising=False)
    go = {"id": "g", "type": "view", "text": "Go", "bounds": [60, 10, 80, 30]}
    tree = {**TREE, "display": {"width": 50, "height": 100},
            "windows": [{"id": "w", "accessible": True, "bounds": [0, 0, 50, 100], "children": [go]}]}
    with pytest.raises(flowrun.ScreenError, match="does not agree"):
        screen_of(tree=tree, nodes=rec(0, "a.F", "", "v", "0,0,100,100") + rec(1, "a.V", "", "v", "60,10,80,30", "Go"))[0].nodes()
    s, _ = screen_of()
    s.nodes()
    s.call = lambda c, _t=json.dumps({**TREE, "display": {"width": 500, "height": 2340}}): _t if c == "ui tree" else NODES
    with pytest.raises(flowrun.ScreenError, match="the display changed"):
        s.nodes()


def test_only_the_accessibility_tree_says_what_is_visible_and_settle_errors_never_pass(monkeypatch):
    """Review r4: an id-only node with no v flag passed assertVisible; the first display was trusted without a window
    that fills it; an error that reads like success passed settle."""
    monkeypatch.setattr(apksim, "FRESH_S", 0.1, raising=False)
    go = {"id": "g", "type": "view", "resId": "go", "bounds": [10, 10, 80, 30]}
    tree = {**TREE, "windows": [{**TREE["windows"][0], "children": [go]}]}
    root = rec(0, "a.F", "", "v", "0,0,1080,2340")
    assert [n.id for n in screen_of(tree=tree, nodes=root + rec(1, "a.V", "go", "v", "10,10,80,30"))[0].nodes()
            if n.id and n.bounds[2] > n.bounds[0]] == ["go"]
    assert [n.id for n in screen_of(tree=tree, nodes=root + rec(1, "a.V", "go", "", "10,10,80,30"))[0].nodes()
            if n.id and n.bounds[2] > n.bounds[0]] == []
    small = {**TREE, "display": {"width": 50, "height": 100},
             "windows": [{"id": "w", "accessible": True, "bounds": [0, 0, 100, 100], "children": [
                 {"id": "g", "type": "view", "text": "Go", "bounds": [60, 10, 80, 30]}]}]}
    with pytest.raises(flowrun.ScreenError, match="no window fills the display"):
        screen_of(tree=small, nodes=rec(0, "a.F", "", "v", "0,0,100,100") + rec(1, "a.V", "", "v", "60,10,80,30", "Go"))[0].nodes()
    s, _ = screen_of()

    def raising(cmd):
        raise flowrun.ScreenError("settled in 1 ms")
    s.call = raising
    with pytest.raises(flowrun.ScreenError, match="unexpected answer"):
        s.settle()
