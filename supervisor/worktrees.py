"""The worktrees that hold this host's own work, their snapshots, and the locks that an
ended session left."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Callable

from commands.view import LedgerView
from ledger.store import LedgerUnreachable
from supervisor.alive import SIGN_S, alive_during
from supervisor.cycle import SAME
from supervisor.recovery import stale_locks
from supervisor.snapshot import Snapshots, Worktree
from supervisor.state import State

UNLOCK_OWED = "unlock-owed"

BOOK = "worktrees"


class Registry:
    def __init__(self, home: Path):
        self._home, self._state = Path(home), State(home)

    def read(self) -> list[Worktree]:
        """One that cannot be read is an error, and never an empty list: what it names
        would lose its snapshots."""
        if not self._state.path(BOOK).exists():
            return []
        obj = self._state.read(BOOK) or {}
        try:
            if obj["schema"] != 1:
                raise ValueError
            return [Worktree(Path(w["path"]), str(w["repo"]), str(w["item"]), str(w["branch"]), int(w["epoch"]))
                    for w in obj["worktrees"]]
        except (KeyError, TypeError, ValueError):
            raise ValueError("the record of the worktrees cannot be read") from None

    def _write(self, rows: list[Worktree]) -> None:
        self._state.write(BOOK, {"schema": 1, "worktrees": [{**asdict(w), "path": str(w.path)} for w in rows]})

    def add(self, worktree: Worktree) -> None:
        folder = (self._home / "worktrees").resolve()
        path = Path(worktree.path).resolve()
        if path == folder or not path.is_relative_to(folder):
            raise ValueError(f"{worktree.path} is not under the worktrees of this host")
        self._write([w for w in self.read() if w.key != worktree.key] + [worktree])

    def remove(self, key: str) -> None:
        self._write([w for w in self.read() if w.key != key])


def holds(view: LedgerView, host_id: str, item: str, epoch: int) -> bool:
    """Whether the newest assignment of the item is this host's, under this epoch."""
    found = [r.body for r in view.all_records() if r.kind == "assignment" and not r.opaque
             and r.body.get("item") == item and type(r.body.get("epoch")) is int]
    newest = max((b["epoch"] for b in found), default=None)
    return newest == epoch and {b.get("host") for b in found if b["epoch"] == newest} == {host_id}


def snapshot_chore(home: Path, snapshots: Snapshots, listed: Callable[[str], bool],
                   touch: Callable[[], None] = lambda: None, sign_s: float = SIGN_S) -> Callable[[], str | None]:
    """Every worktree that is due, but none that waits for its resume: a torn one must
    not overwrite its good snapshot."""
    registry = Registry(home)

    def chore() -> str | None:
        said: dict[str, str] = {}
        every = registry.read()
        mine = [w for w in every if not listed(w.key)]
        # Each git call of a snapshot has its own time limit; many of them can
        # still outlast the hang limit.
        with alive_during(touch, sign_s):
            for w in snapshots.due(mine):
                got = snapshots.run(w)
                if got.kind not in ("stored", "nothing"):
                    said[w.key] = f"{got.kind} {got.why}".strip()
        failing = dict(snapshots.failing(every))      # between two attempts too
        said = {**{w.key: failing[w.key] for w in mine if w.key in failing}, **said}
        # Nobody looks at one that waits: what was wrong with it still is.
        return "; ".join(f"{key}: {why}" for key, why in said.items()) or (SAME if failing else None)
    return chore


def refreshed(view: LedgerView) -> str | None:
    try:
        view.refresh()
        return None
    except LedgerUnreachable as exc:
        return str(exc)


def unlock(home: Path, git_running: Callable[[], bool | None]) -> str | None:
    """After a session is proved ended, so that a kill during a commit wedges nothing. Why it waits,
    or None when it is done."""
    home = Path(home)
    repos = [home / "ledger", *((home / "repos").iterdir() if (home / "repos").is_dir() else [])]
    locks = [path for repo in repos for path in stale_locks(repo)]
    state = State(home)
    running = git_running() if locks else False
    if running is not False:
        # A git process at this moment, such as the heartbeat's push: a later
        # cycle does it (`unlock_chore`).
        state.write_text(UNLOCK_OWED, "owed")
        return ("the locks of an ended session wait while a git process runs on this machine" if running
                else "the locks of an ended session wait: the processes of this machine cannot be listed")
    for path in locks:
        path.unlink(missing_ok=True)
    state.remove(UNLOCK_OWED)
    return None


def unlock_chore(home: Path, git_running: Callable[[], bool | None]) -> Callable[[], str | None]:
    """The unlock that a session's end owes, until it is done. Only an owed one:
    a lock of a live session is never removed before its end is proved."""
    state = State(home)

    def chore() -> str | None:
        return unlock(home, git_running) if state.read_text(UNLOCK_OWED) is not None else None
    return chore
