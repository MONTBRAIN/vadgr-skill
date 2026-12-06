"""The supervisor of the machine that has the phone releases a hold whose holder is gone."""

from __future__ import annotations

from typing import Callable

from fleet.beats import Unread
from phone.arbiter import Arbiter
from phone.use import bridge_host


class Bridge:
    def __init__(self, arbiter: Arbiter, host: str, host_map: Callable[[], dict | None], beats: Callable[[], dict], *, interval_s: float,
                 monotonic: Callable[[], float]):
        self.arbiter, self._host, self._map, self._beats = arbiter, host, host_map, beats
        self.interval_s, self._monotonic = interval_s, monotonic
        self._last: float | None = None
        self._said: str | None = None

    def step(self) -> str | None:
        now = self._monotonic()
        if self.arbiter.holder() is None:
            return None
        if self._last is None or now - self._last >= self.interval_s:
            return self._sweep(now)
        return self._said

    def _sweep(self, now: float) -> str | None:
        obj = self._map() or {"hosts": [], "phone_bridge_machine": None}
        bridge = bridge_host(obj)
        if bridge is None or bridge["host_id"] != self._host:
            return None
        self._last, self._said = now, None
        try:
            why = self.arbiter.sweep(self._beats())
        except Unread as exc:
            self._said = f"the beats cannot be read: {exc}"      # it lasts; a release is over at once
            return self._said
        return None if why is None else f"the phone was released: {why}"
