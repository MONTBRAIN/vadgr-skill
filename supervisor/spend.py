"""What this host spends in a day, by the agent's own report, and the budget stop."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

from ledger.store import Ledger, PushOutcome
from supervisor.meter import FOLDER, SESSION, is_usd
from supervisor.preflight import held_stop
from supervisor.state import State

BOOK = "spend"
_STEP_USD, _OLD_S, _SILENT_S = 1.0, 2 * 86400, 300


def github_time(api: Any) -> datetime | None:
    """The one trusted clock: no host's own, which a power cut moves."""
    try:
        return parsedate_to_datetime(api.get("rate_limit").headers["date"])
    except (KeyError, TypeError, ValueError):
        return None


def github_day(api: Any) -> date | None:
    now = github_time(api)
    return None if now is None else now.date()


def reported(home: Path) -> dict[str, tuple[float, float]]:
    """Each session's cost, and when it was last reported."""
    state, out = State(home), {}
    folder = state.path(FOLDER)
    for path in folder.iterdir() if folder.is_dir() else []:
        if not SESSION.match(path.name):
            continue
        obj = state.read(f"{FOLDER}/{path.name}")
        if obj is not None and obj.get("schema") == 1 and is_usd(obj.get("usd")):
            try:
                out[path.name] = (float(obj["usd"]), path.stat().st_mtime)
            except OSError:
                continue
    return out


class Spend:
    def __init__(self, home: Path, ledger: Ledger, *, today: Callable[[], date | None], ceiling: Callable[[], float],
                 live: Callable[[], tuple[str | None, datetime] | None], now: Callable[[], datetime]):
        self._home, self._state, self._ledger = Path(home), State(home), ledger
        self._today, self._ceiling, self._live, self._now = today, ceiling, live, now

    def _book(self) -> dict:
        obj = self._state.read(BOOK) or {}
        ok = (obj.get("schema") == 1 and isinstance(obj.get("day"), (str, type(None))) and is_usd(obj.get("usd"))
              and is_usd(obj.get("told")) and isinstance(obj.get("seen"), dict) and all(map(is_usd, obj["seen"].values())))
        # With none that can be read, every cost on disk counts: never a free day.
        return obj if ok else {"schema": 1, "day": None, "usd": 0.0, "told": 0.0, "seen": {}}

    @property
    def today_usd(self) -> float:
        return self._book()["usd"]

    def step(self) -> str | None:
        book, costs, day = self._book(), reported(self._home), self._today()
        for session, (usd, _) in costs.items():
            book["usd"] += max(0.0, usd - book["seen"].get(session, 0.0))
            book["seen"][session] = usd
        if day is not None and book["day"] != day.isoformat():
            # What was counted before any day was read belongs to the first one.
            if book["day"] is not None:
                book["usd"], book["told"] = self._since(book, costs), 0.0
            book["day"] = day.isoformat()
        self._prune(book, costs)
        self._state.write(BOOK, book)
        ceiling = self._ceiling()
        why = self._tell(book, ceiling)
        if day is None:
            return "the GitHub date cannot be read"
        return why or self._silent(costs)

    def _since(self, book: dict, costs: dict) -> float:
        """What this step itself added, which is of the new day."""
        before = (self._state.read(BOOK) or {}).get("usd", 0.0)
        return max(0.0, book["usd"] - before)

    def _prune(self, book: dict, costs: dict) -> None:
        for session, (_, at) in costs.items():
            if self._now().timestamp() - at > _OLD_S:
                self._state.remove(f"{FOLDER}/{session}")
        book["seen"] = {s: usd for s, usd in book["seen"].items() if s in costs}

    def _tell(self, book: dict, ceiling: float) -> str | None:
        held = held_stop(self._ledger.records(self._ledger.host_id), "budget", self._now())
        over, records = book["usd"] >= ceiling, []
        if book["usd"] - book["told"] >= _STEP_USD or (over and held is None):
            records.append(("spend", {"day": book["day"], "usd": round(book["usd"], 2), "ceiling": ceiling}))
        if over and held is None:
            records.append(("stop", {"stop": "budget", "state": "set", "until": self._next_day(book),
                                     "reason": f"spent ${book['usd']:.0f} of ${ceiling:.0f}"}))
        elif held is not None and not over:
            records.append(("stop", {"stop": "budget", "state": "cleared", "until": None, "reason": ""}))
        if not records:
            return None
        for kind, body in records:
            self._ledger.append(kind, body)
        self._state.write(BOOK, {**book, "told": book["usd"]})
        outcome = self._ledger.push()
        return None if outcome is PushOutcome.PUSHED else f"the ledger push is {outcome.value}"

    def _next_day(self, book: dict) -> str:
        day = date.fromisoformat(book["day"]) if book["day"] is not None else self._now().date()
        until = datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone.utc)
        if until <= self._now():
            # That day has ended and the new one cannot be read yet: still stopped,
            # an hour at a time, and never a record at every cycle.
            until = self._now() + timedelta(hours=1)
        return f"{until:%Y-%m-%dT%H:%M:%SZ}"

    def _silent(self, costs: dict) -> str | None:
        live = self._live()
        if live is None:
            return None
        session, started = live
        if session in costs or (self._now() - started).total_seconds() <= _SILENT_S:
            return None
        return "a live session reports no cost"
