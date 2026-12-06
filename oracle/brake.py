"""The brake: after two oracle events within one evidence soak the system releases no new work,
and it lifts by itself after more than a soak with none."""

from __future__ import annotations

import threading
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from ledger.lease import NotHolder, place
from oracle.defects import Defect
from oracle.signals import number


@dataclass(frozen=True)
class Brake:
    state: str                 # on | off
    tripped_at: str | None
    lifts_after: str | None
    minors: tuple              # "<repository> <version>": the braked minors


OFF = Brake("off", None, None, ())


def _seconds(when: str) -> float:
    return datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def brake(defects: list[Defect], now: str, freeze: int, soak_s: float) -> Brake:
    on, tripped, minors, last = False, None, set(), 0.0
    seen: list[Defect] = []
    for one in sorted((d for d in defects if d.at <= now), key=lambda d: (d.at, d.key)):
        t = _seconds(one.at)
        if on and t - last > soak_s:
            on, tripped, minors = False, None, set()
        seen.append(one)
        window = [d for d in seen if t - _seconds(d.at) <= soak_s]
        if sum(d.weight for d in window) >= freeze:
            if not on:
                on, tripped = True, one.at
            minors |= {(d.repo, m) for d in window for m in d.minors if m}
        last = t
    if not on or _seconds(now) - last > soak_s:
        return OFF
    return Brake("on", tripped, _iso(last + soak_s), tuple(f"{repo} {m}" for repo, m in sorted(minors, key=lambda rm: (rm[0], number(rm[1])))))


INTERVAL_S = 3600


def newest(records: list) -> Brake | None:
    """The brake of the newest `brake` record, by its place in the lease."""
    rows = [r for r in records if r.kind == "brake" and not r.opaque]
    if not rows:
        return None
    b = max(rows, key=place).body
    return Brake(str(b.get("state")), b.get("tripped_at"), b.get("lifts_after"), tuple(b.get("minors") or ()))


def _body(b: Brake) -> dict:
    return {"state": b.state, "tripped_at": b.tripped_at, "lifts_after": b.lifts_after, "minors": list(b.minors)}


RETRY_S = 300


class Oracle:
    """The conductor's chore: a reading each interval while it holds the lease, run away from the
    supervisor's cycle, then each defect and each change of the brake recorded, and what is new
    reported."""

    def __init__(self, *, record: Callable[[str, dict], None], records: Callable[[], list],
                 reading: Callable[[dict], Any], constants: Callable[[], dict], holds: Callable[[], bool],
                 raise_it: Callable[[str, str], None], monotonic: Callable[[], float], now: Callable[[], str],
                 interval_s: float = INTERVAL_S, run: Callable[[Callable[[], Any]], Future] | None = None):
        self._record, self._records, self._reading, self._constants = record, records, reading, constants
        self._holds, self._raise, self._monotonic, self._now, self.interval_s = holds, raise_it, monotonic, now, interval_s
        self._run = run or self._background
        self._flight: Future | None = None
        self._started = 0.0
        self._due: float | None = None
        self._unreadable, self._failures = False, 0
        self._untimed: set = set()
        self._first_seen: dict[tuple[str, str], str] = {}
        self._pending: list[tuple[str, str]] = []

    @staticmethod
    def _background(work: Callable[[], Any]) -> Future:
        """A daemon thread, so a stop or a handover never waits for a reading; a git command it
        leaves running writes only the oracle's own refs, and the next reading reads again."""
        done: Future = Future()

        def go() -> None:
            try:
                done.set_result(work())
            except BaseException as exc:      # the step reports it
                done.set_exception(exc)

        threading.Thread(target=go, name="oracle-reading", daemon=True).start()
        return done

    def step(self) -> str | None:
        """Why the reading failed, on the step that found it; None on every other."""
        if not self._holds():
            if self._flight is not None and self._flight.done():
                self._flight, self._due = None, None     # read for a holder that is gone
            return None
        if self._flight is None:
            now = self._monotonic()
            if self._due is not None and now < self._due:
                return None
            self._seed()
            first_seen = dict(self._first_seen)
            self._started, self._flight = now, self._run(lambda: self._reading(first_seen))
        if not self._flight.done():
            return None
        done, self._flight = self._flight, None
        if not self._holds():
            self._due = None             # read for a holder that is gone: read again when held
            return None
        why = self._step(done)
        self._due = self._started + (RETRY_S if why is not None else self.interval_s)
        return why

    def _report(self, condition: str, why: str) -> None:
        try:
            self._raise(condition, why)
        except Exception:            # an issue that cannot be made now is made at the next step
            self._pending.append((condition, why))

    def _seed(self) -> None:
        """An untimed tag keeps the time its lone defect record has, across a restart."""
        try:
            rows = self._records()
        except Exception:                # the step that applies the reading reads them again
            return
        for r in rows:
            body = r.body if r.kind == "defect" and not r.opaque else {}
            key = body.get("key")
            if isinstance(key, str) and key.startswith("patch:") and body.get("kinds") == ["patch"] and isinstance(body.get("at"), str):
                name = (str(body.get("repo")), key[len("patch:"):])
                self._first_seen[name] = min(self._first_seen.get(name, body["at"]), body["at"])

    def _failed(self, exc: BaseException) -> str:
        why = f"the oracle cannot read: {str(exc) or type(exc).__name__}"
        self._failures += 1
        # One failed call among some seventy reads again in five minutes; two in a row are told.
        if self._failures >= 2 and not self._unreadable:
            self._unreadable = True
            self._report("oracle-unreadable", why)
        return why

    def _step(self, done: Future) -> str | None:
        pending, self._pending = self._pending, []
        for condition, why in pending:
            self._report(condition, why)
        try:
            reading = done.result()
        except Exception as exc:         # whatever stopped it, the reading says nothing
            return self._failed(exc)
        try:
            self._apply(reading)
        except NotHolder:
            return None                  # the role is gone, and so is the right to record
        except Exception as exc:
            return self._failed(exc)
        self._unreadable, self._failures = False, 0
        return None

    def _apply(self, reading) -> None:
        # An untimed tag counts from the first reading of this process that saw it.
        self._first_seen = {key: self._first_seen.get(key, reading.now) for key in reading.untimed}
        records = self._records()
        recorded: dict[str, dict] = {}
        for r in records:
            if r.kind == "defect" and not r.opaque and isinstance(r.body.get("key"), str):
                recorded[r.body["key"]] = r.body
        for d in reading.defects:
            body = {"key": d.key, "repo": d.repo, "minors": list(d.minors), "at": d.at, "weight": d.weight,
                    "kinds": list(d.kinds), "sources": list(d.sources)}
            old = recorded.get(d.key)
            if old is None or [old.get(k) for k in ("weight", "minors", "at", "kinds")] != [body[k] for k in ("weight", "minors", "at", "kinds")]:
                self._record("defect", body)
                if old is None:
                    self._report(f"defect {d.key}", f"{d.repo} {', '.join(d.minors) or '-'}: {', '.join(d.kinds)} at {d.at}, weight {d.weight}")
        for repo, tag in reading.untimed:
            if (repo, tag) not in self._untimed:
                self._untimed.add((repo, tag))
                self._report(f"untimed-tag {repo} {tag}", f"{repo} {tag} has no release and no push run, so it counts from when it was first seen")
        values = self._constants()
        b = brake(list(reading.defects), self._now(), values["oracle_events_freeze"], values["evidence_soak_attended_s"])
        old_brake = newest(records)
        mine = (b.state, b.tripped_at, b.lifts_after, b.minors)
        if old_brake is None or mine != (old_brake.state, old_brake.tripped_at, old_brake.lifts_after, old_brake.minors):
            self._record("brake", _body(b))
            if b.state == "on" and (old_brake is None or old_brake.state != "on"):
                self._report("brake", f"tripped at {b.tripped_at}, lifts after {b.lifts_after}, minors {', '.join(b.minors)}")


def shown(b: Brake | None, whole: bool = False) -> str:
    """The brake as status prints it, or as level prints it whole."""
    if b is None:
        return "brake -"
    if b.state != "on" or not whole:
        return f"brake {b.state}"
    return f"brake on, tripped at {b.tripped_at}, lifts after {b.lifts_after}, minors {', '.join(b.minors)}"
