"""The children: the main session asks by a file, and the supervisor starts them, ends
the ones that outlive their duration, and says how each ended."""

from __future__ import annotations

import contextlib
import re
import secrets
from pathlib import Path
from typing import Callable

from supervisor.idle import IDLE_S, idle_for
from supervisor.preflight import Verdict
from supervisor.sessions import CHILD_KINDS, Entry, Sessions
from supervisor.state import State
from supervisor.transcript import models

REQUESTS, ANSWERS, OUTCOMES, FINDINGS = "child-requests", "child-answers", "child-outcomes", "child-findings"
NAME = re.compile(r"\A[0-9a-f]{32}\Z")


def request(home: Path, nonce: str, token: str, kind: str, item: str, duration_s: int, brief: str) -> str:
    rid = secrets.token_hex(16)
    State(home).write(f"{REQUESTS}/{rid}", {"schema": 1, "nonce": nonce, "token": token, "kind": kind, "item": item,
                                            "duration_s": duration_s, "brief": brief})
    return rid


def answer(home: Path, rid: str) -> dict | None:
    return State(home).read(f"{ANSWERS}/{rid}")


def outcome(home: Path, token: str) -> str | None:
    """How a child ended, or None while it may run."""
    return (State(home).read(f"{OUTCOMES}/{token}") or {}).get("state")


def answered(home: Path, token: str) -> list[str] | None:
    """The models that answered in a child that is over, or None when nobody can say."""
    found = (State(home).read(f"{OUTCOMES}/{token}") or {}).get("models")
    return found if isinstance(found, list) and all(isinstance(m, str) for m in found) else None


class Children:
    def __init__(self, home: Path, sessions: Sessions, *, preflight: Callable[[], Verdict], grace_s: float,
                 longest_s: float, monotonic: Callable[[], float], stopped: Callable[[], str | None] = lambda: None):
        self._home, self._state, self._sessions, self._preflight = home, State(home), sessions, preflight
        self.grace_s, self.longest_s, self._monotonic, self._stopped = grace_s, longest_s, monotonic, stopped
        # This process started each of them, so its own clock measures them.
        self._since: dict[str, float] = {}
        self._idle: dict[str, float] = {}

    def step(self) -> str | None:
        every = self._sessions.children()
        stop = None
        with contextlib.suppress(Exception):      # what cannot be read ends no session
            stop = self._stopped() if every else None
        rows = self._sessions.cli.listing() if every else None      # one listing for the step
        left = [why for e in every for why in [self._watch(e, stop, rows)] if why is not None]
        folder = self._state.path(REQUESTS)
        names = sorted(p.name for p in folder.iterdir() if NAME.match(p.name)) if folder.is_dir() else []
        if names and self._preflight().code == 0:
            for rid in names:
                self._serve(rid)
        return "; ".join(left) or None

    def _over(self, entry: Entry, state: str) -> None:
        # Only now is its transcript whole. Whatever is wrong with that, the child is over.
        by = None
        if entry.kind == "review":
            try:
                by = [] if entry.session_id is None else models(self._home, entry.session_id)
            except MemoryError:         # one line can be of any length
                pass
        self._state.write(f"{OUTCOMES}/{entry.token}", {"schema": 1, "state": state, "models": by})
        self._sessions.close(entry)
        self._since.pop(entry.token, None)

    def _watch(self, entry: Entry, stop: str | None, rows) -> str | None:
        if self._sessions.ended(entry, rows):
            self._over(entry, "ended")
            return None
        if stop is not None:
            return self._end(entry, "stopped")
        state = self._sessions.state_of(entry, rows)
        idle = idle_for(self._idle, entry.token, state, self._monotonic())
        if state == "done" or idle > IDLE_S:
            return self._end(entry, "ended" if state == "done" else "blocked")
        since = self._since.setdefault(entry.token, self._monotonic())
        if self._monotonic() - since <= entry.duration_s + self.grace_s:
            return None
        return self._end(entry, "overdue")

    def _end(self, entry: Entry, state: str) -> str | None:
        if not self._sessions.end(entry):
            return f"the child {entry.token[:8]} will not end"
        self._over(entry, state)
        return None

    def _problem(self, obj: dict | None) -> str | None:
        if obj is None or obj.get("schema") != 1:
            return "the request cannot be read"
        main = self._sessions.live_main()
        if main is None or (obj.get("nonce"), obj.get("token")) != (self._sessions.nonce, main.token):
            return "the request is not of the main session"
        if obj.get("kind") not in CHILD_KINDS:
            return f"{obj.get('kind')!r} is not a kind of child"
        if not isinstance(obj.get("item"), str) or not isinstance(obj.get("brief"), str):
            return "the item and the brief are texts"
        if type(obj.get("duration_s")) is not int or not 0 < obj["duration_s"] <= self.longest_s:
            return "the duration is not one a child may have"
        return None

    def _serve(self, rid: str) -> None:
        obj = self._state.read(f"{REQUESTS}/{rid}")
        why = self._problem(obj)
        if why is not None:
            got = {"state": "refused", "why": why, "token": ""}
        else:
            made = self._sessions.start_child(obj["kind"], obj["duration_s"], obj["item"], obj["brief"])
            if isinstance(made, str):
                got = {"state": "failed", "why": made, "token": ""}
            else:
                self._since[made.token] = self._monotonic()
                got = {"state": "started", "why": "", "token": made.token}
        self._state.write(f"{ANSWERS}/{rid}", {"schema": 1, **got})
        self._state.remove(f"{REQUESTS}/{rid}")
