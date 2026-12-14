"""What goes wrong on a host, as its escalation records say it. A condition that lasts has a state, `set`
and then `cleared`. A report of one time has none, and it is news for a day."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from commands.screen import age_of
from ledger.lease import place
from ledger.records import Record

KIND, SET, CLEARED = "escalation", "set", "cleared"
_NEWS_S = 86400


def _newest(records: list[Record]) -> list[Record]:
    """Of each condition, the newest first."""
    found: dict[str, Record] = {}
    for r in reversed(records):
        condition = r.body.get("condition") if r.kind == KIND and not r.opaque else None
        if isinstance(condition, str):
            found.setdefault(condition, r)
    return list(found.values())


def _lasts(record: Record) -> bool:
    # A state that nobody can read is not a clearance.
    return "state" in record.body and record.body["state"] != CLEARED


def lasting(records: list[Record]) -> dict[str, Record]:
    """By its condition."""
    return {r.body["condition"]: r for r in _newest(records) if _lasts(r)}


def shown(records: list[Record], now: datetime) -> list[Record]:
    return [r for r in _newest(records) if _lasts(r) or ("state" not in r.body and (age_of([r], now)[0] or 0) <= _NEWS_S)]


def no_host(platform: str, item: str) -> str:
    return f"no host for {platform}: {item}"


def for_owner(records: list[Record], hosts: Iterable[str]) -> list[str]:
    """The lines that the conductor of now wrote for the owner, by the lease."""
    hosts = set(hosts)
    said = max((r for r in records if r.kind == "judgement" and not r.opaque and r.body.get("what") == "needs-you" and r.host in hosts),
               key=place, default=None)
    lines = said.body.get("lines") if said is not None else None
    return [line for line in lines if isinstance(line, str)] if isinstance(lines, list) else []
