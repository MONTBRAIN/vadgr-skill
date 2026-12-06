"""The failed-start rule: a bad skill must roll back and the weather must not."""

from __future__ import annotations

import re
from dataclasses import dataclass

from supervisor.exits import ExitRecord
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
          log: str) -> Ending:
    """How one ended session counts, from facts already read."""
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
    if record is not None and record.ticks > 0:
        return Ending("later", "it had completed a tick")
    if proven:
        return Ending("later", "this copy has completed a tick on this host")
    if not preflight_passed:
        return Ending("excluded", "its preflight had not passed")
    return Ending("failed", f"exit code {record.code} before its first tick" if record is not None
                  else "no exit record before its first tick")


class Starts:
    """The count and the proof, per copy and on disk."""

    def __init__(self, state: State, copy_hash: str):
        self._state, self._copy = state, copy_hash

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
        if not self.proven:
            self._state.write(PROVEN, {"schema": 1, "copies": [*self._proven(), self._copy]})
        if self.failed:
            self._state.write(FAILED, {"schema": 1, "copies": {**self._counts(), self._copy: 0}})

    def count(self, ending: Ending) -> int:
        if ending.kind == "failed":
            self._state.write(FAILED, {"schema": 1, "copies": {**self._counts(), self._copy: self.failed + 1}})
        return self.failed


class Backoff:
    def __init__(self, first_s: float, last_s: float):
        self._first, self._last = first_s, last_s
        self._now = first_s

    def next(self) -> float:
        now, self._now = self._now, min(self._now * 2, self._last)
        return now

    def reset(self) -> None:
        self._now = self._first
