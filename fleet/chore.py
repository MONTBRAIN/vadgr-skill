"""The fleet in the supervisor's cycle: judge, then hand on."""

from __future__ import annotations

from typing import Callable

from fleet.hand import Hand
from fleet.judge import Judge
from supervisor.cycle import SAME


class Fleet:
    def __init__(self, judge: Judge, hand: Hand, *, interval_s: float, monotonic: Callable[[], float]):
        self._judge, self._hand, self.interval_s, self._monotonic = judge, hand, interval_s, monotonic
        self._last: float | None = None

    def step(self) -> str | None:
        now = self._monotonic()
        if self._last is not None and now - self._last < self.interval_s:
            return SAME
        self._last = now
        said = self._judge.step() or self._hand.step(self._judge.verdicts)
        # While a host is not known, what the owner needs is not known either.
        if said is None and not any(getattr(v, "name", "") == "unknown" for v in self._judge.verdicts.values()):
            self._hand.tell(self.needs_you())
        return said

    def needs_you(self) -> list[str]:
        return [*(f"{host} does not count its time past the retirement window" for host in self._judge.hiding),
                *(f"machine {machine} is gone" for machine in self._judge.lost_machines),
                *(f"a record of {host} cannot be read" for host in self._judge.unreadable),
                *self._hand.without]
