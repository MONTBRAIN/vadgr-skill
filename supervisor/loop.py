"""The loop lock and the fixed start order: the lock, the nonce, the sidecar."""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import Any, Callable

from commands.machine_lock import close_handle, open_exclusive
from supervisor.machine import Process
from supervisor.state import State

LOCK_FILE = "loop.lock"


class CannotBeNamed(Exception):
    """This process has no readable boot id or start time, so nothing could
    end it safely; it must not hold the loop."""


class Supervisor:
    def __init__(self, home: Path, platform: str, *, monotonic: Callable[[], float] = time.monotonic):
        self.home = Path(home)
        self.platform = platform
        self._monotonic = monotonic
        self.state = State(home)
        self.nonce: str | None = None
        self.process: Process | None = None
        self._handle: Any = None

    def start(self) -> bool:
        """False at once when another supervisor holds the lock, with nothing
        changed."""
        if self._handle is not None:
            raise RuntimeError("this supervisor already holds the loop")
        me = Process.me(self.platform)
        if me is None:
            raise CannotBeNamed("the boot id or the start time of this process cannot be read")
        self.home.mkdir(parents=True, exist_ok=True)
        handle = open_exclusive(self.home / LOCK_FILE, self.platform)
        if handle is None:
            return False
        try:
            # The nonce first: every session of an earlier supervisor fails its
            # next check before this one is named as the holder.
            nonce = secrets.token_hex(16)
            self.state.write_text("nonce", nonce)
            self.state.write("holder", {**me.to_dict(), "mono": self._monotonic()})
        except BaseException:
            close_handle(handle, self.platform)
            raise
        self._handle, self.nonce, self.process = handle, nonce, me
        return True

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            self.state.remove("holder")
        except OSError:
            pass  # a sidecar of an ended process names nobody
        finally:
            close_handle(handle, self.platform)


def holder(home: Path) -> Process | None:
    return Process.from_dict(State(home).read("holder"))


def holder_alive(home: Path, platform: str) -> bool:
    named = holder(home)
    return named is not None and named.alive(platform)


def is_current(home: Path, nonce: str | None) -> bool:
    return bool(nonce) and State(home).read_text("nonce") == nonce
