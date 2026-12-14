"""Whether a session may start now. The order is the order of the exit codes;
a fact that cannot be read refuses."""

from __future__ import annotations

import json
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from commands.probes import Probe, Run
from commands.view import Halt
from ledger.records import Record

NO_SUCH_HOST, NOT_ENABLED, UNREADABLE, HALTED, STOPPED, BUDGET, RATE_LIMITED = 5, 4, 7, 3, 8, 9, 10
WAIT = -1                        # a wait that no command's exit code names
_OUTSIDE = {NOT_ENABLED, HALTED, STOPPED, BUDGET, RATE_LIMITED}
_STOPS = (("owner", STOPPED), ("budget", BUDGET))
_TIMEOUT_S = 30


@dataclass(frozen=True)
class Verdict:
    code: int                    # 0: a session may start
    reason: str
    until: datetime | None
    outside: bool = False        # outside this host's own fault
    stop: str = ""               # what it is recorded as when it lasts


@dataclass(frozen=True)
class Inputs:
    """Each fact behind its own function, so each can fail alone."""
    host_id: str
    refresh: Callable[[], Any]
    host_map: Callable[[], dict | None]
    enabled: Callable[[], bool]
    halted: Callable[[], Halt | None]
    records: Callable[[str], list[Record]]
    quota: Callable[[], tuple[int, int] | None]
    model: Callable[[], Probe]
    agent: Callable[[], Probe]
    now: Callable[[], datetime]
    out: Callable[[], str | None] = lambda: None    # why this host is retired, if it is


def _time(value: Any) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def held_stop(records: list[Record], kind: str, now: datetime) -> dict | None:
    """The body of the newest stop of this kind that still holds."""
    for record in reversed(records):
        if record.kind != "stop" or record.opaque or record.body.get("stop") != kind:
            continue
        if record.body.get("state") == "cleared":
            return None
        until = _time(record.body.get("until"))
        if until is not None and now >= until:
            return None
        # Anything else holds: a state nobody can read is not a clearance.
        return record.body
    return None


def refuse(code: int, reason: Any, until: datetime | None = None, outside: bool = False, stop: str = "") -> Verdict:
    return Verdict(code, str(reason) or "no reason given", until, outside or code in _OUTSIDE, stop)


def stop_of(records: list[Record], now: datetime) -> Verdict | None:
    """The stop of the owner or of the budget that this host holds."""
    for kind, code in _STOPS:
        held = held_stop(records, kind, now)
        if held is not None:
            reason = held.get("reason")
            return refuse(code, reason if isinstance(reason, str) and reason else f"a {kind} stop", _time(held.get("until")))
    return None


def check(inputs: Inputs) -> Verdict:
    unreachable: Exception | None = None
    try:
        inputs.refresh()
    except Exception as exc:
        unreachable = exc
    try:
        host_map = inputs.host_map()
    except Exception as exc:
        host_map, unreachable = None, unreachable or exc
    if host_map is not None and inputs.host_id not in [h["host_id"] for h in host_map["hosts"]]:
        return refuse(NO_SUCH_HOST, f"the host map does not name {inputs.host_id}")
    try:
        if not inputs.enabled():
            return refuse(NOT_ENABLED, "this host is not enabled")
    except Exception as exc:
        return refuse(NOT_ENABLED, exc)
    if unreachable is not None:
        return refuse(UNREADABLE, unreachable)
    if host_map is None:
        return refuse(UNREADABLE, "there is no valid host map")
    try:
        halt, records, out = inputs.halted(), inputs.records(inputs.host_id), inputs.out()
    except Exception as exc:
        return refuse(UNREADABLE, exc)
    if out is not None:
        return refuse(NOT_ENABLED, out)
    if halt is not None:
        return refuse(HALTED, f"HALT by {halt.who}: {halt.why}")
    stopped = stop_of(records, inputs.now())
    if stopped is not None:
        return stopped
    try:
        quota = inputs.quota()
    except Exception as exc:
        return refuse(WAIT, exc, stop="cannot-start")
    if quota is None:
        return refuse(WAIT, "the GitHub quota cannot be read", stop="cannot-start")
    remaining, reset = quota
    if remaining <= 0:
        return refuse(RATE_LIMITED, "the GitHub rate limit is reached", datetime.fromtimestamp(reset, timezone.utc), stop="usage-limit")
    for fact, outside in ((inputs.model, True), (inputs.agent, False)):
        try:
            probe = fact()
        except Exception as exc:
            return refuse(WAIT, exc, stop="cannot-start")
        if probe.result != "pass":
            return refuse(WAIT, probe.why, outside=outside, stop="usage-limit" if outside else "cannot-start")
    return Verdict(0, "", None)


# -- the readers -----------------------------------------------------------------

def read_quota(run: Run) -> tuple[int, int] | None:
    call = run(["gh", "api", "rate_limit"], _TIMEOUT_S)
    if call.code != 0:
        raise RuntimeError(f"the GitHub quota cannot be read: {call.why}")     # such as a token that has ended
    try:
        core = json.loads(call.out)["resources"]["core"]
        remaining, reset = core["remaining"], core["reset"]
    except (ValueError, KeyError, TypeError):
        return None
    return (remaining, reset) if type(remaining) is int and type(reset) is int else None


def read_model(address: tuple[str, int] = ("api.anthropic.com", 443), timeout_s: float = 20) -> Probe:
    """Whether the service answers at all: a TLS connection with no credential."""
    try:
        with socket.create_connection(address, timeout=timeout_s) as conn:
            conn.settimeout(timeout_s)
            with ssl.create_default_context().wrap_socket(conn, server_hostname=address[0]):
                return Probe("pass", "")
    except OSError as exc:
        return Probe("fail", f"the model service does not answer: {exc}")
