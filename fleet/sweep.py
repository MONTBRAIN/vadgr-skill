"""The conductor deletes the snapshots and the evidence refs of each item that closed. They are of every
host that took part, and one that died cannot delete its own. An archive ref stays for ever."""

from __future__ import annotations

from typing import Callable

from commands.view import LedgerView
from ledger import gitcmd
from ledger.records import Record
from obligations.named import by_item
from supervisor.cycle import SAME
from supervisor.worktrees import refreshed
from verify.records import current

_TIMEOUT_S, _REFS = 120, 100                     # of one command, whose length Windows limits
# The part of a ref that names its item.
_PLACES = {"wip": 4, "evidence": 3}


def closed(records: list[Record]) -> set[str]:
    out, of = set(), by_item(records)
    for name in {r.body.get("item") for r in records if r.kind == "item" and not r.opaque and isinstance(r.body.get("item"), str)}:
        try:
            item = current(of(name), name)
        except ValueError:
            continue                     # it is not known to be closed
        if item is not None and item.state == "closed":
            out.add(name)
    return out


def item_of(ref: str) -> str | None:
    """None for the probe of setup, which names a host alone."""
    parts = ref.split("/")
    place = _PLACES.get(parts[2]) if len(parts) > 2 else None
    return parts[place] if place is not None and len(parts) > place + 1 else None


class Sweep:
    def __init__(self, view: LedgerView, store_url: str, *, holds: Callable[[], bool], interval_s: float, monotonic: Callable[[], float]):
        self._view, self._store, self._holds, self.interval_s, self._monotonic = view, store_url, holds, interval_s, monotonic
        self._done: set[str] | None = None       # the closed items of the last sweep; none since this host took the role
        self._last: float | None = None

    def step(self) -> str | None:
        if not self._holds():
            self._done = None
            return None
        now = self._monotonic()
        if self._last is not None and now - self._last < self.interval_s:
            return SAME
        self._last = now
        over = closed(self._view.all_records())
        if over == self._done:
            return None
        why = refreshed(self._view)
        if why is not None:
            return why
        if self._view.halted() is not None:
            return None
        listed = gitcmd.run(self._view.clone, "ls-remote", self._store, *(f"refs/vadgr/{kind}/*" for kind in _PLACES), timeout=_TIMEOUT_S).stdout
        refs = [name for name in (line.partition("\t")[2] for line in listed.splitlines()) if item_of(name) in over]
        for at in range(0, len(refs), _REFS):
            gitcmd.run(self._view.clone, "push", "-q", "--no-verify", self._store, *(f":{name}" for name in refs[at:at + _REFS]), timeout=_TIMEOUT_S)
        self._done = over
        return None
