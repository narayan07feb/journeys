"""Maestro flows <-> neutral journeys, so a team that uses Maestro keeps its own flows and runner.

Export writes a flow that the team's `maestro test` runs. Import turns a flow into a draft journey;
what has no neutral word is listed, never guessed.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from ..actions import (ESCAPED_SCRIPT, KEYS, META, ActionError, from_selector, keep_scripts, one_line, to_command,
                       to_selector)
from ..drivers.maestro import SAME, dump, to_maestro
from ..journey import Journey
from ..pack import Pack
from ..regex_parity import JAVA, notes_for
from . import journey_commands


def export(pack: Pack, j: Journey) -> tuple[str, list[str]]:
    """A Maestro flow for the journey, and what could not be exported."""
    notes: list[str] = []
    shared = journey_commands(pack, j, "Maestro", notes)
    cmds = [to_maestro(c) for c in shared]
    notes += notes_for(shared, JAVA)
    text = yaml.safe_dump(cmds)
    if re.search(r"\\\$\{[A-Za-z_][A-Za-z0-9_.]*\}", text):
        notes.append("a step has \\ right before ${NAME}: Journeys types the value after the \\, Maestro types "
                     "${NAME} itself; write the text in the flow by hand")
    if re.search(r"(?<!\\)\$\{[A-Za-z_][A-Za-z0-9_]*\.", text):
        notes.append("a step uses an account field ${account.field}: in Maestro that is JavaScript, not a -e "
                     "variable; use the field's env var name instead")
    cmds = keep_scripts(cmds, ESCAPED_SCRIPT)  # \${...} (a regex's \${2}) as written; ${NAME} stays Maestro's variable
    if re.search(r"(?<!\\)\$\{", yaml.safe_dump(cmds)):
        notes.append("a step uses ${NAME}: Maestro runs each ${...} as JavaScript, where NAME is the value you give "
                     "with -e NAME=...; or replace it in the flow")
    body = dump(cmds)
    return f"# Exported from Journeys journey {j.name} (pack {one_line(pack.name)}).\nappId: {pack.app}\n---\n{body}", notes


_FLOW_VAR = re.compile(r"\$\{|\{\{")
_REGEX_CHARS = re.compile(f"[{META}]")
_PART = rf"(?:\\[{META}]|[^{META}/])+"  # text as escape() writes it, with no /
_ESCAPED = re.compile(re.escape(SAME) + f"(?:{_PART}:id/)?{_PART}")  # what _maestro_id writes


def _plain(value, what: str) -> str:
    """Text from a flow, refused when it holds a Maestro variable (${X}, {{X}}) we cannot resolve."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool) or str(value) == "":
        raise ActionError(f"{what} {value!r} is not a plain text")
    if _FLOW_VAR.search(str(value)):
        raise ActionError(f"{what} {value!r} uses a Maestro variable; write it with the pack's ${{NAME}} by hand")
    return str(value)


def _unsame(v):
    """A flow Journeys wrote carries SAME in front of its selectors: drop it again."""
    return v[len(SAME):] if isinstance(v, str) and v.startswith(SAME) else v


_CASE = "Maestro matched this flow's texts and ids without case; the draft matches them with case: check them"


def _neutral_sel(arg, notes=None, where=""):
    had = [v for v in ([arg] if isinstance(arg, str) else [arg.get("text"), arg.get("id")] if isinstance(arg, dict)
                       else []) if isinstance(v, str)]
    if notes is not None and any(not v.startswith(SAME) for v in had) and f"{where}{_CASE}" not in notes:
        notes.append(f"{where}{_CASE}")
    literal = isinstance(arg, dict) and isinstance(arg.get("id"), str) and _ESCAPED.fullmatch(arg["id"])
    arg = _unsame(arg) if isinstance(arg, str) else {k: _unsame(v) for k, v in arg.items()} if isinstance(arg, dict) else arg
    if literal:  # an id Journeys wrote (_maestro_id): plain text again, no Maestro variable in it
        arg["id"] = re.sub(r"\\(.)", r"\1", arg["id"])
        if "${" in arg["id"]:
            raise ActionError(f"id {arg['id']!r} would read as a Journeys variable; write it in the journey by hand")
    if isinstance(arg, str):
        return from_selector(_plain(arg, "selector"))
    if isinstance(arg, dict) and set(arg) <= {"text", "id", "index"}:
        if "text" in arg:
            _plain(arg["text"], "selector text")
        rid = arg["id"] if literal else _plain(arg["id"], "id") if "id" in arg else ""
        if rid and not literal and not re.fullmatch(r"[\w.:/-]+", rid) and _REGEX_CHARS.search(rid):  # "pkg:id/name" is fine
            raise ActionError(f"id {arg['id']!r} is a pattern; Journeys ids match exactly")
        name = rid.rpartition(":id/")[2]  # a . in the package is the package's own: no note
        if rid and not literal and notes is not None and ("." in name or "/" in name):
            notes.append(f"{where}id {rid!r}: Maestro read it as a pattern (a . is any character, and only the "
                         "whole id or its last part matched); the draft matches it as Journeys ids match: check it")
        return from_selector(arg)
    raise ActionError(f"selector {arg!r} has keys with no neutral form")


def slug(stem: str) -> str:
    """A journey name from a file name: "Login Flow_2" -> "login-flow-2"."""
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "flow"


def import_flow(path: Path, app: str | None = None) -> tuple[dict, list[str]]:
    """A draft journey (as a dict to write) from one Maestro flow file, and what was left out."""
    docs = [d for d in yaml.safe_load_all(path.read_text()) if d is not None]
    if not docs or not isinstance(docs[-1], list):
        raise ActionError(f"{path.name}: not a Maestro flow (no command list)")
    commands = docs[-1]
    head = docs[0] if isinstance(docs[0], dict) else {}
    early: list[str] = []
    if app and head.get("appId") not in (None, app):
        early.append(f"{path.name}: the flow is for {head['appId']}, the pack is for {app}; check the draft")
    app = app or head.get("appId")
    for key in head:
        if key not in ("appId", "name"):
            early.append(f"{path.name}: header {key} has no neutral form; left out (check the draft)")
    lost = list(early)  # kept in the draft's file: promote-journey refuses it until a person dealt with them
    notes, steps, actions = early, [], []
    start = {"launch": False}

    def flush():
        if actions:
            steps.append({"do": list(actions)})
            actions.clear()

    for i, cmd in enumerate(commands):
        if isinstance(cmd, str):
            name, arg = cmd, None
        elif isinstance(cmd, dict) and len(cmd) == 1:
            (name, arg), = cmd.items()
        else:
            name, arg = None, cmd
        na, ns = len(actions), len(steps)
        try:
            if name in ("launchApp", "stopApp"):
                opts = {"appId": arg} if isinstance(arg, str) else arg if isinstance(arg, dict) else {}
                allowed = {"appId", "clearState"} if name == "launchApp" else {"appId"}
                if (arg is not None and not isinstance(arg, (str, dict))) or set(opts) - allowed \
                        or opts.get("appId") not in (None, app):
                    raise ActionError(f"{name} {arg!r}: only the pack's app"
                                      + (", with clearState" if name == "launchApp" else ""))
                clear = opts.get("clearState", False)
                if not isinstance(clear, bool):
                    raise ActionError(f"{name} clearState {clear!r} is not true or false")
                if name == "launchApp" and not steps and not actions and not start["launch"]:
                    start = {"launch": True, "clear_state": clear}
                else:
                    actions.append("stop" if name == "stopApp" else {"launch": {"clear_state": True}} if clear else "launch")
            elif name in ("assertVisible", "assertNotVisible"):
                flush()
                steps.append({"see" if name == "assertVisible" else "not_see": _neutral_sel(arg, notes, f"{path.name}: ")})
            elif name == "tapOn":
                actions.append({"tap": _neutral_sel(arg, notes, f"{path.name}: ")})
            elif name == "inputText":
                actions.append({"type": _plain(arg, "inputText")})
                notes.append(f"{path.name} command {i + 1}: typed text copied into the draft; if it is a password "
                             "or token, move it to env: and type ${NAME} (secrets never go in the pack)")
            elif name == "eraseText":
                n = arg.get("charactersToErase", 50) if isinstance(arg, dict) else (50 if arg is None else arg)
                actions.append({"erase": n})
            elif name == "pressKey":
                if str(arg).lower() not in KEYS:
                    raise ActionError(f"pressKey {arg}: not a neutral key ({', '.join(sorted(KEYS))})")
                actions.append({"press": str(arg).lower()})
            elif name == "scrollUntilVisible":
                if isinstance(arg, dict) and set(arg) - {"element", "direction"}:
                    raise ActionError(f"scrollUntilVisible keys {sorted(set(arg) - {'element', 'direction'})} "
                                      "have no neutral form")
                el = arg.get("element") if isinstance(arg, dict) else arg
                up = isinstance(arg, dict) and str(arg.get("direction", "DOWN")).upper() == "UP"
                sel = _neutral_sel(el, notes, f"{path.name}: ")
                actions.append({"scroll_to": {"element": sel, "direction": "up"} if up else sel})
            elif name in ("back", "hideKeyboard", "scroll", "waitForAnimationToEnd") and arg is None:
                actions.append({"back": "back", "hideKeyboard": "hide_keyboard", "scroll": "scroll",
                                "waitForAnimationToEnd": "wait_idle"}[name])
            else:
                raise ActionError(f"{name or cmd!r} has no neutral word")
            if len(actions) > na:
                to_command(actions[-1])  # what import writes must validate; else it is listed, not kept
            if len(steps) > ns and next(iter(steps[-1])) in ("see", "not_see"):
                to_selector(next(iter(steps[-1].values())))
        except (ActionError, TypeError, ValueError) as e:
            if len(actions) > na:
                actions.pop()
            if len(steps) > ns and next(iter(steps[-1])) in ("see", "not_see"):
                steps.pop()
            notes.append(f"{path.name} command {i + 1}: {e}; left out")
            lost.append(f"{path.name} command {i + 1}: {name or 'not a command'}")  # no values: one may be a secret
    flush()
    if not steps:
        steps.append({"do": ["wait_idle"]})
        if lost or not start["launch"]:  # a flow that only launches the app is whole
            notes.append(f"{path.name}: no command could be imported; the draft holds a placeholder step")
            lost.append(notes[-1])
    draft = {"name": slug(path.stem), "tags": ["imported"], "start": start, "steps": steps}
    if lost:
        draft["left_out"] = lost
    return draft, notes
