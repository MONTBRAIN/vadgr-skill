"""The handover from one pair to another, acknowledged, and the pin that asks for it."""

from __future__ import annotations

import secrets
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from supervisor.alive import Phase
from supervisor.pairs import PairStore, SkillClone, wanted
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
        self.kind, self._pin, self._id = "", "", ""
        self.gone = False                # acknowledged: this supervisor ends

    def request(self, commit: str, kind: str, pin: str | None) -> str | None:
        """Ask the session to end at its next tick. The copy is built first, so that
        no session ends for a copy that cannot be."""
        if commit == self.target:
            return None
        why = self._store.build(commit)
        if why is not None:
            return why
        self.target, self.kind, self._pin, self._id = commit, kind, pin, secrets.token_hex(16)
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
        must end; otherwise a reason, and this pair is the installed one again."""
        target, before = self.target, self._store.read()
        child, why = None, self._store.build(target)
        if why is None:
            self._state.remove(ACK)
            try:
                # A crash from here on starts the new pair.
                refused = self._pin if self.kind == "rollback" else before.refused
                self._store.write(replace(before, installed=target, refused=refused))
                child = self._start(target, self._id)
                if self._acknowledged(child):
                    if self.kind == "rollback":
                        self._record("rollback", {"from": self._running, "to": target, "pin": self._pin})
                    self.gone = True
                    return None
                why = f"the copy of {target[:8]} did not acknowledge"
            except OSError as exc:
                why = f"the copy of {target[:8]} did not start: {exc}"
        if child is not None:
            child.kill()
            child.wait()
        self._store.write(replace(before, refused=self._pin if self.kind == "pin" else before.refused))
        self._clone.checkout(self._running)
        self._record("handover-failed", {"from": self._running, "to": target, "why": why})
        self.withdraw()
        return why


class Pin:
    """The chore that follows the owner's pin, and what it means for a start."""

    def __init__(self, store: PairStore, clone: SkillClone, running: str | None,
                 named: Callable[[], tuple[str | None, list[str]]], handover: Handover,
                 children: Callable[[], int] = lambda: 0):
        self._store, self._clone, self._running, self._named = store, clone, running, named
        self._handover, self._children = handover, children
        self._last: str | None = None

    def step(self) -> str | None:
        if self._running is None:
            return None
        pin, problems = self._named()
        self._last = pin
        said = list(problems)
        pairs = self._store.read()
        if pairs is None:
            return "the record of the pairs cannot be read"
        if pin not in (None, pairs.installed, pairs.refused):
            why = self._clone.fetch()
            said += [why] if why else []
        if pin is not None and pin == pairs.refused:
            said.append(f"the pin {pin[:12]} is refused: this host came back from it")
        want, why = wanted(pin, pairs, self._clone)
        said += [why] if why else []
        if want != self._running:
            why = self._handover.request(want, "pin", pin)
            said += [why] if why else []
        elif self._handover.target is not None and self._handover.kind == "pin":
            self._handover.withdraw()
        return "; ".join(said) or None

    def gate(self) -> Phase | None:
        """Asked with no main session live, before a start. None lets it go on."""
        if self._running is None:
            return None
        if self._handover.target is not None:
            if self._children() > 0:
                return Phase("waiting", "a handover waits for the children")
            self._handover.proceed()
            if self._handover.gone:
                return Phase("waiting", "handed over")
        if self._clone.head() != self._running:
            why = self._clone.checkout(self._running)
            if why is not None:
                return Phase("waiting", why)
        return None

    def limit(self) -> None:
        """The failed-start limit, on a pair that never completed a tick here."""
        previous = self._store.previous() if self._running is not None else None
        if previous is not None:
            self._handover.request(previous, "rollback", self._last)

    def completed(self) -> None:
        if self._running is not None:
            self._store.completed(self._running)
            self._store.prune()
