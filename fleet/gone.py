"""What a host that is out does: it is no longer enabled, and it has no role."""

from __future__ import annotations

import contextlib
from datetime import datetime
from pathlib import Path
from typing import Callable

from commands.gone import ENABLED_FILE, OFF_MAP, why_out
from commands.view import LedgerView
from ledger import gitcmd
from ledger.store import Ledger, LedgerUnreachable
from supervisor.cycle import say_enabled


class Out:
    """A chore of the supervisor. Only an admission writes the enabled file, and this takes it away."""

    def __init__(self, home: Path, ledger: Ledger, view: LedgerView, *, now: Callable[[], datetime], monotonic: Callable[[], float],
                 grace_s: float, interval_s: float):
        self._file, self._ledger, self._view = Path(home) / ENABLED_FILE, ledger, view
        self._now, self._monotonic, self.grace_s, self.interval_s = now, monotonic, grace_s, interval_s
        self._why: str | None = None
        self._fetched: float | None = None
        self._since: float | None = None         # off the map

    def barred(self) -> bool:
        """Whether this host has no role to hold, as the last step saw it."""
        return self._why is not None or not self._file.exists()

    def step(self) -> str | None:
        # An admission that ends while this reads writes a new file, and that one stays.
        now, there = self._monotonic(), self._file.exists()
        try:
            if self._fetched is None or now - self._fetched >= self.interval_s:
                self._fetched = now
                with contextlib.suppress(LedgerUnreachable):     # then the last fetch holds
                    self._view.refresh()
            why = why_out(self._view.host_map(), self._view.with_own(self._ledger), self._ledger.host_id)
        except (gitcmd.GitError, OSError, ValueError) as exc:
            return f"whether this host is out cannot be read: {exc}"
        self._why = why
        self._since = None if why != OFF_MAP else now if self._since is None else self._since
        # A map that is put right soon costs no admission: until then nothing of this host acts.
        if there and why is not None and (why != OFF_MAP or now - self._since >= self.grace_s):
            self._file.unlink(missing_ok=True)
        said = say_enabled(self._ledger, self._file.exists(), self._now(), why or "this host is not enabled")
        return said or (why if why == OFF_MAP else None)
