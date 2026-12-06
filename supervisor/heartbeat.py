"""The heartbeat: pushed on its own timer, so a long cycle never reads as a dead
host. It knows nothing of the alive stamp, so a live timer cannot hide a hung
cycle."""

from __future__ import annotations

import threading
import time
from typing import Callable

from supervisor.alive import Phase


def next_due(due: float, period_s: float, now: float) -> float:
    """From the time it was due and not from now, so slow pushes do not add up;
    a push longer than the period is followed by one at once, and no burst."""
    return max(due + period_s, now)


class Heartbeat:
    def __init__(self, push: Callable[[Phase], str | None], phase: Callable[[], Phase], period_s: float):
        self._push, self._phase, self.period_s = push, phase, period_s
        self._wake = threading.Event()
        self._stopped = threading.Event()
        # A daemon, so a push that never returns cannot keep the process.
        self.thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)
        self.last: str | None = None

    def start(self) -> None:
        self.thread.start()

    def beat_now(self) -> None:
        self._wake.set()

    def stop(self, wait_s: float = 5) -> None:
        self._stopped.set()
        self._wake.set()
        if self.thread.is_alive():
            self.thread.join(wait_s)

    def _run(self) -> None:
        due = time.monotonic()
        while not self._stopped.is_set():
            try:
                self.last = self._push(self._phase())
            except Exception as exc:  # one bad push must never end the timer
                self.last = f"{type(exc).__name__}: {exc}"
            due = next_due(due, self.period_s, time.monotonic())
            self._wake.wait(max(0.0, due - time.monotonic()))
            if self._wake.is_set():
                self._wake.clear()
                due = time.monotonic()
