"""The canary of the skill: one host takes a merged commit first, and the others take it when it has
proved itself there. What the ledger says of a commit is read from the last fetch, so no host acts
on a record that the others cannot see."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from commands.view import LedgerView
from ledger.records import Record
from ledger.store import Ledger, PushOutcome
from supervisor.pairs import Pairs, PairStore, SkillClone, is_commit
from supervisor.state import RevivalState
from verify.records import place

KIND, FLAG = "canary", "canary"
_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


# -- what the records say ----------------------------------------------------------------

def _said(records: list[Record], commit: str, result: str) -> list[Record]:
    return [r for r in records if r.kind == KIND and not r.opaque and r.body.get("commit") == commit and r.body.get("result") == result
            and isinstance(r.host, str)]


def _judged(records: list[Record], commit: str) -> list[Record]:
    return [r for r in records if r.kind == "judgement" and not r.opaque and r.body.get("what") == KIND and r.body.get("commit") == commit
            and isinstance(r.body.get("host"), str)]


def binding(records: list[Record], commit: str) -> tuple[str, object] | None:
    """The host that takes it first and the date of that: of the newest judgement, or with none of the
    lowest host that took it by itself."""
    judged = _judged(records, commit)
    if judged:
        body = max(judged, key=place).body
        return body["host"], body.get("date")
    taken = min(_said(records, commit, "taken"), key=lambda r: r.host, default=None)
    return None if taken is None else (taken.host, taken.body.get("date"))


def bound(records: list[Record], commit: str) -> str | None:
    found = binding(records, commit)
    return None if found is None else found[0]


def passed(records: list[Record], commit: str) -> bool:
    host = bound(records, commit)
    return host is not None and any(r.host == host for r in _said(records, commit, "passed"))


def bad(records: list[Record], commit: str) -> bool:
    """By any host that was ever bound to it: what failed once stays out."""
    hosts = {r.body["host"] for r in _judged(records, commit)} | {r.host for r in _said(records, commit, "taken")}
    return any(r.host in hosts for r in _said(records, commit, "bad"))


def follow(pairs: Pairs, line: list[str], records: list[Record], host: str) -> str | None:
    """The commit of the first-parent line that this host takes next, or None to stay. `line` has the
    newest first."""
    if pairs.installed is None:
        return next((c for c in line if passed(records, c) and not bad(records, c)), next((c for c in line if not bad(records, c)), None))
    if pairs.installed not in line:
        return None
    above = line[:min(line.index(c) for c in (pairs.installed, pairs.refused) if c in line)]
    return next((c for c in above if not bad(records, c) and (passed(records, c) or bound(records, c) == host)), None)


def wanted(pin: str | None, pairs: Pairs, clone: SkillClone, records: list[Record], host: str) -> tuple[str | None, str | None]:
    """The commit that this host must run, and what is wrong with its pin. A pin wins over the canary."""
    if pin is None or pairs.installed is None:
        stay = follow(pairs, clone.line(), records, host) or pairs.installed
    else:
        stay = pairs.installed
    why = None if stay is not None else "no commit of the skill can be taken: none can be read, or each one is marked bad"
    if pin is None or pin == pairs.refused or pin == stay:
        return stay, why
    if not clone.on_default(pin):
        return stay, f"the pin {pin[:12]} is not a commit that the owner merged"
    return pin, None


def age_s(date: object, now: datetime) -> float | None:
    try:
        return (now - datetime.strptime(date, _FORMAT).replace(tzinfo=timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return None


# -- the flag ----------------------------------------------------------------------------

class Flag:
    """The one place of what a commit has proved on this host, until the ledger has it. The launcher
    counts and writes `done`; the supervisor writes the rest."""

    def __init__(self, home: Path):
        self._state = RevivalState(home)

    def read(self) -> dict | None:
        obj = self._state.read(FLAG)
        if obj is None or obj.get("schema") != 1 or not is_commit(obj.get("commit")) or type(obj.get("fencing")) is not int \
                or not isinstance(obj.get("date"), str) or type(obj.get("done")) is not bool or type(obj.get("told")) is not bool:
            return None
        return obj

    def write(self, commit: str, fencing: int, date: str) -> None:
        self._state.write(FLAG, {"schema": 1, "commit": commit, "fencing": fencing, "date": date, "done": False, "told": False})

    def _set(self, name: str) -> None:
        there = self.read()
        if there is not None:
            self._state.write(FLAG, {**there, name: True})

    def done(self) -> None:
        self._set("done")

    def told(self) -> None:
        self._set("told")

    def remove(self) -> None:
        self._state.remove(FLAG)

    def of(self, commit: str | None) -> dict | None:
        """The flag, when it is of that commit. One of another commit says nothing."""
        there = self.read()
        return there if there is not None and there["commit"] == commit else None

    def counts(self, commit: str | None) -> bool:
        there = self.of(commit)
        return there is not None and not there["done"]


class Result:
    """A chore: what the flag says goes to the ledger, and only then the flag goes."""

    def __init__(self, flag: Flag, store: PairStore, running: str | None, ledger: Ledger, *, prove: Callable[[], None],
                 raise_it: Callable[[str, str], None], date: Callable[[], datetime | None], window_s: float, interval_s: float,
                 monotonic: Callable[[], float]):
        self._flag, self._store, self._running, self._ledger = flag, store, running, ledger
        self._prove, self._raise, self._date = prove, raise_it, date
        self.window_s, self.interval_s, self._monotonic = window_s, interval_s, monotonic
        self._looked: float | None = None

    def step(self) -> str | None:
        there = self._flag.read()
        pairs = self._store.read() if there is not None and self._running is not None else None
        if pairs is None:
            return None
        commit = there["commit"]
        if commit == self._running:
            return self._passed(commit) if there["done"] else self._late(there)
        if commit != pairs.refused:
            return None
        why = self._say(commit, "bad", "it did not prove itself here, and this host came back from it")
        if why is None:
            self._raise("canary-bad", f"the skill commit {commit[:12]} failed on this host, so no host takes it")
            self._flag.remove()
        return why

    def _passed(self, commit: str) -> str | None:
        why = self._say(commit, "passed", "")
        if why is None:
            self._prove()
            self._flag.remove()
        return why

    def _late(self, there: dict) -> str | None:
        now = self._monotonic()
        if there["told"] or (self._looked is not None and now - self._looked < self.interval_s):
            return None
        self._looked, date = now, self._date()
        age = None if date is None else age_s(there["date"], date)
        if age is not None and age > self.window_s:
            self._raise("canary-late", f"the skill commit {there['commit'][:12]} has not proved itself here in its window")
            self._flag.told()
        return None

    def _say(self, commit: str, result: str, why: str) -> str | None:
        """Why it is not in the ledger of the others yet. It is written once, however often it is pushed."""
        if not _said(self._ledger.records(self._ledger.host_id), commit, result):
            self._ledger.append(KIND, {"commit": commit, "result": result, **({"why": why} if why else {})})
        outcome = self._ledger.push() if self._ledger.pending() else PushOutcome.PUSHED
        return None if outcome is PushOutcome.PUSHED else f"what the canary found is not pushed: {outcome.value}"


class Alone:
    """A chore: with no conductor about, a host binds itself to the newest commit. A skill that starts no
    session leaves no conductor either, since a session claims the role, and the next merge can be its fix.
    The hosts wait in the order of their ids."""

    def __init__(self, ledger: Ledger, view: LedgerView, store: PairStore, clone: SkillClone, running: str | None, *,
                 silent: Callable[[], int], passes: Callable[[], bool], date: Callable[[], datetime | None], window_s: float,
                 monotonic: Callable[[], float]):
        self._ledger, self._view, self._store, self._clone, self._running = ledger, view, store, clone, running
        self._silent, self._passes, self._date, self.window_s, self._monotonic = silent, passes, date, window_s, monotonic
        self._since: float | None = None         # its preflight passed since then

    def step(self) -> str | None:
        now = self._monotonic()
        if self._running is None or not self._passes():
            self._since = None
            return None
        self._since = now if self._since is None else self._since
        windows = min(self._silent(), int((now - self._since) / self.window_s))
        if windows < 2 or windows < 2 + self._before():
            return None
        pairs, tip = self._store.read(), next(iter(self._clone.line()), None)
        if pairs is None or tip is None or tip in (self._running, pairs.refused) or self._pinned(self._ledger.host_id):
            return None
        records = self._view.all_records()
        if binding(records, tip) is not None or _said(self._ledger.records(self._ledger.host_id), tip, "taken"):
            return None                      # somebody has it, or the next push has it
        date = self._date()
        if date is None:
            return "GitHub gives no time, so this host takes no commit by itself"
        self._ledger.append(KIND, {"commit": tip, "result": "taken", "date": date.strftime(_FORMAT)})
        self._ledger.push()                  # what stays pending, the ledger chore pushes
        return None

    def _pinned(self, host: str) -> bool:
        return self._view.skill_pin(host)[0] is not None

    def _before(self) -> int:
        hosts = [h["host_id"] for h in (self._view.host_map() or {"hosts": []})["hosts"]]
        return sum(1 for host in hosts if host < self._ledger.host_id and not self._pinned(host))
