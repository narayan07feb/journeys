"""What every real Android driver reads through adb, read-only: screenshot, process, focus, crashes."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .base import Driver, DriverError, focused_package


_STAMP = re.compile(r"\s*(\d+\.\d+)\s")  # logcat -v epoch
_EVENT = re.compile(r"\sam_(?:crash|anr)\s*:\s*\[([^\]]*)")  # [user, pid, process or package, flags, ...]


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
        m = re.match(rb"\d+(\.\d+)?", p.stdout.strip())  # an old `date` has no %N: the whole second
        if p.returncode != 0 or not m:
            raise DriverError("the device clock could not be read")
        return float(m.group(0))

    def _log_rows(self, buffer: str) -> list[tuple[float, str]]:
        """(time, line) of a log buffer, oldest first. Read-only: no -c, no -G."""
        p = self._adb("logcat", "-d", "-b", buffer, "-v", "threadtime", "-v", "epoch")
        if p.returncode != 0:
            raise DriverError(f"the {buffer} log could not be read: {p.stderr.decode(errors='replace').strip()[:200]}")
        return [(float(m.group(1)), ln) for ln in p.stdout.decode(errors="replace").splitlines()
                if (m := _STAMP.match(ln))]

    def app_errors(self, since: float, packages: set[str]) -> str:
        """Android writes am_crash (Java and native) and am_anr to the events log."""
        rows = self._log_rows("events")
        hits = []
        for t, ln in rows:
            m = _EVENT.search(ln) if t >= since else None
            fields = m.group(1).split(",") if m else []
            if len(fields) > 2 and fields[2].strip().split(":")[0] in packages:  # pkg:process is the app too
                hits.append(ln.strip())
        if hits:
            try:
                trace = "\n".join(ln for t, ln in self._log_rows("crash") if t >= since)
            except DriverError as e:  # the crash itself is certain
                trace = f"({e})"
            return "\n".join(hits)[:2000] + "\n" + trace[:6000]
        if not rows or rows[0][0] > since:
            raise DriverError("the events log does not go back to the journey's start")
        return ""

    def is_emulator(self) -> bool:
        if (self.serial or "").startswith("emulator-"):
            return True
        return self._adb("shell", "getprop", "ro.kernel.qemu").stdout.strip() == b"1"
