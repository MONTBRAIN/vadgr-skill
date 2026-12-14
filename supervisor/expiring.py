"""The expiry watch: the end dates of this host's credentials, read again while it runs."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Callable

from commands import expiry
from commands.expiry import UNKNOWN, Expiry
from ledger.store import Ledger

# The issue comes while the token can still make it. `status` tells of a date long before.
_REMINDER_S = 14 * 86400


class Expiring:
    def __init__(self, ledger: Ledger, read: Callable[[], list[Expiry]], *, now: Callable[[], datetime], monotonic: Callable[[], float],
                 interval_s: float):
        self._ledger, self._read, self._now, self._monotonic, self.interval_s = ledger, read, now, monotonic, interval_s
        self._last: float | None = None
        self._dates: dict = {}

    def of(self, name: str) -> Callable[[], str | None]:
        """A chore. Each date has its own condition, since another one can come while this one lasts."""
        def chore() -> str | None:
            self._look()
            days = dict(expiry.due({"dates": self._dates}, _REMINDER_S, self._now())).get(name)
            return None if days is None else f"the {name} {'ended' if days < 0 else 'ends'} on {self._dates[name][:10]}"
        return chore

    def _look(self) -> None:
        at = self._monotonic()
        if self._last is not None and at - self._last < self.interval_s:
            return
        self._last, self._dates = at, expiry.newest(self._ledger)
        expiry.record(self._ledger, [self._kept(e, expiry.date_of(self._dates.get(e.name))) for e in self._read()])
        self._dates = expiry.newest(self._ledger)

    @staticmethod
    def _kept(found: Expiry, before: datetime | None) -> Expiry:
        """The date that was read before, while it cannot be read now or has moved within its day."""
        same = found.state == UNKNOWN or (found.at is not None and before is not None and found.at.date() == before.date())
        return replace(found, state="date", at=before) if same and before is not None else found
