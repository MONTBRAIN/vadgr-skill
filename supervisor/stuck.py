"""A session that hangs is ended by the supervisor, earlier than the conductor would give
its work away, and never one that declared what it does."""

from __future__ import annotations

from typing import Callable

from supervisor import ticks
from supervisor.idle import IDLE_S, idle_for
from supervisor.sessions import Sessions
from supervisor.state import State


class Stuck:
    def __init__(self, state: State, sessions: Sessions, *, stuck_s: float, past_stuck_s: float, past_declared_s: float,
                 boot: Callable[[], str | None], monotonic: Callable[[], float]):
        self._state, self._sessions, self._boot, self._monotonic = state, sessions, boot, monotonic
        self.stuck_s, self.past_stuck_s, self.past_declared_s = stuck_s, past_stuck_s, past_declared_s
        self._first: dict[str, float] = {}
        self._idle: dict[str, float] = {}

    def step(self) -> str | None:
        main = self._sessions.live_main()
        if main is None or main.nonce != self._sessions.nonce:
            return None
        if idle_for(self._idle, main.token, self._sessions.state_of(main), self._monotonic()) > IDLE_S:
            return None if self._sessions.end(main) else "a session that waits for nobody will not end"
        now, mine = self._monotonic(), ticks.read(self._state, main.token)
        self._first = {main.token: self._first.get(main.token, now)}
        same = mine.boot == self._boot()
        sign = mine.mono if same and mine.mono is not None else self._first[main.token]
        limit = sign + self.stuck_s + self.past_stuck_s
        if same and mine.doing is not None:
            limit = max(limit, mine.doing.until + self.past_declared_s)
        if now <= limit:
            return None
        return None if self._sessions.end(main) else "a hung session will not end"
