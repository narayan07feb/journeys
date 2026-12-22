"""The apksim driver: the app's APK in the apksim simulator on this computer, headless, with no network and no adb.

Its results are simulator results, never device proof (report.py keeps them in their own column). It runs a team's
Maestro flow files with flowrun.py, which says UNSUPPORTED for what it cannot do. It starts its own instance, finds it
by a unique owner name, and stops only that one.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from . import flowrun
from .base import CommandResult, Driver, DriverError, Element, Screen, kind_of

MEM_LOG = Path.home() / ".mac-guard" / "mem.tsv"  # the memory guard's readings: "<date> <time>\t<Ok|Warn|Critical>\t..."
MEM_FRESH_S = 600
MAX_INSTANCES = 2
SLOW = 3.0  # the simulator's screens change up to 10 s after a tap that takes 1 s on a phone: waits are 3 times longer
FIRST_FRAME_S = 120
CRASH = re.compile(r"FATAL EXCEPTION|ANR in |\bexit \d+:")


def apksim_state() -> Path:
    """Where apksim keeps its running instances (as its ctl.py finds them): APKSIM_HOME, else the install's folder."""
    if os.environ.get("APKSIM_HOME"):
        return Path(os.environ["APKSIM_HOME"])
    return Path.home() / "Library" / "Application Support" / "apksim"


def instances(state: Path) -> list[dict]:
    """Running instances: pid, port and the owner apksim wrote for each."""
    out = []
    for f in [d / "control.port" for d in (state / "tmp").glob("*") if d.is_dir()]:
        try:
            pid = int(f.parent.name)
            os.kill(pid, 0)
            info = dict(ln.split("=", 1) for ln in (f.parent / "launch.info").read_text().splitlines() if "=" in ln) \
                if (f.parent / "launch.info").exists() else {}
            port = int(f.read_text().strip()) if f.exists() else 0  # 0: still starting, but it counts
            out.append({"pid": pid, "port": port, "owner": info.get("owner", "")})
        except (OSError, ValueError):
            continue
    return out


def memory_ok(log: Path = MEM_LOG, now: float | None = None) -> str:
    """"" when the memory guard's latest reading is Ok and fresh, else why not."""
    try:
        with open(log, "rb") as f:
            f.seek(max(0, os.path.getsize(log) - 8192))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError as e:
        return f"no memory reading ({e})"
    for ln in reversed(lines):
        parts = ln.split("\t")
        if len(parts) > 1 and parts[1] in ("Ok", "Warn", "Critical"):
            try:
                age = (now or time.time()) - time.mktime(time.strptime(parts[0], "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                return f"the memory reading's time cannot be read: {parts[0]!r}"
            if age > MEM_FRESH_S:
                return f"the latest memory reading is {age / 60:.0f} min old"
            return "" if parts[1] == "Ok" else f"memory is {parts[1]}: {parts[2] if len(parts) > 2 else ''}".strip()
    return "no memory reading in the guard's log"


class Channel:
    """The instance's control port: one command line, one answer line."""

    def __init__(self, port: int, timeout: float = 60):
        try:
            self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        except OSError as e:
            raise DriverError(f"apksim control port {port}: {e}") from None
        self.sock.settimeout(timeout)
        self.f = self.sock.makefile("rw", encoding="utf-8", newline="\n")

    def __call__(self, cmd: str) -> str:
        if "\n" in cmd or "\r" in cmd:
            raise flowrun.ScreenError("a command for apksim is one line")
        try:
            self.f.write(cmd + "\n")
            self.f.flush()
            line = self.f.readline()
        except OSError as e:
            raise flowrun.ScreenError(f"apksim stopped answering: {e}") from None
        if not line:
            raise flowrun.ScreenError("apksim closed its control port (did the app stop?)")
        line = line.rstrip("\n")
        if line.lower().startswith(("error", "unknown command", "usage", "failed")):
            raise flowrun.ScreenError(line)
        return line

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# the timeout's reasons seen live on 0.102.0: a frame is wanted (22 Dec), a main-thread message due next (22 Dec 19:39,
# "a message is due: in 1 ms, <class> <method>")
SETTLE_TIMEOUT = (r"error: not settled after \d+ ms(: a frame is wanted"
                  r"|: a message is due: in \d+ ms, [A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+ [A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+)?")
# `ui tree` can be older than the screen: seen live on 0.102.0 (22 Dec), an idle screen kept a tree from before its last
# change, and a new snapshot (a moved rev) kept the old texts. The accessibility nodes (`nodes tree`) showed the screen.
FRESH_S = 10.0  # how long a tree may take to agree with the accessibility nodes before the read fails
LONG_PRESS_MS = 1200  # a still swipe this long opened a long-press menu live (22 Dec); apksim has no long-press command
A11Y_FLAGS = re.compile(r"(?!.*(.).*\1)[vscdfkK]*")  # the flag letters seen live (22 Dec): k checkable, K checked; d seen live, meaning not known
A11Y_CLASS = re.compile(r"[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+")
ROOT = "\x00window"  # the item of a window's own bounds, on both sides
A11Y_BOUNDS = re.compile(r"(-?\d+),(-?\d+),(-?\d+),(-?\d+)")


def a11y_items(answer: str, unseen: list | None = None) -> list | None:
    """The `nodes tree` answer as (id, text, desc, checked, bounds), one per node that has any of them, in order; None
    when it is not in the form seen live on 0.102.0 (22 Dec): records "depth TAB class TAB id TAB flags TAB x1,y1,x2,y2
    TAB text TAB desc TAB", each ended by 0x1E. shortcut: a value with a tab or 0x1E in it breaks the form, so that
    screen never agrees and its read fails. `unseen` gets the positions of items whose node has no v flag."""
    if not answer.endswith("\x1e"):  # a screen always has a root node: an empty answer is no evidence
        return None
    items = []
    for rec in answer[:-1].split("\x1e"):
        f = rec.split("\t")
        if (len(f) != 8 or f[7] or not f[0].isdigit() or not A11Y_CLASS.fullmatch(f[1]) or not A11Y_FLAGS.fullmatch(f[3])
                or ("K" in f[3] and "k" not in f[3]) or not (m := A11Y_BOUNDS.fullmatch(f[4]))):
            return None
        if "v" not in f[3] and (f[5] or f[6]):  # live, a node with no v had an id at most (a card in flight)
            return None
        b = tuple(int(v) for v in m.groups())
        if f[0] == "0":  # a window's root: its bounds are the window's (seen live on a dialog too)
            items.append((ROOT, "", "", None, b))
        item = (f[2], f[5], f[6], ("K" in f[3]) if "k" in f[3] else None)
        if item != ("", "", "", None):
            if "v" not in f[3] and unseen is not None:
                unseen.append(len(items))
            items.append(item + (b,))
    return items


class ApksimScreen:
    """flowrun's Screen over the control channel. shortcut: the command forms are the ones apksim's own scripts write
    (A34); a form apksim refuses comes back as a ScreenError, so a wrong guess fails the flow, never passes it."""

    def __init__(self, call):
        self.call = call
        self.size = (1080, 2400)  # until the first `ui tree` gives the display
        self.display: tuple[int, int] | None = None

    def ok(self, cmd, good: str = "ok"):
        """Only the command's whole known good answer (a regex) counts as done (A34): anything else is an error."""
        line = self.call(cmd)
        if not re.fullmatch(good, line):
            raise flowrun.ScreenError(f"{cmd.split()[0]}: unexpected answer {line[:120]!r}")
        return line

    # what the accessibility nodes do not confirm: a selector on it is UNSUPPORTED here (review r2: an old parent or
    # enabled state could pass); hints are not read at all
    unverified = frozenset({"containsChild", "enabled"})

    def nodes(self) -> list[flowrun.Node]:
        """The screen's elements, only from a tree that agrees with the accessibility nodes read with it: an old tree
        could pass a check on a screen that is gone. A tree that does not agree in FRESH_S fails the read."""
        end = time.monotonic() + FRESH_S
        while True:
            out, items, where, size = self._tree()
            unseen: list = []
            seen = a11y_items(self.call("nodes tree"), unseen)
            # review r3/r4: the accessibility nodes give no display size. The first one is trusted only when a whole
            # window fills it (the app's first screen, seen live); after that it may not change.
            sized = size == self.display if self.display else (ROOT, "", "", None, (0, 0) + size) in items
            if seen == items and sized:
                self.size = self.display = size
                for i in unseen:  # a node the accessibility tree does not call visible (a card in flight, live)
                    out[where[i]] = dataclasses.replace(out[where[i]], bounds=(0, 0, 0, 0))
                return out
            if time.monotonic() > end:
                why = "the accessibility nodes are not in a known form" if seen is None else (
                    f"the display changed from {self.display[0]}x{self.display[1]} to {size[0]}x{size[1]}" if self.display
                    else f"no window fills the display of {size[0]}x{size[1]}") if seen == items else next(
                    (f"node {i}: tree {t!r}, screen {a!r}" for i, (t, a) in enumerate(zip(items, seen)) if t != a),
                    f"{len(items)} nodes in the tree, {len(seen)} on the screen")
                raise flowrun.ScreenError(f"ui tree: it does not agree with the screen's accessibility nodes in {FRESH_S:.0f} s ({why})")
            time.sleep(0.3)

    def _tree(self) -> tuple[list[flowrun.Node], list, list, tuple[int, int]]:
        try:
            tree = json.loads(self.call("ui tree"))
        except ValueError:
            raise flowrun.ScreenError("ui tree: not a tree") from None
        if not isinstance(tree, dict) or not tree.get("windows") or not all(isinstance(w, dict) for w in tree["windows"]):
            raise flowrun.ScreenError("ui tree: no window")  # no window is no screen, never an empty one
        out: list[flowrun.Node] = []
        items: list = []
        where: list = []  # the index in out of each item

        def walk(n: dict, parent: int) -> None:
            sem = n.get("semantics") or {}
            b = n.get("bounds") or [0, 0, 0, 0]
            hidden = n.get("visibility") not in (None, "visible") or n.get("placed") is False
            checked = n.get("checked", sem.get("checked"))
            if checked is None and sem.get("toggle") in ("On", "Off"):  # a Compose switch, seen live 22 Dec
                checked = sem["toggle"] == "On"
            me = len(out)
            if not hidden:
                out.append(flowrun.Node(
                    text=str(n.get("text") or sem.get("text") or ""), desc=str(n.get("desc") or sem.get("desc") or ""),
                    id=str(n.get("resId") or "").rsplit("/", 1)[-1] or str(sem.get("testTag") or ""),
                    bounds=tuple(int(x) for x in b[:4]), clickable=bool(n.get("clickable") or sem.get("clickable")),
                    enabled=n.get("enabled", sem.get("enabled", True)) is not False,
                    checked=checked if isinstance(checked, bool) else None, parent=parent))
                item = (str(n.get("resId") or sem.get("testTag") or ""), str(n.get("text") or sem.get("text") or ""),
                        str(n.get("desc") or sem.get("desc") or ""), out[-1].checked)
                if item != ("", "", "", None):
                    items.append(item + (out[-1].bounds,))
                    where.append(me)
            for k in n.get("children") or []:
                walk(k, me if not hidden else parent)

        disp = tree.get("display")
        try:
            size = (int(disp["width"]), int(disp["height"]))
        except (TypeError, KeyError, ValueError):
            raise flowrun.ScreenError("ui tree: no display size") from None
        if min(size) <= 0:
            raise flowrun.ScreenError(f"ui tree: a display of {size[0]}x{size[1]}")
        # only the windows the accessibility nodes come from: one behind a dialog kept old texts live
        for w in tree["windows"]:
            if w.get("accessible") is True:
                b = w.get("bounds")
                items.append((ROOT, "", "", None, tuple(int(x) for x in b[:4]) if isinstance(b, list) else None))
                where.append(None)
                walk(w, -1)
        w, h = size
        if not any(n.bounds[2] > max(n.bounds[0], 0) and n.bounds[3] > max(n.bounds[1], 0) and n.bounds[0] < w
                   and n.bounds[1] < h for n in out):  # a real screen has a root on the display
            raise flowrun.ScreenError("ui tree: no element on the display")
        return out, items, where, size

    def tap(self, x, y, long=False):
        self.ok(f"swipe {x} {y} {x} {y} {LONG_PRESS_MS}" if long else f"tap {x} {y}")
        self.settle()

    def swipe(self, x1, y1, x2, y2, ms):
        self.ok(f"swipe {x1} {y1} {x2} {y2} {ms}")
        self.settle()

    def settle(self):
        """The app is quiet again; a screen that keeps moving (a card flight) is not an error. Only the timeout itself,
        whole, with a reason seen live on 0.102.0 (22 Dec) is forgiven: any other answer fails."""
        try:
            line = self.call("settle 3000 300")
            ok = re.fullmatch(r"settled in \d+ ms", line) or re.fullmatch(SETTLE_TIMEOUT, line)
        except flowrun.ScreenError as e:
            line = str(e)  # the Channel raises on an "error: ..." line, whole
            ok = re.fullmatch(SETTLE_TIMEOUT, line)
        if not ok:
            raise flowrun.ScreenError(f"settle: unexpected answer {line[:120]!r}")

    def type(self, text):
        self.ok("type " + text)

    def key(self, name):
        self.ok("back" if name == "back" else "home" if name == "home" else "key " + name.upper().replace(" ", "_"))
        self.settle()

    def hide_keyboard(self):
        raise flowrun.Unsupported("hideKeyboard: no apksim command for it is known yet")

    app = ""

    def launch(self, app, stop, clear, arguments):
        if clear or arguments:
            raise flowrun.Unsupported("launchApp clearState or arguments: no apksim form for them is known yet (A36)")
        if not self.app or app != self.app:
            raise flowrun.Unsupported(f"launchApp {app}: the simulator runs only {self.app}")
        if not stop:
            raise flowrun.Unsupported("launchApp stopApp: false: apksim can only restart the app")
        # apksim 0.102.0 answers "ok, <the activity it started>" (seen live 22 Dec); only that whole form counts
        self.ok("restart", r"ok, [A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+")
        self.settle()  # the old screen can answer for a moment after a restart
        self.nodes()

    def stop(self, app):
        raise flowrun.Unsupported("stopApp: apksim's stop ends the instance, not only the app")

    def shot(self, path):
        self.ok(f"shot {path}")


class ApksimDriver(Driver):
    log_delay_s = 1.0
    simulator = True  # the runner refuses a set's hooks on it

    def __init__(self, apk: Path, work: Path, timeout_s: int = 3600):
        self.apk, self.work, self.timeout_s = Path(apk), Path(work), timeout_s
        self.proc: subprocess.Popen | None = None
        self.tmp: Path | None = None
        self.log: Path | None = None
        self.channel: Channel | None = None
        self.screen: ApksimScreen | None = None
        self.app = ""
        self.owner = f"journeys-{uuid.uuid4().hex[:12]}"

    # -- the instance

    def start(self, app_id: str, serial: str | None = None) -> None:
        if not self.apk.is_file():
            raise DriverError(f"apksim: no APK at {self.apk}")
        if why := memory_ok():
            raise DriverError(f"apksim not started: {why}")
        state = apksim_state()
        if len(running := instances(state)) >= MAX_INSTANCES:
            raise DriverError(f"apksim not started: {len(running)} instances run already (at most {MAX_INSTANCES})")
        self.app = app_id
        self.work.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="journeys-apksim-"))  # apksim's sandbox cannot read every folder
        copy = self.tmp / f"{self.owner}.apk"
        shutil.copyfile(self.apk, copy)
        skip = []
        with zipfile.ZipFile(copy) as z:  # shortcut: apksim 0.102.0 cannot load this 3D library; 3D is never tested
            if any(n.endswith("libfilament-jni.so") for n in z.namelist()):
                skip = ["--skip-library", "filament-jni"]
        self.log = self.work / f"{self.owner}.log"
        env = {**os.environ, "APKSIM_STANDBY": "0", "APKSIM_OWNER": self.owner}
        cmd = ["apksim", "--headless", "--no-network", "--fresh", "--timeout", str(self.timeout_s), "--control", "auto",
               "--jvm", "-Dapksim.audio=false", *skip, str(copy)]
        with open(self.log, "wb") as out:
            self.proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                         start_new_session=True)  # its own group: stop() ends this instance only
        try:
            port = self._wait_ready(state)
            self.channel = Channel(port)
            self.screen = ApksimScreen(self.channel)
            self.screen.app = app_id
        except BaseException:
            self.stop()
            raise

    def _wait_ready(self, state: Path) -> int:
        end = time.monotonic() + FIRST_FRAME_S
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise DriverError(f"apksim stopped before the app's first frame: see {self.log}")
            mine = [i for i in instances(state) if i["owner"] == self.owner and i["port"]]
            if mine and "first-frame" in self.log.read_text(errors="replace"):
                return mine[0]["port"]
            time.sleep(1)
        raise DriverError(f"apksim: no first frame in {FIRST_FRAME_S} s: see {self.log}")

    def stop(self) -> None:
        if self.channel:
            self.channel.close()
            self.channel = None
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(20)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
            self.tmp = None

    def _screen(self) -> ApksimScreen:
        if self.screen is None:
            raise DriverError("apksim is not started")
        return self.screen

    # -- the Driver interface

    def look(self) -> Screen:
        try:
            nodes = self._screen().nodes()
        except (flowrun.ScreenError, ValueError) as e:
            raise DriverError(f"apksim: the screen cannot be read: {e}") from None
        els = [Element(f"e{i}", kind_of("", n.clickable, n.text or n.desc), n.text or n.desc, n.id)
               for i, n in enumerate(nodes) if n.text or n.desc or n.clickable]
        return Screen(els, header=f"apksim {self.app}")

    def do(self, commands: list) -> CommandResult:
        f = flowrun.Flow(self._screen(), self.app, {}, self.timeout_s, slow=SLOW)
        try:
            for c in commands:
                f._one(c)
        except flowrun.Unsupported as e:
            return CommandResult(False, f"UNSUPPORTED: {e}")
        except (flowrun.FlowFailed, flowrun.ScreenError) as e:
            return CommandResult(False, str(e))
        return CommandResult(True)

    def run_flow(self, path: Path, env: dict[str, str], timeout_s: int, fill: dict[str, str] | None = None) -> CommandResult:
        if fill:  # the fill points are measured on a phone; this screen is not that phone
            return CommandResult(False, "UNSUPPORTED: fill values are device points, not points on the simulator")
        r = flowrun.run(self._screen(), path, self.app, env, timeout_s, shots=self.work, slow=SLOW)
        return CommandResult(r.ok, r.message)

    def screenshot(self, path: Path) -> Path | None:
        try:
            self._screen().shot(path)
            return path if path.exists() else None
        except (flowrun.ScreenError, DriverError):
            return None

    def app_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def foreground_app(self) -> str | None:
        return self.app if self.app_alive() else None

    def errors_mark(self) -> int:
        return self.log.stat().st_size if self.log and self.log.exists() else 0

    def app_errors(self, since, packages: set[str]) -> str:
        if not self.log or not self.log.exists():
            raise DriverError("apksim: no log to read crashes from")
        with open(self.log, "rb") as f:
            f.seek(since if isinstance(since, int) else 0)
            text = f.read().decode("utf-8", "replace")
        hits = [ln for ln in text.splitlines() if CRASH.search(ln)]
        if not self.app_alive():
            hits.append("the apksim instance stopped")
        return "\n".join(hits)

    def crash_log(self) -> str:
        return self.app_errors(0, {self.app})

    def build(self) -> dict:
        """The APK file's own sha: a simulator run never counts as device proof (report.py), whatever its build."""
        h = hashlib.sha256()
        with open(self.apk, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return {"version_name": None, "version_code": None, "sha256": h.hexdigest()}

    def is_emulator(self) -> bool:
        return True
