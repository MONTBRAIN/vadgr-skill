"""The two scheduled workflows of the documents repository run where no host sees them stop, so the
hosts watch them: that each still succeeds, that the day's review cap is not used up, and what the
reviews cost. A host tells and does not act: it starts no run and changes no setting."""

from __future__ import annotations

import json
import threading
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

from gates.reviewed import artifacts, verdict_text
from ledger.records import Record
from oracle.answers import body
from supervisor.meter import is_usd
from supervisor.state import State
from verify.records import in_order
from verify.review_fetch import used_today

FILES = ("review.yml", "verify.yml")
# Three intervals of their schedule, 30 minutes, and one hour for the longest run.
LIMIT_S, INTERVAL_S = 3 * 1800 + 3600, 900
BOOK = "reviews-book"
_FORM = "%Y-%m-%dT%H:%M:%SZ"


# -- the readings -----------------------------------------------------------------------

def _time(value: Any) -> datetime:
    """GitHub gives a run's times in UTC with Z, and a workflow's with an offset."""
    when = datetime.fromisoformat(value) if isinstance(value, str) else None
    if when is None or when.tzinfo is None:
        raise ValueError("a time of GitHub cannot be read")
    return when.astimezone(timezone.utc)


def since(api: Any, docs: str, file: str, branch: str) -> datetime | None:
    """The end of the workflow's newest success, or its start when it has none; None when there is
    no such file, which the caller may believe once it has seen the repository."""
    path = f"repos/{docs}/actions/workflows/{file}"
    got = body(api, f"{path}/runs?status=success&branch={branch}&per_page=1", missing=True)
    if got is None:
        return None
    runs = got.get("workflow_runs") if isinstance(got, dict) else None
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
        raise ValueError(f"the runs of {file} cannot be read")
    if runs:
        return _time(runs[0].get("updated_at"))
    one = body(api, path, missing=True)
    return None if one is None else _time(one.get("created_at") if isinstance(one, dict) else None)


def _usd(text: str | None) -> float | None:
    try:
        usd = json.loads(text or "")["usd"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return usd if is_usd(usd) else None


def costs(api: Any, download: Callable[[str, int, Path], bool], home: Path, docs: str, branch: str, book: dict, today: str) -> dict:
    """The book with each verdict that it did not have, {run: [day, usd]}. A download that gives no
    answer is a ValueError."""
    start = max((day for day, _ in book.values()), default=today)
    out = {run: row for run, row in book.items() if row[0] >= start}
    for row in artifacts(api, docs, start, "9999"):
        run = row.get("workflow_run")
        if row.get("expired") is not False or not isinstance(run, dict) or type(run.get("id")) is not int or str(run["id"]) in out:
            continue
        if run.get("head_branch") == branch and run.get("head_repository_id") == run.get("repository_id"):
            text = verdict_text(lambda number, folder: download(docs, number, folder), home, run["id"])
            out[str(run["id"])] = [row["created_at"][:10], _usd(text)]
    return out


def book_of(state: State) -> dict:
    obj = state.read(BOOK) or {}
    runs = obj.get("runs") if obj.get("schema") == 1 else None
    whole = isinstance(runs, dict) and all(
        isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and (r[1] is None or is_usd(r[1])) for r in runs.values())
    return runs if whole else {}


# -- the chore --------------------------------------------------------------------------

def _background(work: Callable[[], Any]) -> Future:
    """A daemon thread, so a stop or a handover never waits for GitHub; it writes nothing."""
    done: Future = Future()

    def go() -> None:
        try:
            done.set_result(work())
        except BaseException as exc:      # the step reports it
            done.set_exception(exc)

    threading.Thread(target=go, name="hosted-reading", daemon=True).start()
    return done


def _newest(records: list[Record], kind: str, day: str | None = None) -> dict:
    found = [r for r in in_order([r for r in records if r.kind == kind and not r.opaque]) if day is None or r.body.get("day") == day]
    return found[-1].body if found else {}


class Hosted:
    def __init__(self, home: Path, api: Any, *, docs: Callable[[], str], download: Callable[[str, int, Path], bool],
                 mine: Callable[[], list[Record]], records: Callable[[], list[Record]], record: Callable[[str, dict], None],
                 cap: Callable[[], int], holds: Callable[[], bool], raise_it: Callable[[str, str], None],
                 monotonic: Callable[[], float], run: Callable[[Callable[[], Any]], Future] = _background):
        self._home, self._state, self._api, self._docs, self._download = Path(home), State(home), api, docs, download
        self._mine, self._records, self._record, self._cap, self._holds = mine, records, record, cap, holds
        self._raise, self._monotonic, self._run = raise_it, monotonic, run
        self._flight: Future | None = None
        self._due: float | None = None
        self._why: str | None = None
        self._pending: dict[str, str] = {}        # each escalation whose issue is not made yet

    def step(self) -> str | None:
        """Why the last reading failed, at each step until one succeeds."""
        now = self._monotonic()
        if self._flight is None and (self._due is None or now >= self._due):
            self._due = now + INTERVAL_S
            docs, book, conducts = self._docs, book_of(self._state), self._holds()
            self._flight = self._run(lambda: self._read(docs(), book, conducts))
        if self._flight is not None and self._flight.done():
            done, self._flight = self._flight, None
            self._why = self._apply(done)
        self._tell()
        return self._why

    def _read(self, docs: str, book: dict, conducts: bool) -> tuple:
        """GitHub's time, each file's last success, and the day's reviews or why they are not known."""
        answer = self._api.get(f"repos/{docs}")
        if answer.status != 200 or not isinstance(answer.body, dict) or not isinstance(answer.body.get("default_branch"), str):
            raise ValueError(f"{docs}: {answer.said}")
        branch, now = answer.body["default_branch"], parsedate_to_datetime(answer.headers.get("date", ""))
        stalls: Any = None
        reviews: Any = None
        try:
            stalls = {file: since(self._api, docs, file, branch) for file in FILES}
        except ValueError as exc:
            stalls = exc
        if conducts:
            today = f"{now:%Y-%m-%d}"
            try:
                reviews = (today, used_today(self._api.get, docs, branch, today),
                           costs(self._api, self._download, self._home, docs, branch, book, today))
            except (ValueError, OSError) as exc:
                reviews = exc
        return now, stalls, reviews

    def _apply(self, done: Future) -> str | None:
        try:
            now, stalls, reviews = done.result()
        except Exception as exc:         # whatever stopped it, the reading says nothing
            return f"the scheduled workflows cannot be read: {str(exc) or type(exc).__name__}"
        whys = []
        for part, got in ((lambda: self._stalls(stalls, now), stalls), (lambda: self._reviews(*reviews), reviews)):
            try:
                if isinstance(got, Exception):
                    raise got
                if got is not None:
                    part()
            except Exception as exc:
                whys.append(str(exc) or type(exc).__name__)
        return f"the scheduled workflows: {'; '.join(whys)}" if whys else None

    def _stalls(self, last: dict[str, datetime | None], now: datetime) -> None:
        new = {file: f"{when:{_FORM}}" for file, when in last.items() if when is not None and now - when > timedelta(seconds=LIMIT_S)}
        old = _newest(self._mine(), "hosted").get("stalled")
        old = old if isinstance(old, dict) else {}
        for file in FILES:
            if file not in new:
                self._pending.pop(f"workflow {file}", None)
        if new == old:
            return
        self._record("hosted", {"stalled": new})
        self._pending.update({f"workflow {file}": f"no success since {new[file]}" for file in new if file not in old})

    def _reviews(self, today: str, inputs: int, book: dict) -> None:
        if not self._holds():
            return                       # read by a holder that is gone
        self._state.write(BOOK, {"schema": 1, "runs": book})
        records, cap = self._records(), self._cap()
        for day in sorted({day for day, _ in book.values()} | {today}):
            old = _newest(records, "reviews", day)
            usd = round(sum(usd for at, usd in book.values() if at == day and usd is not None), 2)
            if day == today:
                new = {"day": day, "inputs": inputs, "cap": cap, "usd": usd}
            else:
                new = {**old, "usd": usd}          # its inputs are not counted again
            if new == old or (not old and (day != today or not inputs)):
                continue
            self._record("reviews", new)
            if day == today and inputs >= cap and not _reached(old):
                self._pending[f"review-cap {day}"] = f"{inputs} of {cap} reviews"
        for condition in [c for c in self._pending if c.startswith("review-cap ") and c != f"review-cap {today}"]:
            del self._pending[condition]

    def _tell(self) -> None:
        """Under HALT or at a rate limit no issue can be made, so it is tried at the next step."""
        for condition, why in list(self._pending.items()):
            try:
                self._raise(condition, why)
                del self._pending[condition]
            except Exception:
                pass


def _reached(body: dict) -> bool:
    inputs, cap = body.get("inputs"), body.get("cap")
    return type(inputs) is int and type(cap) is int and inputs >= cap


# -- what status shows ------------------------------------------------------------------

def lines(records: list[Record]) -> list[str]:
    """What the newest record of all the hosts says: a dead host's stall does not stay."""
    stalled = _newest(records, "hosted").get("stalled")
    out = []
    for file, when in sorted(stalled.items()) if isinstance(stalled, dict) else []:
        try:
            out.append(f"{file} no success since {datetime.strptime(when, _FORM):%m-%d %H:%M}")
        except (TypeError, ValueError):
            continue
    return out


def reviews_usd(records: list[Record], day: str) -> float:
    usd = _newest(records, "reviews", day).get("usd")
    return usd if is_usd(usd) else 0.0
