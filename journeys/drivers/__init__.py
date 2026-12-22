"""Drivers: each one reads the screen and runs flow commands on a device. Pick one per pack."""
from __future__ import annotations

import shutil

DEVICE_DRIVERS = ("maestro", "speedrun", "appium")  # the team's own tools: only their results are device results
SIMULATORS = ("apksim",)  # the app in a simulator on this computer: its results are never device proof
DRIVERS = (*DEVICE_DRIVERS, *SIMULATORS, "fake")
TOOLS = ", ".join(DEVICE_DRIVERS)  # the team tools, for messages: "maestro, speedrun, appium"


def availability(only: str | None = None) -> dict[str, str | None]:
    """Each driver (or only one): None when it can run here, else what is missing. The appium
    check asks the server over the network, so a run checks only the driver it uses."""
    from .appium import reachable
    from .speedrun import find_speedrun
    adb = None if shutil.which("adb") else "adb is not on PATH"  # apksim needs none: it never uses adb
    checks = {
        "maestro": lambda: adb or (None if shutil.which("maestro") else "maestro is not on PATH"),
        "speedrun": lambda: adb or (None if find_speedrun() else "speedrun not found: run `journeys setup`"),
        "appium": lambda: adb or reachable(),
        "apksim": lambda: None if shutil.which("apksim") else "apksim is not on PATH (brew install apksim)",
        "fake": lambda: None,
    }
    return {k: check() for k, check in checks.items() if only in (None, k)}
