"""The conductor binds each newly merged commit of the skill to one host, which takes it first."""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from commands.gone import retired
from commands.view import LedgerView
from fleet.hand import unfit
from fleet.verdicts import Verdict
from ledger import gitcmd
from ledger import lease as L
from ledger.records import Record
from ledger.store import Ledger, LedgerUnreachable
from supervisor.canary import KIND, age_s, bad, binding, passed
from supervisor.pairs import SkillClone
from supervisor.preflight import held_stop

_GONE = ("dead", "hiding")


def keeps(host: str, rows: list[str], verdicts: dict[str, Verdict], records: list[Record], pinned: Callable[[str], bool], now: datetime) -> bool:
    """Whether that host can still count for the commit that it has."""
    mine = [r for r in records if r.host == host]
    return host in rows and host not in retired(records) and not pinned(host) and held_stop(mine, "owner", now) is None \
        and (host not in verdicts or verdicts[host].name not in _GONE)


def chosen(rows: list[str], me: str, verdicts: dict[str, Verdict], records: list[Record], pinned: Callable[[str], bool], now: datetime,
           failed: str | None) -> str | None:
    """The lowest id that is well and can take work, or else that is not dead. The conductor, and the host
    that marked the last commit bad, come last."""
    able = [h for h in rows if keeps(h, rows, verdicts, records, pinned, now) and unfit(records, h, now) is None]
    well = [h for h in able if h == me or (h in verdicts and verdicts[h].name in ("healthy", "idle"))]
    for group in ([h for h in well if h not in (me, failed)], [h for h in able if h not in (me, failed)], able):
        if group:
            return min(group)
    return None


class Binder:
    """A chore of the conductor."""

    def __init__(self, ledger: Ledger, view: LedgerView, clone: SkillClone, *, verdicts: Callable[[], dict[str, Verdict]],
                 constants: Callable[[], dict], holds: Callable[[], bool], date: Callable[[], datetime | None], interval_s: float,
                 monotonic: Callable[[], float]):
        self._ledger, self._view, self._clone, self._verdicts = ledger, view, clone, verdicts
        self._constants, self._holds, self._date = constants, holds, date
        self.interval_s, self._monotonic, self._last = interval_s, monotonic, None

    def step(self) -> str | None:
        now = self._monotonic()
        if not self._holds() or (self._last is not None and now - self._last < self.interval_s):
            return None
        self._last = now
        try:
            self._view.refresh()
            return None if self._view.halted() is not None else self._bind()
        except (LedgerUnreachable, gitcmd.GitError, OSError) as exc:
            return f"no host is bound to the newest skill commit: {exc}"
        except L.NotHolder:
            return None                  # the role is gone, and so is the right to say it

    def _bind(self) -> str | None:
        line, records, verdicts = self._clone.line(), self._view.with_own(self._ledger), self._verdicts()
        if not line or passed(records, line[0]) or bad(records, line[0]):
            return None
        rows = [h["host_id"] for h in (self._view.host_map() or {"hosts": []})["hosts"]]
        me = self._ledger.host_id
        if any(h != me and (h not in verdicts or verdicts[h].name == "unknown") for h in rows if h not in retired(records)):
            return None                  # who is well is not known yet
        now = self._date()
        if now is None:
            return "no host is bound to the newest skill commit: GitHub gives no time"
        last = next((c for c in line if binding(records, c) is not None), None)
        host, at = binding(records, last) if last is not None else (None, None)
        failed = host if last is not None and bad(records, last) else None
        if host is not None and failed is None and keeps(host, rows, verdicts, records, self._pinned, now):
            age = age_s(at, now)
            if last == line[0] or (not passed(records, last) and age is not None and age < self._constants()["canary_window_s"]):
                return None              # it has the newest one, or it still counts for the one before
        else:
            host = chosen(rows, me, verdicts, records, self._pinned, now, failed)
        if host is None:
            return "no host can take the newest skill commit first"
        L.conductor_record(self._ledger, "judgement", {"what": KIND, "commit": line[0], "host": host, "date": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
        return None

    def _pinned(self, host: str) -> bool:
        return self._view.skill_pin(host)[0] is not None
