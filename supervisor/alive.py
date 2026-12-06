"""The alive stamp, which only the lock holder writes, and the hang rule that
reads it. Every time here is the monotonic clock, which counts from the boot
and which every process of one boot shares, so no clock step moves it."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from supervisor.machine import Process
from supervisor.state import State

PHASES = ("running", "ready", "repairing", "waiting")
STAMP, SIDECAR = "alive", "holder"


@dataclass(frozen=True)
class Phase:
    name: str
    reason: str = ""
    until: Any = None      # the end of a backoff
    outside: bool = False  # a wait outside this host's own fault
    stop: str = ""         # what it is recorded as when it lasts

    def __post_init__(self):
        if self.name not in PHASES:
            raise ValueError(f"{self.name!r} is not a phase")
        if self.name == "waiting" and not self.reason:
            raise ValueError("a wait has a reason")


class Stamp:
    def __init__(self, state: State, process: Process, nonce: str, copy_hash: str,
                 monotonic: Callable[[], float] = time.monotonic):
        self._state, self._process, self._nonce = state, process, nonce
        self._copy, self._monotonic = copy_hash, monotonic
        self.phase: Phase | None = None

    def set(self, phase: Phase) -> None:
        self.phase = phase
        self.touch()

    def touch(self) -> None:
        if self.phase is None:
            raise RuntimeError("the stamp has no phase yet")
        try:
            self._state.write(STAMP, {
                **self._process.to_dict(), "nonce": self._nonce, "copy": self._copy, "phase": self.phase.name,
                "reason": self.phase.reason, "until": self.phase.until, "mono": self._monotonic()})
        except OSError:
            pass  # the next stamp comes; a disk that stays full reads as a hang


def _time(obj: dict | None) -> float | None:
    value = (obj or {}).get("mono")
    return float(value) if type(value) in (int, float) else None


def last_sign(home: Path, platform: str, now: float | None = None) -> float | None:
    """The living holder's last stamp, or its start before the first one. None
    when no living holder is named, or when it says nothing about its time."""
    state = State(home)
    sidecar = state.read(SIDECAR)
    named = Process.from_dict(sidecar)
    start = _time(sidecar)
    if named is None or start is None or not named.alive(platform):
        return None
    stamp = state.read(STAMP)
    at = _time(stamp)
    if at is None or Process.from_dict(stamp) != named or stamp.get("nonce") != state.read_text("nonce"):
        return start
    if now is not None and at > now:
        return start
    return at  # of this nonce, so later than the start


SIGN_S = 60.0


@contextmanager
def alive_during(touch: Callable[[], None], sign_s: float = SIGN_S) -> Iterator[None]:
    """Signs of life while one call runs that can outlast the hang limit and
    has a time limit of its own, such as a new clone or a set of snapshots.
    A call with no limit of its own must never run inside it: it would hide a
    hang for good."""
    done = threading.Event()

    def sign() -> None:
        while not done.wait(sign_s):
            try:
                touch()
            except Exception:
                pass                     # the call's own stamp comes when it ends

    thread = threading.Thread(target=sign, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(5)


def hung(home: Path, platform: str, limit_s: float, monotonic: Callable[[], float] = time.monotonic) -> bool:
    now = monotonic()
    sign = last_sign(home, platform, now)
    return sign is not None and now - sign > limit_s
