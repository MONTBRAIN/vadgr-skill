"""The lease in the supervisor's cycle: the facts of progress, the renewal, and what the
session may believe about the role."""

from __future__ import annotations

from typing import Callable

from ledger.store import Ledger
from supervisor import ticks
from supervisor.cycle import SAME
from supervisor.progress import Facts
from supervisor.renewal import Renewal
from supervisor.state import State

LEASE = "lease"
# The records that change a state. A heartbeat, a spend or an escalation changes none.
STATE_KINDS = frozenset({"assignment", "item", "cell", "obligation", "closure", "judgement", "completion"})


class Lead:
    def __init__(self, state: State, ledger: Ledger, renewal: Renewal, *, token: Callable[[], str | None],
                 boot: Callable[[], str | None], monotonic: Callable[[], float], out: Callable[[], bool] = lambda: False):
        self._state, self._ledger, self._renewal = state, ledger, renewal
        self._token, self._boot, self._monotonic, self._out = token, boot, monotonic, out
        self._newest: str | None = None
        self._changed: float | None = None
        self._looked = False

    def _state_change_age(self) -> float | None:
        ids = [r.id for r in self._ledger.records(self._ledger.host_id) if r.kind in STATE_KINDS and not r.opaque]
        newest, now = (ids[-1] if ids else None), self._monotonic()
        if newest != self._newest:
            # What was there at the first look has no age that this process knows.
            self._newest, self._changed = newest, (now if self._looked else None)
        self._looked = True
        return None if self._changed is None else now - self._changed

    def facts(self) -> Facts:
        token, now = self._token(), self._monotonic()
        mine = ticks.read(self._state, token) if token else ticks.Ticks("")
        same = mine.boot == self._boot()
        return Facts(
            state_change_age_s=self._state_change_age(),
            declared_left_s=mine.doing.until - now if same and mine.doing is not None else None,
            declared_kind=mine.doing.kind if same and mine.doing is not None else "",
            assignable=mine.assignable, unassigned_at_tick=mine.unassigned,
            tick_age_s=now - mine.mono if same and mine.mono is not None else None,
            out=self._out())

    def holds(self) -> bool:
        """What each chore of the conductor asks."""
        return self._renewal.may_act() and not self._out()

    def step(self) -> str | None:
        got = self._renewal.step(self.facts())
        self._state.write(LEASE, {"schema": 1, "boot": self._boot(), "mono": self._monotonic(),
                                  "holds": self.holds(), "claimable": self._renewal.may_claim()})
        if got.kind == "waiting":
            return SAME
        return f"the lease: {got.kind} {got.why}".strip() if got.kind in ("unreachable", "conflict", "pending") else None


def believed(state: State, boot: str | None, now: float, fresh_s: float = 180) -> tuple[bool, list[int] | None]:
    """Whether this host conducts, and the place of the lease that it may claim: only what
    this boot's supervisor said a moment ago."""
    obj = state.read(LEASE) or {}
    if obj.get("schema") != 1 or obj.get("boot") != boot or type(obj.get("mono")) not in (int, float):
        return False, None
    if not 0 <= now - obj["mono"] <= fresh_s:
        return False, None
    place = obj.get("claimable")
    return obj.get("holds") is True, place if isinstance(place, list) and [type(n) for n in place] == [int, int] else None
