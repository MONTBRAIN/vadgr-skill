"""One supervisor cycle: what it does with the main session, and what it says about
itself."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from ledger.store import Ledger, PushOutcome
from supervisor import exits
from supervisor.alive import Phase, Stamp
from supervisor.exits import ExitRecord
from supervisor.preflight import Verdict, held_stop
from supervisor.sessions import Entry, Sessions
from supervisor.starts import Backoff, Ending, Starts, judge
from supervisor.state import State

NOT_ENABLED = "not-enabled"
SAME = "as it was"               # of a chore that did not look: it ends no condition and begins none
_OWN = {"recovery", "session-book", "sessions", "failed-starts", "start"}     # the conditions that are no chore's


@dataclass(frozen=True)
class Parts:
    state: State
    sessions: Sessions
    stamp: Stamp
    recovery: Any                                 # needed() and run()
    preflight: Callable[[], Verdict]
    starts: Starts
    backoff: Backoff
    ticks: Callable[[str], int]                   # completed by the session of a token
    log: Callable[[Entry], str]
    boot: Callable[[], str | None]
    beat: Callable[[], None]
    escalate: Callable[[str, str, bool], None]    # a condition, what is wrong, and that it lasts
    chores: dict[str, Callable[[], str | None]]   # each returns a reason, or None
    failed_limit: int
    grace_s: float                                # before a condition is escalated
    now: Callable[[], datetime]
    monotonic: Callable[[], float]
    lasting: Callable[[], set[str]] = set         # the conditions with no end on the ledger yet
    over: Callable[[str], None] = lambda condition: None
    ended: Callable[[Ending, ExitRecord | None], None] = lambda ending, record: None   # an end that was not planned
    gate: Callable[[], Phase | None] = lambda: None     # before a start
    gone: Callable[[], bool] = lambda: False            # handed over: this supervisor ends, and does nothing more
    limit: Callable[[], None] = lambda: None            # the failed-start limit was reached
    completed: Callable[[], None] = lambda: None        # a session completed its first tick
    unlock: Callable[[], None] = lambda: None           # a session is proved ended
    stopped: Callable[[], str | None] = lambda: None    # why no session of this host may go on


def _text(at: datetime | None) -> str | None:
    return None if at is None else at.strftime("%Y-%m-%dT%H:%M:%SZ")


class Cycle:
    def __init__(self, parts: Parts):
        self.parts = parts
        self._since: dict[str, float] = {}
        self._told: set[str] = set()
        self._ticked: set[str] = set()
        self._held_until: tuple[float, str, str, bool, str] | None = None     # a backoff

    def once(self) -> Phase:
        p = self.parts
        repairing = self._recover()
        if repairing is not None:
            return self._set(repairing)
        try:
            phase = self._session()
        except Exception as exc:
            phase = Phase("waiting", f"the cycle failed: {exc}")
            self._tell("start", phase.reason)
        self._set(phase)
        if p.gone():
            return phase
        for name, chore in p.chores.items():
            try:
                why = chore()
            except Exception as exc:
                why = str(exc) or type(exc).__name__
            if why is not SAME:
                self._tell(name, why)
            p.stamp.touch()
        for name in self._lasting() - p.chores.keys() - _OWN:
            self._tell(name, None)                # of a skill that had other chores
        return phase

    def _set(self, phase: Phase) -> Phase:
        changed = self.parts.stamp.phase != phase
        self.parts.stamp.set(phase)
        if changed:
            self.parts.beat()
        return phase

    def _lasting(self) -> set[str]:
        try:
            return self.parts.lasting()
        except Exception:
            return set()                          # nothing ends before it can be read

    def _tell(self, condition: str, why: str | None, grace_s: float | None = None) -> None:
        """Once for each time the condition lasts past its grace."""
        if not why:
            self._since.pop(condition, None)
            self._told.discard(condition)
            if condition in self._lasting():
                with contextlib.suppress(Exception):      # the next cycle tries again
                    self.parts.over(condition)
            return
        now = self.parts.monotonic()
        since = self._since.setdefault(condition, now)
        grace = self.parts.grace_s if grace_s is None else grace_s
        if condition in self._told or now - since < grace:
            return
        try:
            self.parts.escalate(condition, why, True)
            self._told.add(condition)
        except Exception:
            pass                                  # the next cycle tries again

    # -- the parts of a cycle ------------------------------------------------------

    def _recover(self) -> Phase | None:
        recovery = self.parts.recovery
        try:
            if not recovery.needed():
                self._tell("recovery", None)
                return None
            self._set(Phase("repairing", "the recovery after a restart"))
            reasons = recovery.run()
        except Exception as exc:
            reasons = [str(exc) or type(exc).__name__]
        for note in recovery.notes:
            with contextlib.suppress(Exception):          # a report: nothing waits for it
                self.parts.escalate("salvage", note, False)
        self._tell("recovery", "; ".join(reasons), 0)
        return Phase("repairing", "; ".join(reasons)) if reasons else None

    def _session(self) -> Phase:
        p = self.parts
        p.sessions.refresh()
        self._tell("session-book", "the session book cannot be read: every session of this host is ended at the "
                   "next start, and the book is written again" if p.sessions.unreadable() else None, 0)
        main = p.sessions.live_main()
        own = main is not None and main.nonce == p.sessions.nonce
        stop = self._stop() if own else None
        if own and (stop is not None or exits.read(p.state, main.token) is not None):
            p.sessions.end(main)          # a stop ends it, or it said that it is done, and it still runs
        if main is not None and p.sessions.ended(main):
            if own and stop is None:      # an end by a stop says nothing about the skill
                self._ended(main)
            p.sessions.close(main)
            p.unlock()
            main, own = None, False
        # An earlier supervisor's session is ended here, and says nothing about
        # the skill.
        reasons = p.sessions.sweep(spare_main=own)
        if own and stop is not None:
            reasons.append(f"the session will not end, and this host is stopped: {stop}")
        self._tell("sessions", "; ".join(reasons))
        if own:
            if p.ticks(main.token) > 0:
                self._completed(main.token)
            return Phase("running")
        if reasons:
            return Phase("waiting", "; ".join(reasons))
        held = p.gate()
        if held is not None:
            return held
        verdict = p.preflight()
        if verdict.code != 0:
            # What is outside this host is a stop of its own, and the time begins anew after it.
            self._tell("start", None if verdict.outside else verdict.reason)
            return Phase("waiting", verdict.reason, _text(verdict.until), verdict.outside, verdict.stop)
        if self._held_until is not None and p.monotonic() < self._held_until[0]:
            return Phase("waiting", *self._held_until[1:])
        self._set(Phase("ready"))
        started = p.sessions.start_main()
        if isinstance(started, str):
            self._tell("start", started)
            return Phase("waiting", started)
        return Phase("running")

    def _stop(self) -> str | None:
        with contextlib.suppress(Exception):      # what cannot be read ends no session
            return self.parts.stopped()
        return None

    def _completed(self, token: str) -> None:
        self._tell("start", None)
        if token in self._ticked:
            return
        self._ticked = {token}
        self._tell("failed-starts", None)
        self.parts.starts.completed_tick()
        self.parts.backoff.reset()
        self.parts.completed()

    def _ended(self, main: Entry) -> None:
        p = self.parts
        record = exits.read(p.state, main.token)
        ticked = p.ticks(main.token) > 0 or (record is not None and record.ticks > 0)
        if ticked:
            self._completed(main.token)
        try:
            log = p.log(main)
        except Exception:
            log = ""
        ending = judge(main, record, boot=p.boot(), proven=p.starts.proven, preflight_passed=True, log=log)
        if ending.kind == "later" and not ticked:     # which counts against no copy, so only this tells
            self._tell("start", f"a session ended before its first tick: {record.reason if record is not None else 'it left no exit record'}")
        failed = p.starts.count(ending)
        self._tell("failed-starts", ending.why if failed >= p.failed_limit else None, 0)
        if ending.kind == "failed" and failed >= p.failed_limit:
            p.limit()
        if ending.kind != "planned":
            with contextlib.suppress(Exception):      # a chore tells of a ledger that takes no record
                p.ended(ending, record)
            wait = p.backoff.next()
            self._held_until = (p.monotonic() + wait, ending.why, _text(p.now() + timedelta(seconds=wait)), ending.outside, ending.stop)


def say_enabled(ledger: Ledger, enabled: bool, now: datetime, why: str = "this host is not enabled") -> str | None:
    """The conductor cannot see a local file, so its absence is a record."""
    held = held_stop(ledger.records(ledger.host_id), NOT_ENABLED, now) is not None
    if held is not enabled:
        return None
    ledger.append("stop", {"stop": NOT_ENABLED, "state": "cleared" if enabled else "set", "until": None,
                           "reason": "" if enabled else why})
    outcome = ledger.push()
    return None if outcome is PushOutcome.PUSHED else f"the ledger push is {outcome.value}"
