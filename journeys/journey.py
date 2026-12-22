"""Journeys: named, ordered steps through the app map, with checks."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import yamlio
from .actions import BARE, FOREIGN

YAML_WORDS = "YAML reads a bare on, off, yes or no as true or false: quote it"

STARTS = {"auto": {}, "restart": {"launch": True}, "clean": {"launch": True, "clear_state": True}}
KINDS = ("expect", "goto", "see", "not_see", "do", "input", "hook", "event", "flow")


@dataclass
class Step:
    kind: str
    arg: object
    line: int = 0

    def describe(self) -> str:
        if self.kind == "flow" and isinstance(self.arg, dict):  # results never hold the env values
            env = self.arg.get("env")
            return f"flow: {self.arg.get('path')}" + (f" (env {', '.join(env)})" if env else "")
        return f"{self.kind}: {self.arg}"


@dataclass
class Journey:
    name: str
    file: Path
    steps: list[Step]
    tags: list[str] = field(default_factory=list)
    launch: bool = True
    clear_state: bool = False
    line: int = 1
    after: list = field(default_factory=list)  # hooks run when the journey ends, passed or failed
    left_out: list[str] = field(default_factory=list)  # what its import could not take from the flow
    auto: bool = False  # start: auto: launch only when the app is not on a screen the map can go on from


def load_journeys(path: Path) -> tuple[list[Journey], list[str]]:
    """A file holds one journey (a map) or several (a list of maps)."""
    errors: list[str] = []
    try:
        raw = yamlio.load(path)
    except Exception as e:  # yaml.YAMLError and OSError both mean the file cannot be used
        return [], [f"{path}: {e}"]
    items = raw if isinstance(raw, list) else [raw]
    out = []
    for item in items:
        if not isinstance(item, dict) or not item.get("name"):
            errors.append(f"{path}: a journey is a map with a name")
            continue
        start = item.get("start")
        auto = start in (None, "auto")  # an old map, even an empty one, always launches as it did
        start = {} if start is None else STARTS.get(start, start) if isinstance(start, str) else start
        if not isinstance(start, dict) or set(start) - {"launch", "clear_state", yamlio.LINE} or not all(
                isinstance(start.get(k, True), bool) for k in ("launch", "clear_state")):
            errors.append(f"{yamlio.where(path, item)}: start is auto, restart or clean, or a map of launch and clear_state (true or false), not {yamlio.strip_lines(start)!r}")
            start = {}
        steps, ok = [], True
        tags = item.get("tags") or []
        if not isinstance(tags, list):
            errors.append(f"{yamlio.where(path, item)}: tags is a list, like [smoke], not {tags!r}")
            tags = []
        if "before" in item:  # setup is a hook: step at the start, or a set's before:
            errors.append(f"{yamlio.where(path, item)}: a journey has no before:; start its steps with a "
                          "hook: step, or put the hook in a set's before: (sets.yaml)")
        after = yamlio.strip_lines(item.get("after"))
        if after is None:
            after = []
        elif not isinstance(after, list):
            hint = f" ({YAML_WORDS})" if isinstance(after, bool) else ""
            errors.append(f"{yamlio.where(path, item)}: after is a list of hooks, like [reset_flag], not {after!r}{hint}")
            after = []
        if not isinstance(item.get("steps") or [], list):
            errors.append(f"{yamlio.where(path, item)}: steps is a list of steps")
            continue
        for n, s in enumerate(item.get("steps") or [], 1):
            body = {k: v for k, v in s.items() if k != yamlio.LINE} if isinstance(s, dict) else {}
            if len(body) != 1 or next(iter(body)) not in KINDS:
                word = next(iter(body), "") if len(body) == 1 else ""
                hint = ""
                if word in FOREIGN:
                    neutral = FOREIGN[word]
                    if neutral in ("see", "not_see"):
                        hint = f" ({word} is another tool's word: write `{neutral}: ...`)"
                    elif neutral in BARE:
                        hint = f" ({word} is another tool's word: write `do: [{neutral}]`)"
                    else:
                        hint = f" ({word} is another tool's word: write `do: [{{{neutral}: ...}}]`)"
                at = yamlio.where(path, s) if isinstance(s, dict) else f"{yamlio.where(path, item)} step {n}"
                if len(body) > 1:
                    hint = f" (this step has {len(body)} keys: {', '.join(map(str, body))}; one step, one key)"
                errors.append(f"{at}: a step is one of {', '.join(KINDS)}{hint}")
                continue  # the journey still loads, so its other steps are checked too (its file has errors)
            kind, arg = next(iter(body.items()))
            steps.append(Step(kind, yamlio.strip_lines(arg), s.get(yamlio.LINE, 0)))
        if not item.get("steps"):
            errors.append(f"{yamlio.where(path, item)}: journey {item['name']} has no steps")
            ok = False
        if ok:
            # a team's flow launches the app itself; so do flows after leading hooks that set up the phone (a new
            # install), when no start was asked for. An asked-for clear_state still needs the launch.
            lead = next((i for i, s in enumerate(steps) if s.kind != "hook"), len(steps))
            flows = steps[lead:] and all(s.kind == "flow" for s in steps[lead:]) and (lead == 0 or auto)
            launch = bool(start.get("clear_state")) or not flows
            lost = item.get("left_out") or []
            out.append(Journey(
                str(item["name"]), path, steps, [str(t) for t in tags],
                bool(start.get("launch", launch)), bool(start.get("clear_state", False)),
                item.get(yamlio.LINE, 1), after, [str(n) for n in (lost if isinstance(lost, list) else [lost])],
                launch and auto,
            ))
    return out, errors
