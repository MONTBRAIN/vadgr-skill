"""Starting the supervisor, which is all that any way of starting a loop does."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Callable

from commands.machine_lock import host_platform
from supervisor import process
from supervisor.detached import log_of, start
from supervisor.loop import holder
from supervisor.pairs import PairStore, SkillClone

ALREADY, STARTED = "supervisor already running", "supervisor started"
_POLL_S = 0.1


def command(home: Path) -> list[str]:
    """The installed pair, built again when it is torn, or else the previous one; this
    skill before any is installed; nothing when none can be had."""
    root, store = Path(process.__file__).resolve().parents[1], PairStore(home, SkillClone(Path(home) / "skill"))
    pairs = store.read()
    if pairs is None:
        return []
    if pairs.installed is not None:
        found = next((c for c in (pairs.installed, store.previous()) if c is not None and store.build(c) is None), None)
        if found is None:
            return []
        root = store.folder(found)
    return [sys.executable, "-B", str(root / "supervisor" / "process.py"), "--home", str(home)]


def supervise(home: Path, wait_s: float = 60, *, through: Callable[[], str | None] | None = None) -> str | None:
    """What happened, or None when no supervisor is up. With `through`, the system is asked to run the unit,
    which starts it, and this only waits for it."""
    # A live one first: the pair is read and built again only to start one.
    platform, before = host_platform(), holder(home)
    if before is not None and before.alive(platform):
        # Nothing to start, and its log stays where it writes: a rename under a
        # running writer succeeds on Linux and macOS, and a second one would
        # leave it writing to a file with no name.
        return ALREADY
    child = None
    if through is not None:
        if through() is not None:
            return None
    else:
        args = command(home)
        if not args:
            return None
        with log_of(home, "supervisor") as log:
            child = start(args, log)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        code = child.poll() if child is not None else None
        if code is not None:
            return ALREADY if code == 0 else None
        now = holder(home)
        if now is not None and now != before and now.alive(platform):
            return STARTED
        time.sleep(_POLL_S)
    return None
