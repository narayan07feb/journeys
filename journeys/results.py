"""Run history, failures and ids, kept as JSON files in a state folder outside the pack."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path


def default_state_dir(pack_name: str) -> Path:
    base = os.environ.get("JOURNEYS_STATE")
    if base:
        return Path(base).expanduser()
    return Path("~/.local/state/journeys").expanduser() / re.sub(r"[^\w.-]+|^\.+", "_", pack_name)  # never ../


_SECRETS: list[str] = []


RUN_ID = re.compile(r"[0-9A-Za-z-]{1,64}")


def current_actor() -> str:
    """Who is working: JOURNEYS_ACTOR (a name, or an MCP client's), else the agent whose shell runs
    us (AI_AGENT, CLAUDECODE), else a person. The tracker counts work per actor."""
    if os.environ.get("JOURNEYS_ACTOR"):
        return os.environ["JOURNEYS_ACTOR"][:64]
    if os.environ.get("AI_AGENT"):
        return os.environ["AI_AGENT"].split("_")[0][:64] or "agent"
    return "claude-code" if os.environ.get("CLAUDECODE") else "person"

def set_secrets(values) -> None:
    """Env values (passwords, tokens) the run knows; every string written later is masked."""
    raw = {str(v) for v in values if len(str(v)) >= 3}
    # the forms a value takes in hook arguments, tool output and Python messages: JSON-escaped
    # ('my\\"pw', 'p\\u00e4ss') and repr-escaped ("it\\'s") as well as raw
    forms = {f for s in raw for f in (s, json.dumps(s)[1:-1], json.dumps(s, ensure_ascii=False)[1:-1],
                                       repr(s)[1:-1])}
    _SECRETS[:] = sorted(forms, key=len, reverse=True)


# Fields Journeys itself fills with words it reads back (status, ids, names): a secret like "pass"
# must not turn "passed" into "•••ed". Typed values never land in them.
_PLAIN = {"status", "kind", "id", "name", "hook_key", "actor", "action", "failure", "failures", "changes", "proposal", "run", "target", "driver",
          "serial", "pack", "journey", "file", "line", "index", "started", "ended", "dka"}


_SHA = re.compile(r"[0-9a-f]{64}")


def build_text(build) -> str:
    """The app's build for people: "1.2 (34) 0123456789ab", with what is known of it; "" when nothing is."""
    if not isinstance(build, dict):
        return ""
    name, code, sha = (build.get(k) for k in ("version_name", "version_code", "sha256"))
    return " ".join(x for x in (str(name or ""), f"({code})" if code is not None else "", str(sha or "")[:12]) if x)


def mask(obj, plain: bool = True):
    """obj with each secret, raw or regex-escaped, replaced by •••, in every string inside it, except
    keys and (with plain) the _PLAIN fields. plain=False for values a caller passed in (tool arguments)."""
    if isinstance(obj, str):
        from .actions import escape
        for s in _SECRETS:
            obj = obj.replace(s, "•••").replace(escape(s), "•••")
        return obj
    if isinstance(obj, dict):
        return {k: v if plain and (k in _PLAIN and not isinstance(v, (dict, list)) or k == "start" and v in (
                    "current", "restart", "clean", "none") or
                    k == "sha256" and "version_code" in obj and _SHA.fullmatch(str(v)) and v not in _SECRETS) else mask(v, plain)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [mask(v, plain) for v in obj]
    return obj


def write_json(path: Path, data) -> None:
    data = mask(data)  # nothing reaches results, proposals or the live page unmasked
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
    os.replace(tmp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _cap(obj, n: int = 500):
    """Long text cut short, at any depth (after masking, so a cut never shows part of a secret)."""
    if isinstance(obj, str):
        return obj if len(obj) <= n else obj[:n] + "…"
    if isinstance(obj, dict):
        return {k: _cap(v, n) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_cap(v, n) for v in obj]
    return obj


class Run:
    def __init__(self, store: "Store", run_id: str, data: dict):
        self.store, self.id, self.data = store, run_id, data
        self.dir = store.root / "runs" / run_id

    def save(self) -> None:
        write_json(self.dir / "run.json", self.data)


def _text_keys(v):
    """Map keys as text, at any depth, so sorting them never fails on mixed types ({1: a, b: 2})."""
    if isinstance(v, dict):
        return {str(k): _text_keys(x) for k, x in v.items()}
    return [_text_keys(x) for x in v] if isinstance(v, list) else v


def set_hook_key(target, phase, ref) -> str:
    """What a set hook's failure is filed under: a later run where the same call passes fixes it.
    Its args are part of it (as a short hash, so no value shows), and it has spaces, so it never
    clashes with a journey name."""
    name = ref if isinstance(ref, str) else ref.get("name") if isinstance(ref, dict) else ref
    args = ref.get("args") if isinstance(ref, dict) else None
    try:
        tag = f" #{hashlib.sha256(json.dumps(_text_keys(args), sort_keys=True, default=str).encode()).hexdigest()[:8]}" if args else ""
    except (RecursionError, TypeError, ValueError):  # args that refer to themselves: still a key, never a stop
        tag = " #?"
    return f"set {target} {phase} {name}{tag}"


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def next_id(self, prefix: str) -> str:
        path = self.root / "counters.json"
        counters = read_json(path, {})
        counters[prefix] = counters.get(prefix, 0) + 1
        write_json(path, counters)
        return f"{prefix}-{counters[prefix]}"

    def make_run_id(self) -> str:
        """The time and 8 random hex digits, not yet used by a run or an MCP start (runs in a second share the time).
        It reserves nothing: new_run's mkdir is what takes an id."""
        while True:
            run_id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)
            if not (self.root / "runs" / run_id).exists() and not (self.root / "mcp-runs" / f"{run_id}.log").exists():
                return run_id

    def new_run(self, run_id: str | None = None, **meta) -> Run:
        given = run_id
        for _ in range(5):  # a made id another process took since: make one again
            run_id = given or self.make_run_id()
            if not RUN_ID.fullmatch(run_id):
                raise ValueError(f"bad run id {run_id!r}")
            run = Run(self, run_id, {"id": run_id, "started": time.time(), "status": "running", "journeys": [],
                                     "actor": current_actor(), **meta})
            try:
                run.dir.mkdir(parents=True)
            except FileExistsError:
                if given:
                    raise ValueError(f"run {run_id} already exists") from None
                continue
            run.save()
            return run
        raise ValueError("could not make a free run id in 5 tries")

    def runs(self) -> list[dict]:
        out = [read_json(p, None) for p in (self.root / "runs").glob("*/run.json")]
        out = [r for r in out if isinstance(r, dict)]  # a run file of the wrong shape is skipped
        return sorted(out, key=lambda r: r.get("started") if isinstance(r.get("started"), (int, float)) else 0)

    def history(self, last: int = 10) -> dict[str, dict]:
        """Per journey: its last results (oldest first) and whether it is flaky.

        Flaky: in its last `last` finished results it both passed and failed, and changed between
        them at least twice (pass, fail, pass), so one real break that stays broken is not flaky."""
        seq: dict[str, list[str]] = {}
        for r in self.runs():
            for j in r.get("journeys") or []:
                if isinstance(j, dict) and j.get("status") in ("passed", "failed"):
                    seq.setdefault(j["name"], []).append(j["status"])
        out = {}
        for name, results in seq.items():
            tail = results[-last:]
            flips = sum(a != b for a, b in zip(tail, tail[1:]))
            out[name] = {"results": tail, "passed": tail.count("passed"), "failed": tail.count("failed"),
                         "flaky": flips >= 2}
        return out

    def run(self, run_id: str) -> dict | None:
        if not RUN_ID.fullmatch(str(run_id)):  # never a path out of the state folder
            raise ValueError(f"bad run id {run_id!r}")
        return read_json(self.root / "runs" / run_id / "run.json", None)

    # activity: who did what (drafts, promotes, decisions, agent tool calls), one JSON line each
    def log(self, action: str, **detail) -> None:
        """Never fails the command that did the work: a log that cannot be written is skipped."""
        if "args" in detail:  # a caller's values: no field is Journeys' own there
            detail["args"] = mask(detail["args"], plain=False)
        line = _cap(mask({"time": time.time(), "actor": current_actor(), "action": action, **detail}))
        try:
            with open(self.root / "activity.jsonl", "a") as f:
                f.write(json.dumps(line, default=str) + "\n")
        except OSError:
            pass

    def activity(self) -> list[dict]:
        try:
            lines = (self.root / "activity.jsonl").read_text(errors="replace").splitlines()
        except FileNotFoundError:
            return []
        out = []
        for ln in lines:
            try:
                item = json.loads(ln)
            except json.JSONDecodeError:
                continue  # a line cut short by a crash: skip it, keep the rest
            if isinstance(item, dict):
                out.append(item)
        return out

    # failures (F-n) and proposals (P-n): lists of records in one JSON file each
    def _items(self, kind: str) -> list[dict]:
        items = read_json(self.root / f"{kind}.json", [])
        return [i for i in items if isinstance(i, dict) and "id" in i] if isinstance(items, list) else []

    def _add(self, kind: str, prefix: str, item: dict) -> str:
        new_id = self.next_id(prefix)
        items = self._items(kind)
        items.append({"id": new_id, "time": time.time(), **item})
        write_json(self.root / f"{kind}.json", items)
        return new_id

    def _get(self, kind: str, item_id: str) -> dict | None:
        return next((f for f in self._items(kind) if f["id"] == item_id), None)

    def _update(self, kind: str, item_id: str, **fields) -> dict:
        items = self._items(kind)
        for it in items:
            if it["id"] == item_id:
                it.update(fields)
                write_json(self.root / f"{kind}.json", items)
                return it
        raise KeyError(item_id)

    def add_failure(self, failure: dict) -> str:
        return self._add("failures", "F", failure)

    def failures(self) -> list[dict]:
        return self._items("failures")

    def failure(self, fid: str) -> dict | None:
        return self._get("failures", fid)

    def update_failure(self, fid: str, **fields) -> dict:
        return self._update("failures", fid, **fields)

    def add_proposal(self, proposal: dict) -> str:
        return self._add("proposals", "P", {"status": "proposed", **proposal})

    def proposals(self) -> list[dict]:
        return self._items("proposals")

    def proposal(self, pid: str) -> dict | None:
        return self._get("proposals", pid)

    def update_proposal(self, pid: str, **fields) -> dict:
        return self._update("proposals", pid, **fields)
