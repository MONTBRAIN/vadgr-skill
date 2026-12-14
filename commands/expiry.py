"""The end dates a host reads of its own credentials. Only a
date leaves here, never a credential or an account detail."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from commands import probes
from ledger.store import Ledger

_TIMEOUT_S = 30
_FORM = "%Y-%m-%dT%H:%M:%SZ"
NONE, UNKNOWN = "none", "unknown"
NAMES = ("GitHub token", "tailnet key", "agent login", "plan period")


@dataclass(frozen=True)
class Expiry:
    name: str
    state: str                   # date, none (it never ends) or unknown
    at: datetime | None


def _dated(name: str, value: Any) -> Expiry:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        at = None
    if at is None or at.tzinfo is None:
        return Expiry(name, UNKNOWN, None)
    return Expiry(name, "date", at.astimezone(timezone.utc))


def _github(api) -> Expiry:
    name, answer = NAMES[0], api.get("user")
    if answer.status != 200:
        return Expiry(name, UNKNOWN, None)
    header = answer.headers.get("github-authentication-token-expiration")
    if header is None:
        return Expiry(name, NONE, None)
    try:
        at = datetime.strptime(header.replace(" UTC", " +0000"), "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return Expiry(name, UNKNOWN, None)
    return Expiry(name, "date", at.astimezone(timezone.utc))


def _answer(run: probes.Run, *args: str) -> dict:
    call = run(list(args), _TIMEOUT_S)
    if call.code != 0:
        return {}
    try:
        obj = json.loads(call.out)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _tailnet(run: probes.Run) -> Expiry:
    name, obj = NAMES[1], _answer(run, "tailscale", "status", "--json")
    here = obj.get("Self")
    if obj.get("BackendState") != "Running" or not isinstance(here, dict):
        return Expiry(name, UNKNOWN, None)
    # Left out when the owner has switched key expiry off for this node.
    return _dated(name, here["KeyExpiry"]) if "KeyExpiry" in here else Expiry(name, NONE, None)


def _agent(run: probes.Run) -> Expiry:
    obj = _answer(run, "claude", "auth", "status", "--json")
    return _dated(NAMES[2], obj.get("loginExpiresAt") if obj.get("loggedIn") is True else None)


def plan(settings: dict | None) -> Expiry:
    """The day when the organisation's plan renews, which only the owner can read and writes there."""
    found = (settings or {}).get("plan")
    renews = found.get("renews") if isinstance(found, dict) else None
    return _dated(NAMES[3], f"{renews}T00:00:00+00:00" if isinstance(renews, str) and len(renews) == 10 else None)


def read(api, run: probes.Run, *more: Expiry) -> list[Expiry]:
    return [_github(api), _tailnet(run), _agent(run), *more]


def newest(ledger: Ledger) -> dict:
    """The dates that this host recorded last."""
    latest = [r.body.get("dates") for r in ledger.records(ledger.host_id) if r.kind == "expiry" and not r.opaque]
    return latest[-1] if latest and isinstance(latest[-1], dict) else {}


def record(ledger: Ledger, expiries: list[Expiry]) -> None:
    dates = {e.name: e.at.strftime(_FORM) if e.at is not None else e.state for e in expiries}
    if newest(ledger) != dates:
        ledger.append("expiry", {"dates": dates})


def date_of(value: Any) -> datetime | None:
    try:
        return datetime.strptime(value, _FORM).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def due(body: dict, lead_s: int, now: datetime) -> list[tuple[str, int | None]]:
    """What ends within the lead, as whole days left, -1 when it has ended and
    None when nobody could read the date."""
    dates = body.get("dates")
    if not isinstance(dates, dict):
        return [("credentials", None)]
    out: list[tuple[str, int | None]] = []
    for name, value in dates.items():
        if value == NONE:
            continue
        at = date_of(value)
        if at is None:
            out.append((name, None))
            continue
        left = (at - now).total_seconds()
        if left <= lead_s:
            out.append((name, int(left // 86400) if left > 0 else -1))
    return out
