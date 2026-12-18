"""The recovery after a boot id change, before any session starts: the flag, the
stale locks, git's own check, and only then the new boot id."""

from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from commands.clones import remove_tree
from ledger import gitcmd
from supervisor.alive import SIGN_S, alive_during
from supervisor.machine import boot_id
from supervisor.state import State

BOOT, FLAG = "boot", "recovery"
_MARGIN_S = 60


def stale_locks(repo: Path) -> list[Path]:
    """Lock files that a cut left, which git's own check does not report."""
    folder = Path(repo) / ".git"
    if not folder.is_dir():
        return []
    return [p for p in folder.rglob("*") if p.is_file() and (p.name.endswith(".lock") or p.name == "gc.pid")]


def since_boot_s() -> float:
    """The seconds since this boot, a suspend included: monotonic time leaves it out on Linux and macOS, so after
    a VM was paused a lock of this boot would look older than the boot."""
    if sys.platform.startswith("linux"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    if sys.platform == "darwin":
        return time.clock_gettime(time.CLOCK_MONOTONIC)       # on macOS it goes on while the system sleeps
    return time.monotonic()


def before_this_boot(path: Path, *, now: float | None = None, up_s: float | None = None) -> bool:
    """Whether a file was last written before this boot, so no process of it can hold
    it. A clock that went back says no, and then git itself is asked."""
    now, up_s = time.time() if now is None else now, since_boot_s() if up_s is None else up_s
    try:
        return now - path.stat().st_mtime > up_s + _MARGIN_S
    except OSError:
        return False


def sound(repo: Path, touch: Callable[[], None]) -> bool:
    """Git's own check of everything it has, with a sign of life on each line."""
    repo = Path(repo)
    if not (repo / ".git").exists():
        return False
    touch()
    try:
        process = subprocess.Popen(["git", "fsck", "--full", "--no-dangling", "--progress"], cwd=repo,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        while process.stdout.read(64):
            touch()
        process.stdout.close()
        code = process.wait()
    except OSError:
        return False
    touch()
    return code == 0


def _flag(state: State) -> list[str] | None:
    """None when it is there and cannot be read: then it lists everything."""
    if not state.path(FLAG).exists():
        return []
    keys = (state.read(FLAG) or {}).get("worktrees")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        return None
    return keys


def listed(state: State, key: str) -> bool:
    flag = _flag(state)
    return flag is None or key in flag


def compared(state: State, key: str, every: list[str]) -> None:
    flag = _flag(state)
    left = every if flag is None else flag
    state.write(FLAG, {"schema": 1, "worktrees": [k for k in left if k != key]})


def opens(repo: Path) -> bool:
    try:
        return gitcmd.run(Path(repo), "rev-parse", "--verify", "-q", "HEAD^{tree}", timeout=60, check=False).returncode == 0
    except (gitcmd.GitError, OSError):
        return False


class Note(str):
    """What a new clone tells once and holds no repair for."""


class Recovery:
    def __init__(
        self,
        home: Path,
        platform: str,
        *,
        worktree_keys: Callable[[], list[str]],
        clones: list[Path],
        git_running: Callable[[], bool | None],
        reclone: Callable[[Path], str | None],
        touch: Callable[[], None],
        vital: list[Path] | None = None,
        sign_s: float = SIGN_S,
    ):
        # Without them nothing else can be done or told, so they are repaired in any boot.
        self._vital = [Path(p) for p in vital or []]
        self._state, self._platform = State(home), platform
        self._keys, self._clones = worktree_keys, [Path(c) for c in clones]
        self._git_running, self._reclone, self._touch = git_running, reclone, touch
        self._sign_s = sign_s
        self.notes: list[str] = []       # of the last run, told once

    def needed(self) -> bool:
        if not all(opens(p) for p in self._vital):
            return True
        boot = boot_id(self._platform)
        # Unread is no proof of a new boot: a full recovery flags every worktree
        # for its resume. The next cycle reads it again.
        return boot is not None and self._state.read_text(BOOT) != boot

    # -- the flag ------------------------------------------------------------

    def listed(self, key: str) -> bool:
        return listed(self._state, key)

    def compared(self, key: str) -> None:
        compared(self._state, key, self._keys())

    # -- the run ----------------------------------------------------------------

    def _set_aside(self, repo: Path) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        while True:
            aside = repo.with_name(f"{repo.name}.damaged-{stamp}")
            if not aside.exists():
                break
            stamp += "x"
        repo.rename(aside)

    def _repair(self, repo: Path) -> str | None:
        locks = stale_locks(repo)
        if not all(before_this_boot(path) for path in locks):
            running = self._git_running()
            if running is not False:
                # A child that outlived its session may hold one of them.
                return f"{repo.name} has lock files, and a git process may still run"
        for path in locks:
            path.unlink(missing_ok=True)
        if sound(repo, self._touch):
            return None
        if (repo / ".git").exists():
            self._set_aside(repo)
        elif repo.exists():
            remove_tree(repo)           # no commit is in it, and set aside it would hide a copy that has some
        # A new clone has its own time limit and can outlast the hang limit.
        with alive_during(self._touch, self._sign_s):
            why = self._reclone(repo)
        if isinstance(why, Note):
            self.notes.append(f"{repo.name}: {why}")
            why = None
        if why is not None:
            return f"{repo.name}, a new clone: {why}"
        self._touch()
        return None if sound(repo, self._touch) else f"{repo.name} is not sound after a new clone"

    def run(self) -> list[str]:
        self.notes = []
        keys, flag = self._keys(), _flag(self._state)
        self._state.write(FLAG, {"schema": 1, "worktrees": sorted({*keys, *(flag or [])})})
        reasons = []
        for repo in self._clones:
            try:
                why = self._repair(repo)
            except OSError as exc:
                why = f"{repo.name}: {exc}"
            if why is not None:
                reasons.append(why)
        boot = boot_id(self._platform)
        if boot is None:
            reasons.append("the boot id cannot be read")
        if not reasons:
            self._state.write_text(BOOT, boot)
        return reasons
