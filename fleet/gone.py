"""Whether a host is out, which it is when it is retired or off the host map, and what it does then:
it is no longer enabled, and it has no role. An admission answers a retirement by its id, since two hosts
write the two records and no clock orders them."""

from __future__ import annotations

import contextlib
from datetime import datetime
from pathlib import Path
from typing import Callable

from commands.view import LedgerView
from ledger import gitcmd
from ledger.records import Record
from ledger.store import Ledger, LedgerUnreachable
from supervisor.cycle import say_enabled

ENABLED_FILE = "enabled"
RETIRED = "this host is retired: run /vadgr setup --readmit on it"
OFF_MAP = "the host map does not name this host"


def answered(records: list[Record], host: str) -> set[str]:
    """What every admission of that host answered. A later run of setup answers nothing."""
    rows = [r.body.get("answers") for r in records if r.kind == "setup" and not r.opaque and r.host == host and r.body.get("state") == "admitted"]
    return {one for row in rows if isinstance(row, list) for one in row if isinstance(one, str)}


def named_out(records: list[Record], host: str) -> list[str]:
    """The ids of what puts that host out, or asks for it."""
    return sorted(r.id for r in records if r.kind in ("retirement", "retire-request") and not r.opaque and r.body.get("host") == host)


def retired(records: list[Record]) -> set[str]:
    rows = [r for r in records if r.kind == "retirement" and not r.opaque and isinstance(r.body.get("host"), str)]
    return {r.body["host"] for r in rows if r.id not in answered(records, r.body["host"])}


def why_out(host_map: dict | None, records: list[Record], host: str) -> str | None:
    if host_map is not None and host not in [h["host_id"] for h in host_map["hosts"]]:
        return OFF_MAP
    return RETIRED if host in retired(records) else None


def out_here(ledger: Ledger) -> str | None:
    """The same for this host, by what its clone has. Nothing is fetched, and what is not there is no reason."""
    view = LedgerView(ledger.clone)
    try:
        host_map = view.host_map()
    except (gitcmd.GitError, OSError):
        host_map = None
    try:
        records = view.with_own(ledger)
    except (gitcmd.GitError, OSError):
        records = ledger.records(ledger.host_id)     # nothing was ever fetched
    return why_out(host_map, records, ledger.host_id)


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
