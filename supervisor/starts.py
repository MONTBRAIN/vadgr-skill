"""The failed-start rule: a bad skill must roll back and the weather must not."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from supervisor.exits import ExitRecord
from supervisor.preflight import UNREADABLE
from supervisor.sessions import Entry
from supervisor.state import State

PROVEN, FAILED = "proven", "failed-starts"
# Halted, not enabled, no such host, stopped, out of budget, rate limited.
_NEVER_FAILURES = {3, 4, 5, 8, 9, 10}
_USAGE_LIMIT = re.compile(r"usage limit|\blimit reached\b", re.IGNORECASE)


@dataclass(frozen=True)
class Ending:
    kind: str                    # planned, excluded, failed or later
    why: str
    outside: bool = False        # outside this host's own fault
    stop: str = ""               # what it is recorded as when it lasts


def judge(entry: Entry, record: ExitRecord | None, *, boot: str | None, proven: bool, preflight_passed: bool,
          log: str, counting: bool = False) -> Ending:
    """How one ended session counts, from facts already read. While the ticks of a canary count, a tick
    excuses no crash: only a ledger that went away after it does."""
    if record is not None and record.token != entry.token:
        record = None
    if record is not None and record.planned:
        return Ending("planned", "a planned exit")
    if boot is not None and entry.boot != boot:
        return Ending("excluded", "the boot changed under it")
    if _USAGE_LIMIT.search(record.reason if record is not None else "") or _USAGE_LIMIT.search(log):
        return Ending("excluded", "a usage limit of the agent login", True, "usage-limit")
    if record is not None and record.code in _NEVER_FAILURES:
        return Ending("excluded", f"exit code {record.code}")
    if record is not None and record.ticks > 0 and (not counting or record.code == UNREADABLE):
        return Ending("later", "it had completed a tick")
    if proven:
        return Ending("later", "this copy has completed a tick on this host")
    if not preflight_passed:
        return Ending("excluded", "its preflight had not passed")
    when = "while its ticks count" if counting else "before its first tick"
    return Ending("failed", f"exit code {record.code} {when}" if record is not None else f"no exit record {when}")


class Starts:
    """The count and the proof, per copy and on disk."""

    def __init__(self, state: State, copy_hash: str, counts: Callable[[], bool] = lambda: False):
        """`counts` says that the ticks of a canary still count: until they are enough nothing is proven."""
        self._state, self._copy, self._counts_still = state, copy_hash, counts

    def _proven(self) -> list[str]:
        copies = (self._state.read(PROVEN) or {}).get("copies")
        return [c for c in copies if isinstance(c, str)] if isinstance(copies, list) else []

    def _counts(self) -> dict[str, int]:
        copies = (self._state.read(FAILED) or {}).get("copies")
        return {k: v for k, v in copies.items() if type(v) is int} if isinstance(copies, dict) else {}

    @property
    def proven(self) -> bool:
        return self._copy in self._proven()

    @property
    def failed(self) -> int:
        return self._counts().get(self._copy, 0)

    def completed_tick(self) -> None:
        if not self.proven and not self._counts_still():
            self._state.write(PROVEN, {"schema": 1, "copies": [*self._proven(), self._copy]})
        if self.failed:
            self._state.write(FAILED, {"schema": 1, "copies": {**self._counts(), self._copy: 0}})

    def count(self, ending: Ending) -> int:
        if ending.kind == "failed":
            self._state.write(FAILED, {"schema": 1, "copies": {**self._counts(), self._copy: self.failed + 1}})
        return self.failed


class Backoff:
    def __init__(self, first_s: float, last_s: float):
        self.first_s, self.last_s = first_s, last_s        # new constants change them, and keep the step
        self._now = first_s

    def next(self) -> float:
        now = min(max(self._now, self.first_s), self.last_s)
        self._now = min(now * 2, self.last_s)
        return now

    def reset(self) -> None:
        self._now = self.first_s
