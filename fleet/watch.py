"""What an observer saw of every host, on its own clock and in one boot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from fleet.beats import Beat
from supervisor.state import State

LOG = "observations"


@dataclass(frozen=True)
class Seen:
    stale: bool
    silent_s: float                  # counted, while it owes and moves nothing
    declared_left_s: float | None    # of what it declared; below zero when it ran out
    outside_s: float                 # how long its phase did not count
    phase: str
    reason: str
    ticks: int
    copy: str
    known: bool = True               # this observer has watched it for one stale limit
    outside: bool = False            # its phase does not count now


class Watch:
    def __init__(self, state: State, *, stale_s: float, boot: Callable[[], str | None], monotonic: Callable[[], float]):
        self._state, self.stale_s, self._boot, self._monotonic = state, stale_s, boot, monotonic
        # How the last look began: "new" with no log at all, as a host that takes the role over;
        # "gap" with a log of another boot or older than the stale limit; "" when it went on.
        self.restarted = ""

    def _log(self, now: float) -> tuple[dict, str]:
        """Of this boot, and without a gap of the observer; else nothing was seen, and why."""
        obj = self._state.read(LOG)
        if not obj:
            return {}, "new"
        hosts, looked = obj.get("hosts"), obj.get("looked")
        if obj.get("schema") != 1 or obj.get("boot") != self._boot() or not isinstance(hosts, dict) \
                or type(looked) not in (int, float) or not 0 <= now - looked <= self.stale_s:
            return {}, "gap"
        return {name: row for name, row in hosts.items() if isinstance(row, dict)}, ""

    def look(self, beats: dict[str, Beat], artifacts: dict[str, str], owes: dict[str, bool]) -> dict[str, Seen]:
        now = self._monotonic()
        (was, self.restarted), seen = self._log(now), {}
        rows: dict[str, dict] = {}
        # A host of the map that never beat is watched too, and grows stale.
        for host in {*was, *beats, *owes}:
            rows[host], seen[host] = self._one(was.get(host), beats.get(host), artifacts.get(host, ""), owes.get(host, False), now)
        self._state.write(LOG, {"schema": 1, "boot": self._boot(), "looked": now, "hosts": rows})
        return seen

    def _one(self, was: dict | None, beat: Beat | None, artifact: str, owes: bool, now: float) -> tuple[dict, Seen]:
        row = dict(was) if was is not None else {"oid": None, "changed": now, "at": now, "silent": 0.0, "artifact": artifact, "owes": owes,
                                                 "doing": "", "left": None, "outside": 0.0, "phase": "", "reason": "", "ticks": 0, "copy": "",
                                                 "since": now}
        row.setdefault("since", now)
        passed, gap, declared = now - row["at"], False, False
        if beat is not None and beat.oid != row["oid"]:
            gap = now - row["changed"] > self.stale_s
            row.update(oid=beat.oid, changed=now, phase=beat.phase, reason=beat.reason, ticks=beat.ticks, copy=beat.copy)
            if beat.doing_id != row["doing"]:
                declared = True
                row.update(doing=beat.doing_id, left=beat.left_s)
        stale = now - row["changed"] > self.stale_s
        outside = beat is not None and (beat.outside or beat.phase == "repairing")
        row["outside"] = row["outside"] + passed if outside else 0.0
        if stale or gap or not owes or not row["owes"] or artifact != row["artifact"]:
            row["silent"] = 0.0
        elif not outside:
            row["silent"] += passed
        if not stale and not outside and not declared and row["left"] is not None:
            row["left"] -= passed
        row.update(at=now, artifact=artifact, owes=owes)
        return row, Seen(stale, row["silent"], row["left"], row["outside"], row["phase"], row["reason"], row["ticks"], row["copy"],
                         now - row["since"] > self.stale_s, outside)
