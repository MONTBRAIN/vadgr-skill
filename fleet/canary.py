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
from supervisor.canary import KIND, bad, bound, failed, newest_bound, passed
from supervisor.cycle import SAME
from supervisor.pairs import SkillClone
from supervisor.preflight import held_stop

_GONE = ("dead", "hiding")


def keeps(host: str, rows: list[str], records: list[Record], pinned: Callable[[str], bool], now: datetime) -> bool:
    """Whether that host can still count for the commit that it has."""
    mine = [r for r in records if r.host == host]
    return host in rows and host not in retired(records) and not pinned(host) and held_stop(mine, "owner", now) is None


def gone(host: str, verdicts: dict[str, Verdict]) -> bool:
    return host in verdicts and verdicts[host].name in _GONE


def chosen(rows: list[str], me: str, verdicts: dict[str, Verdict], records: list[Record], pinned: Callable[[str], bool], now: datetime,
           last: str | None) -> str | None:
    """The lowest id that is well and can take work, or else that is not dead. The conductor, and the host
    that failed with the last commit, come last."""
    able = [h for h in rows if keeps(h, rows, records, pinned, now) and not gone(h, verdicts) and unfit(records, h, now) is None]
    well = [h for h in able if h == me or (h in verdicts and verdicts[h].name in ("healthy", "idle"))]
    for group in ([h for h in well if h not in (me, last)], [h for h in able if h not in (me, last)], able):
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
        self._away: tuple[str | None, str | None, float] | None = None         # a commit, its dead host, and since when

    def step(self) -> str | None:
        now = self._monotonic()
        if not self._holds():
            return None
        if self._last is not None and now - self._last < self.interval_s:
            return SAME
        self._last = now
        try:
            self._view.refresh()
            return SAME if self._view.halted() is not None else self._bind()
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
            return SAME                  # who is well is not known yet
        now = self._date()
        if now is None:
            return "no host is bound to the newest skill commit: GitHub gives no time"
        last = newest_bound(records, line)
        host = bound(records, last) if last is not None else None
        again = failed(records, line, now, self._constants()["canary_window_s"])
        dead = host is not None and gone(host, verdicts)
        over = self._over(last, host, dead)
        if host is None or again is not None or (dead and (over or last != line[0])) or not keeps(host, rows, records, self._pinned, now):
            host = chosen(rows, me, verdicts, records, self._pinned, now, again)
        elif not passed(records, last):
            return None                  # it still counts for it
        if host is None:
            return "no host can take the newest skill commit first"
        L.conductor_record(self._ledger, "judgement", {"what": KIND, "commit": line[0], "host": host, "date": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
        return None

    def _over(self, commit: str | None, host: str | None, dead: bool) -> bool:
        """Whether a dead host had the time to come back from that commit. One that the commit itself has
        killed says that it is bad, after its failed starts, and no other host takes it before that."""
        now, c = self._monotonic(), self._constants()
        if not dead:
            self._away = None
            return False
        if self._away is None or self._away[:2] != (commit, host):
            self._away = (commit, host, now)
        return now - self._away[2] >= c["failed_start_limit"] * (c["supervisor_hang_limit_s"] + c["revival_cadence_s"])

    def _pinned(self, host: str) -> bool:
        return self._view.skill_pin(host)[0] is not None
