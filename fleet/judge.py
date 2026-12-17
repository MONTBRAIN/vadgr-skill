"""The conductor's supervisor judges every other host and records the dates that outlive it."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable

from commands.gone import retired, set_up
from commands.view import LedgerView
from fleet import verdicts as V
from fleet.beats import Unread
from ledger import lease as L
from ledger.records import Record
from ledger.store import Ledger, LedgerUnreachable, PushOutcome

_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_DATED = ("first-outside", "first-stale", "first-silent", "first-dead")
_DATE = re.compile(r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")


def newest(records: list[Record], kind: str, host: str) -> dict | None:
    """The body of the newest one of that host, by GitHub's date, when it is open."""
    found = [r.body for r in records if r.kind == kind and not r.opaque and r.body.get("host") == host]
    found.sort(key=lambda body: body["date"] if isinstance(body.get("date"), str) and _DATE.match(body["date"]) else "")
    return found[-1] if found and found[-1].get("state") == "open" else None


def since(body: dict | None, now: datetime | None) -> float | None:
    if body is None or now is None:
        return None
    try:
        return (now - datetime.strptime(body["date"], _FORMAT).replace(tzinfo=timezone.utc)).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None


class Judge:
    def __init__(self, ledger: Ledger, view: LedgerView, *, beats, watch, constants: Callable[[], dict], holds: Callable[[], bool],
                 date: Callable[[], datetime | None]):
        self._ledger, self._view, self._beats, self._watch = ledger, view, beats, watch
        self._constants, self._holds, self._date = constants, holds, date
        self.verdicts: dict[str, V.Verdict] = {}
        self.hiding: list[str] = []
        self.lost_machines: list[str] = []
        self.unreadable: list[str] = []
        self._stalled: str | None = None    # set: no more records in this pass
        self._closing = ""           # what a restart of the watch closes, until a pass has a date

    def step(self) -> str | None:
        if not self._holds():
            self.verdicts, self.hiding, self.lost_machines, self.unreadable = {}, [], [], []
            return None
        self._stalled = None
        try:
            self._view.refresh()
            beats = self._beats()
        except (Unread, LedgerUnreachable) as exc:
            return f"the fleet cannot be read: {exc}"
        # This host's own from its clone, where a record holds before any push.
        me = self._ledger.host_id
        records = [r for r in self._view.all_records() if r.host != me] + self._ledger.records(me)
        host_map = self._view.host_map()
        rows = set_up(host_map, records)
        gone = retired(records)
        hosts = [h["host_id"] for h in rows if h["host_id"] != me and h["host_id"] not in gone]
        owes = {host: V.owes(records, host) for host in hosts}
        seen = self._watch.look(beats, {host: V.artifact(records, host) for host in hosts}, owes)
        now, constants = self._date(), self._constants()
        began = getattr(self._watch, "restarted", "")
        if began:
            self._closing = "gap" if "gap" in (began, self._closing) else began
        began = self._closing
        if began and now is not None:
            # A silence is never inherited, and a gap of the observer closes a stale look too, so
            # an outage of the observer kills nobody. A host that takes the role over inherits the
            # stale looks, and every observer inherits the deaths.
            for host in hosts:
                for kind in ("first-silent", "first-stale") if began == "gap" else ("first-silent",):
                    self._say(kind, host, newest(records, kind, host), False, now)
            if self._stalled is None:
                self._closing = ""       # only when all of it is closed: a close in the clone is not written twice
            # What was just closed is read before anybody is judged.
            records = [r for r in self._view.all_records() if r.host != me] + self._ledger.records(me)
        if now is not None and host_map is not None:
            # A host that is not judged has no death to come back to, and the conductor is alive while it judges.
            for kind in _DATED:
                for host in sorted({str(r.body.get("host")) for r in records if r.kind == kind and not r.opaque} - set(hosts)):
                    self._say(kind, host, newest(records, kind, host), False, now)
        self.hiding, self.verdicts = [], {}
        self.unreadable = sorted({r.host for r in records if r.opaque and r.kind in ("obligation", "request")} - {None})
        for host in hosts:
            if host in seen:
                self._one(host, seen[host], owes[host], records, now, constants)
        machines: dict[str, list[str]] = {}
        for h in rows:
            machines.setdefault(h["machine_id"], []).append(h["host_id"])
        self.lost_machines = sorted(m for m, on in machines.items() if all(h in self.verdicts and self.verdicts[h].name == "dead" for h in on))
        # The hand does not act on a pass whose records wait: each one would cost a retry window.
        return self._stalled or None

    def _one(self, host: str, seen, owes: bool, records: list[Record], now: datetime | None, constants: dict) -> None:
        stale, dead = newest(records, "first-stale", host), newest(records, "first-dead", host)
        silent = newest(records, "first-silent", host)
        if not seen.known:
            # An observer that has not watched one stale limit cannot tell a dead host from one
            # that came back while nobody watched: the dates stand, and nothing is done on them.
            self.verdicts[host] = V.Verdict("unknown", "not watched for long enough")
            return
        outside = newest(records, "first-outside", host)
        # A tick completed since lifts it: the count moved on, or a new session counted from zero.
        stays = dead is not None and dead.get("by") == "artifacts" and seen.ticks in (dead.get("ticks", 0), 0)
        found = V.verdict(seen, owes, since(stale, now), stays, constants)
        if dead is not None and seen.stale and found.name != "dead":
            # A death is inherited: a gap that closed the stale look gives the grace back to
            # nobody whose heartbeat is still stale, and the death keeps its date.
            found = V.Verdict("dead", "its death is recorded and its heartbeat is still stale")
        # Outside past the retirement window, by GitHub's dates, its work goes as a dead host's,
        # except under HALT and while it waits for its admission.
        hidden_for = since(outside, now)
        if seen.outside and found.name != "dead" and hidden_for is not None and hidden_for > constants["retirement_window_s"] \
                and not seen.reason.startswith("HALT") and seen.reason != "this host is not enabled":
            found = V.Verdict("hiding", "it does not count its time past the retirement window")
            self.hiding.append(host)
        self.verdicts[host] = found
        if now is None:
            return
        self._say("first-outside", host, outside, seen.outside, now)
        self._say("first-stale", host, stale, seen.stale, now)
        self._say("first-silent", host, silent, seen.silent_s > constants["stale_limit_s"], now)
        self._say("first-dead", host, dead, found.name == "dead", now, found.why, ticks=seen.ticks,
                  by="heartbeat" if seen.stale else "artifacts")

    def _say(self, kind: str, host: str, there: dict | None, is_so: bool, now: datetime, why: str = "", **more) -> None:
        if (there is not None) is is_so or self._stalled is not None:
            return
        body = {"host": host, "state": "open" if is_so else "closed", "date": now.strftime(_FORMAT), "why": why if is_so else "", **more}
        try:
            outcome = L.conductor_record(self._ledger, kind, body)
        except L.NotHolder:
            self._stalled = ""       # the role is gone, and so is the right to say anything
            return
        if outcome is not PushOutcome.PUSHED:
            # It stays in the clone, where the ledger chore pushes it and the next pass reads it.
            self._stalled = f"the fleet writes no more records in this pass: the ledger push is {outcome.value}"
