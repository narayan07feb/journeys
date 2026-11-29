"""Drives a device through upstream Speedrun's session commands (`session start`, `look`, `do`).

Speedrun keeps its state under $HOME/.speedrun. We run it with HOME set to a folder of our own,
so its sessions, logs and update checks stay out of the user's real home.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

from ..actions import Dumper
from .adb import AdbDriver
from .base import CommandResult, DriverError, Element, Screen, changes_allowed

_LINE = re.compile(r'^(@\d+)\s+(\S+)(.*)$')
_TOKEN = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|#(\S+)|(\w+)="(?:[^"\\]|\\.)*"|(\S+))')
_ESC = re.compile(r'\\(.)')


class _FlowDumper(Dumper):
    """Speedrun's own YAML reader ends a quoted text at a line break and reads only the escapes
    0 b t n f r e " \\ (and \\x, \\u, \\U): a text with any character that is not printable goes in double
    quotes on one line, each such character as one of those escapes."""
    ESCAPE_REPLACEMENTS = {c: e for c, e in Dumper.ESCAPE_REPLACEMENTS.items() if e in '0btnfre"\\'}

    def ignore_aliases(self, data):  # Speedrun refuses anchors and aliases
        return True


_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # command and field names: tapOn, text, index, ...
_REF = re.compile(r"@(?=\d)")  # `speedrun do` swaps @<digits> outside quotes for a look ref, before reading the YAML
_FlowDumper.add_representer(str, lambda d, v: d.represent_scalar(
    "tag:yaml.org,2002:str", v, style=None if v.isprintable() and not _REF.search(v) else '"'))


# Speedrun runs ${...} as JavaScript when a } comes before the next $, and keeps \${...} as text without the \
_JS = re.compile(r"\$\{(?=[^$]*\})")
_OPEN = re.compile(r"\$\{[^$}]*\Z")  # no } and no $ after it: the next field in its log line may close it


def _safe(x):
    if isinstance(x, str):
        if half := next((c for c in x if "\ud800" <= c <= "\udfff"), None):
            raise ValueError(f"{x!r}: Speedrun cannot take a UTF-16 surrogate (U+{ord(half):04X})")
        if _OPEN.search(x):
            raise ValueError(f"{x!r}: Speedrun runs ${{...}} as JavaScript, and a ${{ with no }} or $ after it may run "
                             "from its log line, which joins the fields. Type it in two parts (\"$\", then \"{...\"), "
                             "or in a regex write [$]{")
        return _JS.sub(r"\\${", x)
    if isinstance(x, dict):
        for k in x:
            if not (isinstance(k, str) and _KEY.fullmatch(k)):
                raise ValueError(f"{k!r}: a command or field name for Speedrun is a word of letters, digits and _ "
                                 "(up to 64), like tapOn")
        return {k: _safe(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_safe(v) for v in x]
    return x


def flow(commands: list) -> str:
    """The flow text for `speedrun do`, read back unchanged by Speedrun: ASCII only (any locale), one line per
    text, no @<digit> it would take for a look ref (as \\x40 in double quotes), and no ${...} it would run as
    JavaScript (as \\${...}). ValueError for a text with a UTF-16 surrogate, which no flow can carry, or with a
    ${ and no } or $ after it, and for a key that is not a plain word."""
    text = yaml.dump(_safe(commands), Dumper=_FlowDumper, sort_keys=False, allow_unicode=False, width=math.inf)
    return _REF.sub(r"\\x40", text)  # every @<digit> is in a double-quoted text, where \x40 reads as @


def _unquote(s: str) -> str:
    return _ESC.sub(lambda m: "\n" if m.group(1) == "n" else m.group(1), s)


def parse_look(text: str) -> Screen:
    """Parse `speedrun look`: a header line, then `@ref Kind "text" #id key="v" state...` per element."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    header = lines[0] if lines and not lines[0].startswith("@") else ""
    elements = []
    for ln in lines:
        m = _LINE.match(ln)
        if not m:
            continue
        ref, kind, rest = m.groups()
        label, id_, state = "", "", []
        for q, hid, _attr, word in _TOKEN.findall(rest):
            if q and not label:
                label = _unquote(q)
            elif hid:
                id_ = hid
            elif word:
                state.append(word)
        elements.append(Element(ref, kind, label, id_, tuple(state)))
    return Screen(elements, header)


def find_speedrun(repo_root: Path | None = None) -> str | None:
    """$JOURNEYS_SPEEDRUN, then third_party/speedrun/<version>/speedrun (newest), then PATH.

    A PATH speedrun under ~/.speedrun is skipped: that folder may hold a patched build."""
    env = os.environ.get("JOURNEYS_SPEEDRUN")
    if env:
        return env if os.access(env, os.X_OK) and Path(env).is_file() else None
    root = repo_root or Path(__file__).resolve().parents[2]
    found = sorted((root / "third_party" / "speedrun").glob("*/speedrun"))
    if found:
        return str(found[-1])
    on_path = shutil.which("speedrun")
    if on_path and Path("~/.speedrun").expanduser() not in Path(on_path).resolve().parents:
        return on_path
    return None


class SpeedrunDriver(AdbDriver):
    def __init__(self, binary: str | None, home: Path, timeout_s: int = 120, animations: str = "normal",
                 allow_changes="emulator"):
        if not binary:
            raise DriverError("speedrun not found: run `journeys setup`, or set JOURNEYS_SPEEDRUN")
        if animations not in ("off", "fast", "normal", "default"):
            raise DriverError(f"animations is off, fast, normal or default, not {animations}")
        self.bin, self.home, self.timeout, self.animations = binary, Path(home), timeout_s, animations
        self.allow_changes = allow_changes  # pack.yaml devices.allow_settings_changes
        self.home.mkdir(parents=True, exist_ok=True)
        self.serial: str | None = None
        self.app = ""
        self.started = False

    def _env(self) -> dict[str, str]:
        env = {**os.environ, "HOME": str(self.home), "SPEEDRUN_NO_UPDATE_CHECK": "1"}
        keys = Path("~/.android").expanduser()  # adb started from here still needs the user's keys
        if keys.is_dir():
            env.setdefault("ADB_VENDOR_KEYS", str(keys))
        return env

    def _sr(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.bin, *args], input=stdin, capture_output=True, text=True,
                                  env=self._env(), timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DriverError(f"speedrun {args[0]}: {e}") from None

    def _guard_shared_device(self) -> None:
        """Speedrun's session start changes a device in ways a shared phone must not see: it turns on
        its accessibility service on Android 13+, deletes other speedrun-agent builds from
        /data/local/tmp, force-stops a running Maestro driver and writes the animation scales.
        Refuse instead (reads only)."""
        sh = lambda cmd: self._adb("shell", cmd).stdout.decode(errors="replace").strip()  # read-only
        why = []
        sdk = sh("getprop ro.build.version.sdk")
        if not sdk.isdigit():  # an unreadable device is not a device known to be safe
            raise DriverError(f"cannot read the device (getprop gave {sdk!r}); it may not change, so Speedrun "
                              "does not start")
        if sdk.isdigit() and int(sdk) >= 33:
            why.append(f"Android SDK {sdk}: Speedrun turns on its accessibility service for the session")
        if apks := sh("ls /data/local/tmp/speedrun-agent-*.apk 2>/dev/null"):
            why.append(f"Speedrun deletes other agent builds: {' '.join(apks.split())}")
        if sh("pidof dev.mobile.maestro dev.mobile.maestro.test"):
            why.append("a Maestro driver is running; Speedrun would stop it")
        # Speedrun writes the three animation scales at session start: allowed only as a no-op, when
        # the pack asks for normal (1) and the device already reads 1 for each
        names = ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")
        scales = [sh(f"settings get global {n}") for n in names]
        if self.animations != "normal":
            why.append(f"devices.animations {self.animations} would change the animation scales")
        elif any(v not in ("1", "1.0", "null", "") for v in scales):
            why.append(f"the animation scales read {' '.join(scales)}; Speedrun would set them to 1")
        if why:
            raise DriverError("this device is not allowed to change (pack.yaml devices.allow_settings_changes): "
                              + "; ".join(why))

    def start(self, app_id: str, serial: str | None = None) -> None:
        self.app, self.serial = app_id, serial
        if not changes_allowed(self.allow_changes, self, serial):
            self._guard_shared_device()
        # "normal" by default: Speedrun writes the animation scales at 1, which a shared device keeps
        # anyway; "off" (Speedrun's own default) is faster but changes a device setting for the run.
        args = ["session", "start", "--app", app_id, "--platform", "android", "--animations", self.animations]
        if serial:
            args += ["--device", serial]
        try:
            p = self._sr(*args)
        except BaseException:  # stopped mid-start (Ctrl-C, SIGTERM): never leave a half-open session
            try:
                self._sr("session", "stop")
            except DriverError:
                pass
            raise
        if p.returncode != 0:
            raise DriverError(f"speedrun session start failed: {(p.stderr or p.stdout).strip()[-500:]}")
        self.started = True

    def look(self) -> Screen:
        p = self._sr("look")
        if p.returncode != 0:
            raise DriverError(f"speedrun look failed: {(p.stderr or p.stdout).strip()[-300:]}")
        return parse_look(p.stdout)

    def do(self, commands: list) -> CommandResult:
        try:
            text = flow(commands)
        except ValueError as e:
            return CommandResult(False, str(e))
        p = self._sr("do", "-", stdin=text)
        out = (p.stdout + p.stderr).strip()
        if p.returncode == 0:
            return CommandResult(True, out)
        failed = [ln for ln in out.splitlines() if ln.startswith("FAILED") or ln.startswith("  ")]
        return CommandResult(False, "\n".join(failed[:4]) or out[-500:])

    def stop(self) -> None:
        if self.started:
            self._sr("session", "stop")
            self.started = False
