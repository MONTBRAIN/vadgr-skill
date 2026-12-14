"""A look of the supervisor's cycle that costs too much for each one."""

from __future__ import annotations

from typing import Callable

from supervisor.cycle import SAME


class Every:
    def __init__(self, look: Callable[[], str | None], *, interval_s: float, monotonic: Callable[[], float]):
        self._look, self.interval_s, self._monotonic = look, interval_s, monotonic
        self._last: float | None = None

    def step(self) -> str | None:
        now = self._monotonic()
        if self._last is not None and now - self._last < self.interval_s:
            return SAME
        self._last = now
        return self._look()
