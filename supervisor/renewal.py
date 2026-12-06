"""The lease, renewed by the conductor's supervisor and watched by every other."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from ledger.lease import HolderClock, LeaseObserver, RenewOutcome, renew
from ledger.store import Ledger, LedgerUnreachable, PushOutcome
from supervisor.progress import Facts, shows_progress

_KINDS = {RenewOutcome.RENEWED: "renewed", RenewOutcome.LOST: "lost", RenewOutcome.PENDING: "pending",
          RenewOutcome.UNEXPECTED_CONFLICT: "conflict"}


@dataclass(frozen=True)
class Step:
    kind: str
    why: str = ""


class Renewal:
    def __init__(self, ledger: Ledger, clock: HolderClock, observer: LeaseObserver, *, interval_s: float,
                 stuck_s: float, monotonic: Callable[[], float] = time.monotonic):
        self.ledger = ledger
        self._clock, self._observer = clock, observer
        self.interval_s, self.stuck_s, self._monotonic = interval_s, stuck_s, monotonic
        self._last: float | None = None
        self._looked: float | None = None
        self._holds = False

    def step(self, facts: Facts) -> Step:
        now = self._monotonic()
        if self._last is not None and now - self._last < self.interval_s:
            return Step("waiting")
        self._last = now
        try:
            self.ledger.fetch()
        except LedgerUnreachable as exc:
            return Step("unreachable", str(exc))
        # Two looks further apart than two intervals saw nothing between them,
        # so the silence is counted again from now.
        if self._looked is None or now - self._looked > 2 * self.interval_s:
            self._observer.forget()
        self._looked = now
        lease = self.ledger.remote_lease()
        self._observer.observe(lease)
        self._holds = lease.holder == self.ledger.host_id
        if not self._holds:
            return Step("watching")
        if not shows_progress(facts, self.stuck_s):
            return Step("no-progress")
        with self.ledger.lock:
            merged = self.ledger.merge_remote()
            if merged is PushOutcome.UNEXPECTED_CONFLICT:
                return Step("conflict")
            outcome = renew(self.ledger, self._clock)
        self._holds = outcome is not RenewOutcome.LOST
        return Step(_KINDS[outcome])

    def may_act(self) -> bool:
        return self._holds and self._clock.may_act()

    def may_claim(self) -> int | None:
        """The fencing number of a lease that was silent for a full window, as
        this host saw without a gap. Never this host's own lease: a claim
        compares only the fencing number, so a host that was itself away must
        look again before it may say that another one is silent."""
        if self._holds or self._looked is None or self._monotonic() - self._looked > 2 * self.interval_s:
            return None
        return self.ledger.remote_lease().fencing_number if self._observer.expired() else None
