"""The apksim driver: the app's APK in the apksim simulator on this computer, headless, with no network and no adb.

Its results are simulator results, never device proof (report.py keeps them in their own column). It runs a team's
Maestro flow files with flowrun.py, which says UNSUPPORTED for what it cannot do. It starts its own instance, finds it
by a unique owner name, and stops only that one.
"""
from __future__ import annotations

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
SETTLE_TIMEOUT = (r"error: not settled after (\d+) ms(: a frame is wanted"
                  r"|: a message is due: in \d+ ms, [A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+ [A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+)?")
# `ui tree` can be older than the screen: seen live on 0.102.0 (22 Dec), an idle screen kept a tree from before its last
# change, and a new snapshot (a moved rev) kept the old texts. The accessibility nodes (`nodes tree`) showed the screen,
# so the elements come from them alone (as Maestro reads the accessibility tree on a phone); `ui tree` gives only the
# display size.
LONG_PRESS_MS = 1200  # a still swipe this long opened a long-press menu live (22 Dec); apksim has no long-press command
A11Y_FLAGS = re.compile(r"(?!.*(.).*\1)[vscdfkK]*")  # the flag letters seen live (22 Dec): v visible, k checkable, K checked; s c d f seen, not used
A11Y_CLASS = re.compile(r"[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+")
A11Y_BOUNDS = re.compile(r"(-?\d+),(-?\d+),(-?\d+),(-?\d+)")


def settle_timed_out(line: str) -> bool:
    """The whole timeout answer of `settle 3000 300`, after the full 3000 ms (review r6: an early one is not forgiven)."""
    return bool((m := re.fullmatch(SETTLE_TIMEOUT, line)) and int(m.group(1)) >= 3000)


def a11y_nodes(answer: str) -> list[flowrun.Node] | None:
    """The `nodes tree` answer as flowrun nodes, in order, with parents from the depths; None when it is not in the form
    seen live on 0.102.0 (22 Dec): records "depth TAB class TAB id TAB flags TAB x1,y1,x2,y2 TAB text TAB desc TAB",
    each ended by 0x1E, the first at depth 0. A node without the v flag gets no bounds (not visible). shortcut: apksim does not
    escape a tab or 0x1E in a text; most such texts break the form and fail the read, but a text built as whole records
    would read as nodes (review r6). The apps under test are our own; upgrade if apksim gets an escaped form."""
    if not answer.endswith("\x1e"):  # a screen always has a root node: an empty answer is no screen
        return None
    out: list[flowrun.Node] = []
    stack: list[int] = []  # the index of the last node at each depth
    for rec in answer[:-1].split("\x1e"):
        f = rec.split("\t")
        if (len(f) != 8 or f[7] or not (f[0].isascii() and f[0].isdigit()) or int(f[0]) > len(stack) or not A11Y_CLASS.fullmatch(f[1])
                or not A11Y_FLAGS.fullmatch(f[3]) or ("K" in f[3] and "k" not in f[3]) or not (m := A11Y_BOUNDS.fullmatch(f[4]))):
            return None
        depth = int(f[0])
        del stack[depth:]
        out.append(flowrun.Node(
            text=f[5], desc=f[6], id=re.sub(r"^[A-Za-z_][\w.]*:id/", "", f[2]), parent=stack[-1] if stack else -1,  # an id without its package
            bounds=tuple(int(v) for v in m.groups()) if "v" in f[3] else (0, 0, 0, 0),
            checked=("K" in f[3]) if "k" in f[3] else None))
        stack.append(len(out) - 1)
    return out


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

    # what the accessibility nodes do not give: a selector on it is UNSUPPORTED here (the enabled state; a parent
    # match has no live test yet); hints are not read at all
    unverified = frozenset({"containsChild", "enabled"})

    def nodes(self) -> list[flowrun.Node]:
        """The screen's elements, from the accessibility nodes alone: `ui tree` can show a screen that is gone."""
        try:
            disp = json.loads(self.call("ui tree")).get("display")
            size = (int(disp["width"]), int(disp["height"]))
        except (ValueError, AttributeError, TypeError, KeyError):
            raise flowrun.ScreenError("ui tree: no display size") from None
        if min(size) <= 0:
            raise flowrun.ScreenError(f"ui tree: a display of {size[0]}x{size[1]}")
        out = a11y_nodes(self.call("nodes tree"))
        if out is None:
            raise flowrun.ScreenError("nodes tree: not in a known form")
        w, h = size
        # review r5: a display size that does not hold every visible node is an old one; a smaller one would hide nodes
        if bad := next((n for n in out if n.bounds != (0, 0, 0, 0) and not (
                0 <= n.bounds[0] <= n.bounds[2] <= w and 0 <= n.bounds[1] <= n.bounds[3] <= h)), None):
            raise flowrun.ScreenError(f"ui tree: a display of {w}x{h} does not hold the visible node at {bad.bounds}")
        if not any(n.bounds[2] > n.bounds[0] and n.bounds[3] > n.bounds[1] for n in out):  # a real screen shows something
            raise flowrun.ScreenError("nodes tree: no visible element")
        # review r6: a larger old display would aim point taps wrong. It is trusted once, when the first screen's
        # largest window fills it (the app's first screen, seen live), and may not change after.
        if self.display is None:
            roots = [n.bounds for n in out if n.parent == -1 and n.bounds != (0, 0, 0, 0)]
            if max(roots, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None) != (0, 0) + size:
                raise flowrun.ScreenError(f"ui tree: no window fills the display of {w}x{h} on the first screen")
            self.display = size
        elif size != self.display:
            raise flowrun.ScreenError(f"ui tree: the display changed from {self.display[0]}x{self.display[1]} to {w}x{h}")
        self.size = size
        return out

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
            ok = re.fullmatch(r"settled in \d+ ms", line) or settle_timed_out(line)
        except flowrun.ScreenError as e:
            line = str(e)  # the Channel raises on an "error: ..." line, whole
            ok = settle_timed_out(line)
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
