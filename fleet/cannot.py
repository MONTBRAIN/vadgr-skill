"""A host that cannot work says so, and takes it back when it completes a tick."""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from ledger.store import Ledger, PushOutcome
from supervisor.alive import Phase
from supervisor.preflight import held_stop

KINDS = ("usage-limit", "cannot-start")


class Cannot:
    def __init__(self, ledger: Ledger, *, stale_s: float, now: Callable[[], datetime], monotonic: Callable[[], float]):
        self._ledger, self.stale_s, self._now, self._monotonic = ledger, stale_s, now, monotonic
        self._since: tuple[str, float] | None = None

    def step(self, phase: Phase, ticked: bool) -> str | None:
        now = self._monotonic()
        if ticked:
            said = [self._say(kind, False, "") for kind in KINDS]
            return next((why for why in said if why is not None), None)
        if not phase.stop:
            self._since = None
            return None
        if self._since is None or self._since[0] != phase.stop:
            self._since = (phase.stop, now)
        return self._say(phase.stop, True, phase.reason) if now - self._since[1] > self.stale_s else None

    def _say(self, kind: str, is_so: bool, reason: str) -> str | None:
        if (held_stop(self._ledger.records(self._ledger.host_id), kind, self._now()) is not None) is is_so:
            return None
        self._ledger.append("stop", {"stop": kind, "state": "set" if is_so else "cleared", "until": None, "reason": reason})
        outcome = self._ledger.push()
        return None if outcome is PushOutcome.PUSHED else f"the ledger push is {outcome.value}"
