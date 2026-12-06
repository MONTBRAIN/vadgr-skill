"""ledger.lock: one writer of the ledger clone at a time, across threads and processes."""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path
from typing import Callable

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# What msvcrt.locking raises while another process holds the byte.
_CONTENTION = frozenset({errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)})


class LedgerLock:
    """An exclusive operating-system file lock, re-entrant in one thread, so a
    claim can call the push procedure without deadlock, and exclusive across
    threads. on_enter runs each time the lock is first taken."""

    def __init__(self, path: Path, poll_s: float = 0.05, on_enter: Callable[[], None] | None = None):
        self.path = Path(path)
        self.poll_s = poll_s
        self._on_enter = on_enter
        self._thread = threading.RLock()
        self._depth = 0
        self._fh = None

    def __enter__(self) -> "LedgerLock":
        self._thread.acquire()
        try:
            if self._depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fh = open(self.path, "a+b")
                try:
                    self._acquire(fh)
                except BaseException:
                    fh.close()
                    raise
                self._fh = fh
                self._depth = 1
                try:
                    if self._on_enter is not None:
                        self._on_enter()
                except BaseException:
                    self._depth = 0
                    self._fh = None
                    try:
                        self._release(fh)
                    finally:
                        fh.close()
                    raise
            else:
                self._depth += 1
        except BaseException:
            self._thread.release()
            raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            self._depth -= 1
            if self._depth == 0:
                fh, self._fh = self._fh, None
                try:
                    self._release(fh)
                finally:
                    fh.close()
        finally:
            self._thread.release()

    def _acquire(self, fh) -> None:
        if os.name == "nt":
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    return
                except OSError as exc:
                    if exc.errno not in _CONTENTION:
                        raise
                    time.sleep(self.poll_s)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)

    def _release(self, fh) -> None:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
