"""What this host began and cannot finish by itself. Each is a chore of the cycle, which tells a reason that lasts."""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from commands.screen import age_of
from ledger.records import Record
from supervisor.cycle import SAME
from supervisor.recovery import listed
from supervisor.state import State

_DAY_S = 86400
CHANGES = ("handover-failed", "rollback")


def _named(intent: Record) -> str:
    fields = intent.body.get("fields")
    where = [str(fields[k]) for k in ("repo", "branch", "number") if k in fields] if isinstance(fields, dict) else []
    return " ".join([str(intent.body.get("kind")), *where])


def effects(records: list[Record], now: datetime, stale_s: float) -> str | None:
    """The runner tries an open one again for ever, and repeats no effect of which nobody can say whether it happened."""
    def older(record: Record, limit_s: float) -> bool:
        age, _ = age_of([record], now)
        return age is None or age > limit_s
    started: dict[str, Record] = {}
    unsure: list[str] = []
    for r in records:
        if r.opaque or r.kind not in ("intent", "completion"):
            continue
        key = str(r.body.get("key"))
        if r.kind == "intent":
            started.setdefault(key, r)
        elif (began := started.pop(key, None)) is not None and r.body.get("result") == "unknown" and not older(r, _DAY_S):
            unsure.append(f"{_named(began)}: it is not known whether it happened")
    return "; ".join([*(f"{_named(r)} is not done yet" for r in started.values() if older(r, stale_s)), *unsure]) or None


def resumes_chore(state: State, keys: Callable[[], list[str]], live: Callable[[], bool]) -> Callable[[], str | None]:
    """A session resumes each worktree in its first tick. One that still waits had an answer that nobody acts on."""
    def chore() -> str | None:
        if not live():
            return SAME
        return "; ".join(f"{key} waits for its resume" for key in keys() if listed(state, key)) or None
    return chore


def handovers_chore(records: Callable[[], list[Record]], raise_it: Callable[[str, str], None],
                    now: Callable[[], datetime]) -> Callable[[], str | None]:
    """A change of the skill that did not hold, once. The process that records it can be the one that ends."""
    untold: set[str | None] = set()

    def chore() -> str | None:
        rows, said = records(), []
        for kind in CHANGES:
            at = max((i for i, r in enumerate(rows) if r.kind == kind and not r.opaque), default=None)
            if at is None or (age_of([rows[at]], now())[0] or 0) > _DAY_S:
                continue
            one = rows[at]
            told = any(r.kind == "escalation" and not r.opaque and r.body.get("condition") == kind for r in rows[at:])
            if told and one.id not in untold:
                continue
            why = f"from {str(one.body.get('from'))[:8]} to {str(one.body.get('to'))[:8]}"
            try:
                raise_it(kind, why + (f": {one.body['why']}" if one.body.get("why") else ""))
                untold.discard(one.id)
            except Exception as exc:
                untold.add(one.id)
                said.append(str(exc) or type(exc).__name__)
        return "; ".join(said) or None
    return chore
