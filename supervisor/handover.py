"""The handover from one pair to another, acknowledged, and the pin that asks for it."""

from __future__ import annotations

import secrets
import subprocess
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from ledger.records import Record
from supervisor.alive import Phase
from supervisor.canary import Flag, bad, bound, passed, wanted
from supervisor.pairs import PairStore, SkillClone
from supervisor.state import State

REQUEST, ACK = "exit-request", "handover-ack"
_POLL_S = 0.5


class Handover:
    def __init__(self, home: Path, platform: str, store: PairStore, clone: SkillClone, running: str | None, *,
                 start: Callable[[str, str], subprocess.Popen], hang_s: float, touch: Callable[[], None],
                 record: Callable[[str, dict], None]):
        self._state, self._store, self._clone, self._running = State(home), store, clone, running
        self._start, self.hang_s, self._touch, self._record = start, hang_s, touch, record
        self.target: str | None = None
        self.kind, self._id = "", ""
        self.gone = False                # acknowledged: this supervisor ends

    def request(self, commit: str, kind: str) -> str | None:
        """Ask the session to end at its next tick. The copy is built first, so that
        no session ends for a copy that cannot be."""
        if commit == self.target:
            return None
        why = self._store.build(commit)
        if why is not None:
            return why
        self.target, self.kind, self._id = commit, kind, secrets.token_hex(16)
        self._state.write(REQUEST, {"schema": 1, "id": self._id, "commit": commit})
        return None

    def withdraw(self) -> None:
        self.target = None
        self._state.remove(REQUEST)

    def _acknowledged(self, child: subprocess.Popen) -> bool:
        deadline = time.monotonic() + self.hang_s
        while time.monotonic() < deadline:
            self._touch()
            if (self._state.read(ACK) or {}).get("id") == self._id:
                return True
            if child.poll() is not None:
                return False
            time.sleep(_POLL_S)
        return False

    def proceed(self) -> str | None:
        """With no session live. None when the new copy acknowledged and this one
        must end; otherwise a reason, and this pair is the installed one again. Only a
        copy that started and did not answer is refused: one that cannot be built or
        started says nothing about its commit."""
        target, before = self.target, self._store.read()
        refused = before.refused
        child, why = None, self._store.build(target)
        if why is None:
            self._state.remove(ACK)
            try:
                # A crash from here on starts the new pair.
                self._store.write(replace(before, installed=target, refused=self._running if self.kind == "rollback" else before.refused))
                child = self._start(target, self._id)
                if self._acknowledged(child):
                    if self.kind == "rollback":
                        self._record("rollback", {"from": self._running, "to": target})
                    self.gone = True
                    return None
                why = f"the copy of {target[:8]} did not acknowledge"
                refused = target if self.kind == "pin" else before.refused
            except OSError as exc:
                why = f"the copy of {target[:8]} did not start: {exc}"
        if child is not None:
            child.kill()
            child.wait()
        self._store.write(replace(before, refused=refused))
        self._clone.checkout(self._running)
        self._record("handover-failed", {"from": self._running, "to": target, "why": why})
        self.withdraw()
        return why


class Pin:
    """The chore that follows the owner's pin, or with none the merged skill, and what it means for a start."""

    def __init__(self, store: PairStore, clone: SkillClone, running: str | None,
                 named: Callable[[], tuple[str | None, list[str]]], handover: Handover, *, host: str, flag: Flag,
                 records: Callable[[], list[Record]], fencing: Callable[[], int], date: Callable[[], datetime | None], interval_s: float,
                 monotonic: Callable[[], float] = time.monotonic, children: Callable[[], int] = lambda: 0):
        self._store, self._clone, self._running, self._named = store, clone, running, named
        self._handover, self._children, self._host, self._flag = handover, children, host, flag
        self._records, self._fencing, self._date = records, fencing, date
        self.interval_s, self._monotonic = interval_s, monotonic
        self._fetched: float | None = None
        self._unread: str | None = None                  # why the newest fetch failed
        self._failed: tuple[str, str] | None = None      # a copy that could not be built or started, until the next fetch

    def step(self) -> str | None:
        if self._running is None:
            return None
        pin, problems = self._named()
        said = list(problems)
        pairs = self._store.read()
        if pairs is None:
            return "the record of the pairs cannot be read"
        now = self._monotonic()
        if self._fetched is None or now - self._fetched >= self.interval_s or pin not in (None, pairs.installed, pairs.refused):
            self._fetched, self._failed = now, None
            self._unread = self._clone.fetch()
        said += [self._unread] if self._unread else []
        if pin is not None and pin == pairs.refused:
            said.append(f"the pin {pin[:12]} is refused: this host came back from it")
        records = self._records()
        want, why = wanted(pin, pairs, self._clone, records, self._host)
        said += [why] if why else []
        if pin is not None and want == pin and self._flag.counts(want):
            self._flag.remove()          # the owner wants it here, whatever it counts
        mine = pin is None and bound(records, want) == self._host and not passed(records, want) and not bad(records, want)
        if want != self._running:
            why = self._failed[1] if self._failed is not None and self._failed[0] == want else \
                (self._raise_flag(want) if mine else None) or self._ask(want)
            said += [why] if why else []
        else:
            if self._handover.target is not None and self._handover.kind == "pin":
                self._handover.withdraw()
            why = self._raise_flag(want) if mine else None
            said += [why] if why else []
        return "; ".join(said) or None

    def _ask(self, want: str) -> str | None:
        why = self._handover.request(want, "pin")
        if why is not None:
            self._failed = (want, why)
        return why

    def _raise_flag(self, commit: str) -> str | None:
        """The flag is there before any copy of that commit starts."""
        there = self._flag.read()
        if there is not None and there["commit"] == commit:
            return None
        if there is not None and (there["done"] or there["commit"] == self._store.read().refused):
            return "what the canary found last is not in the ledger yet"
        date = self._date()
        if date is None:
            return "GitHub gives no time, so this host takes no commit first"
        self._flag.write(commit, self._fencing(), date.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return None

    def gate(self) -> Phase | None:
        """Asked with no main session live, before a start. None lets it go on."""
        if self._running is None:
            return None
        target = self._handover.target
        if target is not None:
            if self._children() > 0:
                return Phase("waiting", "a handover waits for the children")
            there = self._flag.of(target)
            if there is not None:            # the lease can have moved since it was asked for
                self._flag.write(target, self._fencing(), there["date"])
            why = self._handover.proceed()
            if self._handover.gone:
                return Phase("waiting", "handed over")
            self._failed = (target, why)
        if self._clone.head() != self._running:
            why = self._clone.checkout(self._running)
            if why is not None:
                return Phase("waiting", why)
        return None

    def limit(self) -> None:
        """The failed-start limit, on a pair that never completed a tick here. The launcher alone comes
        back from a canary, since it has the count."""
        if self._running is None or self._flag.of(self._running) is not None:
            return
        previous = self._store.previous()
        if previous is not None:
            self._handover.request(previous, "rollback")

    def completed(self) -> None:
        if self._running is not None and not self._flag.counts(self._running):
            self.prove()

    def prove(self) -> None:
        self._store.completed(self._running)
        self._store.prune()
