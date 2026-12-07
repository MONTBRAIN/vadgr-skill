"""Control file validation with its last-valid fallback.

A control file that fails is ignored, the last valid copy stays in force,
and the caller escalates, so one bad commit cannot reach every host."""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .records import is_host_id

_DAY = 86400

# Every constant, in whole seconds where it is a duration.
DEFAULT_CONSTANTS: dict[str, int] = {
    "tick_interval_idle_s": 300,
    "heartbeat_period_s": 120,
    "stale_limit_s": 1200,
    "declared_duration_threshold_s": 600,
    "lease_duration_s": 900,
    "lease_renewal_interval_s": 120,
    "ledger_unreachable_window_s": 900,
    "holder_safety_window_s": 480,
    "observer_takeover_window_s": 900,
    "stuck_threshold_s": 5400,
    "hung_holder_past_declared_s": 21600,
    "hung_holder_past_stuck_s": 7200,
    "restart_grace_s": 3600,
    "wip_snapshot_interval_s": 1800,
    "supervisor_call_timeout_s": 120,
    "child_request_poll_s": 30,
    "supervisor_cycle_s": 60,
    "supervisor_hang_limit_s": 1200,
    "stuck_grace_s": 900,
    "reprobe_interval_s": 3600,
    "supervisor_restart_past_stuck_s": 3600,
    "supervisor_restart_past_declared_s": 10800,
    "longest_declared_duration_s": 43200,
    "expiry_watch_lead_s": 60 * _DAY,
    "backoff_initial_s": 60,
    "backoff_max_s": 3600,
    "oracle_events_freeze": 2,
    "retirement_window_s": 7 * _DAY,
    "ledger_push_retry_s": 120,
    "revival_cadence_s": 900,
    "session_restart_ticks": 200,
    "failed_start_limit": 3,
    "absence_window_s": 21 * _DAY,
    "evidence_soak_attended_s": 7 * _DAY,
    "evidence_soak_continuity_s": 14 * _DAY,
    "release_wait_continuity_s": 14 * _DAY,
    "cross_platform_fix_rounds": 5,
    "item_attempts_per_state": 5,
    "item_working_clock_s": _DAY,
    "daily_spend_usd_per_host": 50,
}


_PIN = re.compile(r"[0-9a-f]{40}")
_PYTHON = re.compile(r"[0-9]+\.[0-9]+")
_STRING_LISTS = ("expression_allow", "set_two_environments", "script_tools", "script_modules",
                 "script_expressions", "script_env")
_PATH_MAPS = ("set_one_workflows", "set_one_code", "policy_documents", "workflow_migration")
# The constants the verifying modules read. They name the owner's repositories, pins and
# allowances, so they have no default.
SET_ONE_KEYS = ("python", *_STRING_LISTS, "action_allow", "repositories", *_PATH_MAPS,
                "gate_repository", "decision_register", "plan")


def _filled(value: Any) -> bool:
    return type(value) is str and value != ""


def _owner_name(value: Any) -> bool:
    return _filled(value) and len(value.split("/")) == 2 and all(value.split("/"))


def _path(value: Any, folder: bool = False) -> bool:
    """Relative to its repository: no backslash, and no piece empty, . or .., so no leading /;
    with folder, one trailing / may name a folder."""
    if not _filled(value) or "\\" in value:
        return False
    pieces = (value[:-1] if folder and value.endswith("/") else value).split("/")
    return all(p not in ("", ".", "..") for p in pieces)


def _distinct(items: Any, each: Callable[[Any], bool]) -> bool:
    return (type(items) is list and all(each(i) for i in items)
            and len({i for i in items}) == len(items))


def _set_one_problems(c: dict) -> list[str]:
    problems = []
    repos = c["repositories"]
    held = set(repos) if type(repos) is dict else set()

    def rule(key: str, ok: bool) -> None:
        if not ok:
            problems.append(f"{key} has the wrong shape")

    rule("python", type(c["python"]) is str and _PYTHON.fullmatch(c["python"]) is not None)
    for key in _STRING_LISTS:
        rule(key, _distinct(c[key], _filled))
    rule("action_allow", type(c["action_allow"]) is dict and all(
        _owner_name(a) and type(p) is str and _PIN.fullmatch(p) is not None
        for a, p in c["action_allow"].items()))
    rule("repositories", type(repos) is dict and bool(repos) and all(
        _filled(k) and "/" not in k and _owner_name(v) for k, v in repos.items()))
    for key in _PATH_MAPS:
        each = (lambda v: _path(v, folder=True)) if key == "set_one_code" else _path
        rule(key, type(c[key]) is dict and all(
            k in held and _distinct(v, each) for k, v in c[key].items()))
    rule("gate_repository", type(c["gate_repository"]) is str and c["gate_repository"] in held)
    register = c["decision_register"]
    rule("decision_register", type(register) is dict and set(register) == {"repo", "path", "heading"}
         and type(register["repo"]) is str and register["repo"] in held and _path(register["path"])
         and (register["heading"] is None or _filled(register["heading"])))
    plan = c["plan"]
    rule("plan", type(plan) is dict and set(plan) == {"repo", "plans", "progress"}
         and type(plan["repo"]) is str and plan["repo"] in held and _path(plan["plans"])
         and _path(plan["progress"]))
    return problems


def validate_constants(obj: Any) -> list[str]:
    if not isinstance(obj, dict):
        return ["constants.json is not an object"]
    problems = []
    for key in (*DEFAULT_CONSTANTS, *SET_ONE_KEYS):
        if key not in obj:
            problems.append(f"{key} is missing")
    for key in obj:
        if key not in DEFAULT_CONSTANTS and key not in SET_ONE_KEYS:
            problems.append(f"{key} is unknown")
    for key, value in obj.items():
        if key in DEFAULT_CONSTANTS and (type(value) is not int or value <= 0):
            problems.append(f"{key} is not a positive whole number")
    if problems:
        return problems
    problems = _set_one_problems(obj)
    if problems:
        return problems

    def rule(ok: bool, text: str) -> None:
        if not ok:
            problems.append(text)

    c = obj
    rule(c["holder_safety_window_s"] < c["observer_takeover_window_s"],
         "holder_safety_window_s must be shorter than observer_takeover_window_s")
    rule(c["observer_takeover_window_s"] == c["lease_duration_s"],
         "observer_takeover_window_s must equal lease_duration_s")
    rule(2 * c["lease_renewal_interval_s"] < c["holder_safety_window_s"],
         "two lease_renewal_interval_s must fit inside holder_safety_window_s")
    rule(c["heartbeat_period_s"] < c["stale_limit_s"],
         "heartbeat_period_s must be shorter than stale_limit_s")
    rule(c["backoff_initial_s"] <= c["backoff_max_s"],
         "backoff_initial_s must not be longer than backoff_max_s")
    return problems


_PLATFORMS = {"windows", "wsl", "linux", "macos"}
_ARCHITECTURES = {"x86_64", "arm64"}
_ROLES = {"primary", "backup"}
_HOST_TEXTS = ("host_id", "machine_id", "hostname", "platform", "profile", "architecture", "role")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_hosts(obj: Any) -> list[str]:
    if not isinstance(obj, dict):
        return ["hosts.json is not an object"]
    problems: list[str] = []
    if type(obj.get("schema")) is not int or obj["schema"] != 1:
        problems.append("schema must be 1")
    for key in ("machine_account", "phone_bridge_machine"):
        if not _text(obj.get(key)):
            problems.append(f"{key} is missing")
    machines, hosts = obj.get("machines"), obj.get("hosts")
    if not isinstance(machines, list) or not isinstance(hosts, list):
        return problems + ["machines and hosts must be lists"]

    machine_ids: set[str] = set()
    for i, m in enumerate(machines):
        if not isinstance(m, dict) or not _text(m.get("machine_id")):
            problems.append(f"machine {i} needs machine_id")
            continue
        if m["machine_id"] in machine_ids:
            problems.append(f"machine id {m['machine_id']} is not unique")
        machine_ids.add(m["machine_id"])
    if _text(obj.get("phone_bridge_machine")) and obj["phone_bridge_machine"] not in machine_ids:
        problems.append(f"phone_bridge_machine {obj['phone_bridge_machine']} is not a listed machine")

    if not hosts:
        problems.append("the map lists no host")
    host_ids: set[str] = set()
    names: set[tuple[str, str]] = set()
    primaries: dict[str, int] = {}
    ranges: dict[str, list[tuple[int, int, str]]] = {}
    for i, h in enumerate(hosts):
        if not isinstance(h, dict) or not all(_text(h.get(k)) for k in _HOST_TEXTS):
            problems.append(f"host {i} needs {', '.join(_HOST_TEXTS)} as text")
            continue
        hid = h["host_id"]
        if not is_host_id(hid):
            problems.append(f"host {i} has an invalid host_id")
            continue
        if hid in host_ids:
            problems.append(f"host id {hid} is not unique")
        host_ids.add(hid)
        # Setup finds its row by these two, ignoring case, so they must decide.
        name = (h["hostname"].lower(), h["platform"])
        if name in names:
            problems.append(f"{hid} has the host name and platform of another host")
        names.add(name)
        if h["machine_id"] not in machine_ids:
            problems.append(f"{hid} is on {h['machine_id']}, which is not a listed machine")
        if h["platform"] not in _PLATFORMS:
            problems.append(f"{hid} has an unknown platform")
        else:
            wanted = "cli" if h["platform"] == "wsl" else "native"
            if h["profile"] != wanted:
                problems.append(f"{hid} on {h['platform']} must have the {wanted} profile")
            if h["role"] == "primary":
                primaries[h["platform"]] = primaries.get(h["platform"], 0) + 1
            else:
                primaries.setdefault(h["platform"], 0)
        if h["architecture"] not in _ARCHITECTURES:
            problems.append(f"{hid} has an unknown architecture")
        if h["role"] not in _ROLES:
            problems.append(f"{hid} has an unknown role")
        pr = h.get("port_range")
        if (
            not isinstance(pr, list) or len(pr) != 2 or any(type(p) is not int for p in pr)
            or not (1024 <= pr[0] < pr[1] <= 65535)
        ):
            problems.append(f"{hid} has an invalid port_range")
        else:
            ranges.setdefault(h["machine_id"], []).append((pr[0], pr[1], hid))
    for platform, count in primaries.items():
        if count != 1:
            problems.append(f"{platform} has {count} primary hosts, not one")
    for machine, spans in ranges.items():
        spans.sort()
        for (a1, b1, h1), (a2, b2, h2) in zip(spans, spans[1:]):
            if a2 <= b1:
                problems.append(f"{h1} and {h2} share ports on {machine}")
    return problems


_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")


def validate_pin(obj: Any) -> list[str]:
    if not isinstance(obj, dict) or set(obj) != {"schema", "every", "hosts"} or obj["schema"] != 1:
        return ["skill-pin is not a pin of schema 1"]
    if not isinstance(obj["hosts"], dict):
        return ["hosts is not an object"]
    named = [*obj["hosts"].values(), *([] if obj["every"] is None else [obj["every"]])]
    return [f"{c!r} is not a whole commit" for c in named if not isinstance(c, str) or not _COMMIT.match(c)]


# -- the owner's ceiling, freeze and mode ------------------------
# Read as they are, never from a last valid copy: a record that cannot be read gives
# the strict value, so a broken record never loosens what the system may do.

CEILING, MODE = "authority/ceiling.json", "authority/mode.json"
LEVELS = ("L0", "L1", "L2", "L3", "L4")
MODES = ("A", "B", "schedule")
_SINCE = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


@dataclass(frozen=True)
class Ceiling:
    level: str
    frozen: bool
    why: str        # "" when the record was read or is absent


@dataclass(frozen=True)
class Mode:
    mode: str
    since: str | None
    why: str


def _record(text: str | None, keys: set[str]) -> dict | None:
    try:
        obj = json.loads(text or "")
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) and set(obj) == keys and type(obj["schema"]) is int and obj["schema"] == 1 else None


def ceiling_of(text: str | None) -> Ceiling:
    """No record is L4 and not frozen, the default; one that cannot be read is L0 and frozen."""
    if text is None:
        return Ceiling("L4", False, "")
    obj = _record(text, {"schema", "ceiling", "frozen"})
    if obj is None or obj["ceiling"] not in LEVELS or type(obj["frozen"]) is not bool:
        return Ceiling("L0", True, f"{CEILING} cannot be read")
    return Ceiling(obj["ceiling"], obj["frozen"], "")


def _is_time(value: Any) -> bool:
    if not isinstance(value, str) or not _SINCE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def mode_of(text: str | None) -> Mode:
    """No record is the schedule; one that cannot be read is A."""
    if text is None:
        return Mode("schedule", None, "")
    obj = _record(text, {"schema", "mode", "since"})
    if obj is None or not isinstance(obj["mode"], str) or obj["mode"] not in MODES or not _is_time(obj["since"]):
        return Mode("A", None, f"{MODE} cannot be read")
    return Mode(obj["mode"], obj["since"], "")


_VALIDATORS: dict[str, Callable[[Any], list[str]]] = {
    "skill-pin": validate_pin,
    "constants.json": validate_constants,
    "hosts.json": validate_hosts,
}


@dataclass(frozen=True)
class Loaded:
    value: Any
    problems: list[str]
    from_copy: bool


def _replace(tmp: Path, path: Path, patience_s: float) -> None:
    deadline = time.monotonic() + patience_s
    while True:
        try:
            return os.replace(tmp, path)
        except PermissionError:
            # On Windows whoever has the file open stops the rename for a moment.
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def write_durably(path: Path, text: str, patience_s: float = 2.0) -> None:
    """Whole or not at all. Two processes may write the same file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, path, patience_s)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class ControlCopy:
    """The local last-valid copy of each control file."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def load(self, name: str, text: str | None) -> Loaded:
        validate = _VALIDATORS.get(name)
        if validate is None:
            raise ValueError(f"{name} is not a validated control file")
        if text is None:
            problems = [f"{name} is missing"]
        else:
            try:
                value = json.loads(text)
            except (ValueError, RecursionError) as exc:
                problems = [f"{name} is not valid JSON: {exc}"]
            else:
                problems = validate(value)
                if not problems:
                    self.directory.mkdir(parents=True, exist_ok=True)
                    write_durably(self.directory / name, json.dumps(value, indent=2, sort_keys=True) + "\n")
                    return Loaded(value, [], False)
        kept = self._last_valid(name, validate)
        if kept is None:
            return Loaded(None, problems, False)
        return Loaded(kept, problems, True)

    def _last_valid(self, name: str, validate: Callable[[Any], list[str]]) -> Any:
        path = self.directory / name
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return value if not validate(value) else None
