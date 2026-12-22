"""What every real Android driver reads through adb, read-only: screenshot, process, focus, crashes."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
import shlex
import subprocess
from pathlib import Path

from ..results import mask
from .base import Driver, DriverError, focused_package


_STAMP = re.compile(r"\s*(\d+\.\d+)\s+\d+\s+\d+\s+[VDIWEFAS]\s")  # logcat -v threadtime -v epoch: time pid tid level
# am_crash: [pid, user, process, flags, ...], am_anr: [user, pid, package, flags, ...]; logcat prints the tag's
# number when it has no name for it.
_EVENT = re.compile(r"\s(?:(am_crash|\[30039\])|am_anr|\[30008\])\s*:\s*(.*)")
# am_proc_start: [user, pid, uid, process, type, {package/component}]. A helper process the app starts (a WebView
# renderer) has another package's name but the app's component, and its crash writes no am_crash.
_START = re.compile(r"\s(?:am_proc_start|\[30014\])\s*:\s*\[(.*)\]")


def _pid(line: str) -> str:
    return line.split()[1]  # a row of _log_rows: time, pid, tid, ...


def same_build(adb: list[str], app: str, apk: Path, cwd: Path) -> bool:
    """The app on the device is this very APK file (read-only). `adb`: the command up to its subcommand. False when
    it cannot tell, also for an app in split APKs."""
    def shell(cmd: str) -> str:
        p = subprocess.run([*adb, "shell", cmd], cwd=cwd, capture_output=True, text=True, timeout=60)
        return p.stdout.strip() if p.returncode == 0 else ""
    try:
        paths = shell(f"pm path {shlex.quote(app)}").splitlines()
        if len(paths) != 1 or not paths[0].startswith("package:/"):
            return False
        path = paths[0].removeprefix("package:")
        got = shell(f"sha256sum {shlex.quote(path)}")
        with open(apk, "rb") as f:
            return got == f"{hashlib.file_digest(f, 'sha256').hexdigest()}  {path}"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


class AdbDriver(Driver):
    serial: str | None = None
    log_delay_s = 1.0
    app: str = ""

    def _adb(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        serial = ["-s", self.serial] if self.serial else []
        try:
            return subprocess.run(["adb", *serial, *args], capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DriverError(f"adb {args[0]}: {e}") from None

    def global_setting(self, name: str, value: str | None = None) -> str:
        """Read an Android global setting over adb; with value, set it and return the old one.
        Callers check pack.yaml devices.allow_settings_changes first."""
        old = self._adb("shell", "settings", "get", "global", name).stdout.decode().strip()
        if value is not None:
            if self._adb("shell", "settings", "put", "global", name, value).returncode != 0:
                raise DriverError(f"could not set {name}")
        return old

    def screenshot(self, path: Path) -> Path | None:
        p = self._adb("exec-out", "screencap", "-p")
        if p.returncode != 0 or not p.stdout.startswith(b"\x89PNG"):
            return None
        path.write_bytes(p.stdout)
        return path

    def app_alive(self) -> bool:
        p = self._adb("shell", "pidof", self.app)
        if p.returncode != 0 and p.stderr.decode(errors="replace").lstrip().startswith("error:"):
            raise DriverError(f"adb: {p.stderr.decode(errors='replace').strip()[:200]}")  # the link, not the app
        return p.returncode == 0

    def foreground_app(self) -> str | None:
        return focused_package(self._adb("shell", "dumpsys", "window").stdout.decode(errors="replace"))

    def crash_log(self) -> str:
        p = self._adb("logcat", "-d", "-b", "crash", "-t", "60")  # read-only: no -c, no -G
        return p.stdout.decode(errors="replace")[-4000:] if p.returncode == 0 else ""

    def errors_mark(self) -> float:
        p = self._adb("shell", "date", "+%s.%N")
        m = re.match(rb"\d+(\.\d{1,3})?", p.stdout.strip())  # whole ms, as logcat prints; an old `date` has no %N
        if p.returncode != 0 or not m:
            raise DriverError("the device clock could not be read")
        return float(m.group(0))

    def _log_rows(self, buffer: str) -> list[tuple[float, str]]:
        """(time, line) of a log buffer, oldest first. Read-only: no -c, no -G."""
        p = self._adb("logcat", "-d", "-b", buffer, "-v", "threadtime", "-v", "epoch", "*:V")  # never ANDROID_LOG_TAGS
        if p.returncode != 0:
            raise DriverError(f"the {buffer} log could not be read: {p.stderr.decode(errors='replace').strip()[:200]}")
        rows = []
        for ln in p.stdout.decode(errors="replace").replace("\r\n", "\n").split("\n"):  # never other line breaks
            if m := _STAMP.match(ln):
                rows.append((float(m.group(1)), ln))
            elif ln.strip() and not ln.startswith("--------- "):  # a log that cannot be read is no proof of no crash
                raise DriverError(f"the {buffer} log has a line that cannot be read")
        return rows

    def app_errors(self, since: float, packages: set[str]) -> str:
        """Android writes am_crash (Java and native) and am_anr to the events log. A crash of a helper process the
        app started (a WebView renderer) writes none: crash log lines that name that helper count."""
        rows = self._log_rows("events")
        hits, pids, procs, cut, record, helpers = [], set(), {}, False, None, set()
        for t, ln in rows:
            if s := _START.search(ln):  # all of the log: the helper may have started before the journey
                f = [x.strip() for x in s.group(1).split(",")]
                if len(f) >= 6 and f[5].strip("{} ").split("/")[0] in packages and f[3].split(":")[0] not in packages:
                    helpers.add((f[1], f[3]))  # shortcut: a start record the log cut is not read; its crash is missed
                continue
            m = _EVENT.search(ln) if t >= since else None
            if not m:
                continue
            if not m.group(2).startswith("[") and ln[:m.start()] == record:
                continue  # the next line of that record's message: same time, pid and tid, the tag again
            record = ln[:m.start()]
            fields = [f.strip() for f in m.group(2).removeprefix("[").split(",")]
            if len(fields) < 4:  # the line was cut: whose crash it is cannot be told
                cut = True
            elif fields[2].split(":")[0] in packages:  # pkg:process is the app too
                hits.append(ln.strip())
                pid = fields[0 if m.group(1) else 1]
                pids.add(pid)
                procs[pid] = fields[2]
        crash, error, helper_lines = [], None, []
        if hits or helpers:
            try:
                crash = [(t, ln) for t, ln in self._log_rows("crash") if t >= since]
            except DriverError as e:
                if not hits:
                    raise  # a helper may have crashed: cannot tell
                error = e
        for t, ln in crash:  # a Java crash names its process, a native one its dump: `>>> name <<<`
            name = next((h for pid, h in helpers if re.search(rf"Process: {re.escape(h)}, PID: {pid}$", ln.rstrip())
                         or f">>> {h} <<<" in ln and re.search(rf"\bpid: {pid},", ln)), None)  # its name and its pid
            if name:  # the record: the lines of that process at that very time
                key = (_pid(ln), ln.split()[0])
                hits.append(f"crash of the app's helper process {name}, no am_crash")
                helper_lines += [x for _, x in crash if (_pid(x), x.split()[0]) == key and x not in helper_lines]
        if hits:
            trace = f"({error})" if error else "\n".join(
                [self._trace([ln for _, ln in crash], pids, packages)] + helper_lines)
            # a native stack is logged by a dump process that names the pid
            if missing := {p for p in pids if p not in {_pid(ln) for ln in trace.split(chr(10)) if ln.strip()[:1].isdigit()}  # rows split only at \n
                           and f"pid: {p}," not in trace}:
                trace += self._dropbox({p: procs[p] for p in missing}, since)  # this device cut those lines
            return mask("\n".join(dict.fromkeys(hits)))[:2000] + "\n" + mask(trace)[:6000]  # masked before the cut
        if cut:
            raise DriverError("the events log has a crash record that cannot be read")
        if not rows or rows[0][0] > since:
            raise DriverError("the events log does not go back to the journey's start")
        return ""

    @staticmethod
    def _trace(crash: list[str], pids: set[str], packages: set[str]) -> str:
        """The app's own stack traces, never another app's. A Java trace is logged by the crashed process, a
        native one by a helper process that names it (>>> pkg <<<)."""
        by_pid: dict[str, list[str]] = {}
        for ln in crash:
            by_pid.setdefault(_pid(ln), []).append(ln)
        return "\n".join(ln for pid, lines in by_pid.items() for ln in lines if pid in pids or any(
            f">>> {p}{end}" in x for x in lines for p in packages for end in (" ", ":")))

    def _dropbox(self, procs: dict[str, str], since: float) -> str:
        """The stack Android kept in its dropbox for these crashed processes (pid -> process), when the device cut
        their lines from the crash log: only an entry with that pid and that process, written since the start."""
        out = []
        for tag in ("data_app_crash", "data_app_native_crash", "data_app_anr"):
            try:
                p = self._adb("shell", "dumpsys", "dropbox", "--print", tag)  # read-only
            except DriverError as e:  # the crash itself is certain; keep what was found
                out.append(f"(the dropbox's {tag} could not be read: {e})")
                continue
            if p.returncode != 0:
                continue
            for e in re.split(r"^=+\s*$", p.stdout.decode(errors="replace").replace("\r", ""), flags=re.M):
                pid = re.search(r"^PID: (\d+)\s*$", e, re.M)
                proc = re.search(r"^Process: (\S+)\s*$", e, re.M)
                stamp = re.search(r"^Timestamp: (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{1,6}[+-]\d{4})\s*$", e, re.M)
                if not (pid and proc and stamp) or procs.get(pid.group(1)) != proc.group(1):
                    continue
                try:
                    at = datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M:%S.%f%z").timestamp()
                except ValueError:
                    continue
                if at >= since:
                    out.append(f"(from the dropbox, {tag})\n" + e.strip())
        return "\n" + "\n".join(out) if out else ""

    def build(self) -> dict:
        """Read-only. The sha is of the installed APK file; an app in split APKs has no single one."""
        def shell(*args: str) -> str:
            try:
                p = self._adb("shell", *args)
            except (DriverError, ValueError):  # one read that fails (a path with a NUL) leaves the others
                return ""
            return p.stdout.decode(errors="replace") if p.returncode == 0 else ""
        app = shlex.quote(self.app)
        # a block under "Hidden system packages" is the factory version, not the installed app
        dump = shell("dumpsys", "package", app).split("Hidden system packages:")[0]
        m = re.search(rf"^  Package \[{re.escape(self.app)}\].*\n((?:   .*\n?)*)", dump, re.M)
        block = m.group(1) if m else ""
        code = re.search(r"^ +versionCode=(\d{1,19})(?!\S)", block, re.M)
        name = re.search(r"^ +versionName=(?!null\s*$)(.*\S)", block, re.M)
        paths = shell("pm", "path", app).strip().splitlines()
        sha = None
        if len(paths) == 1 and paths[0].startswith("package:/"):
            path = paths[0].strip().removeprefix("package:")
            sha = re.fullmatch(rf"([0-9a-f]{{64}})  {re.escape(path)}", shell("sha256sum", shlex.quote(path)).strip())
        return {"version_name": name.group(1).strip() if name else None,
                "version_code": int(code.group(1)) if code else None, "sha256": sha.group(1) if sha else None}

    def is_emulator(self) -> bool:
        if (self.serial or "").startswith("emulator-"):
            return True
        return self._adb("shell", "getprop", "ro.kernel.qemu").stdout.strip() == b"1"
