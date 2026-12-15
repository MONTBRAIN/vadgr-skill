"""What a host that is gone held goes to a live one, once."""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from commands.gone import answered, retired, set_up
from commands.told import no_host
from commands.view import LedgerView
from fleet.judge import newest, since
from fleet.verdicts import Verdict
from gates.items import current
from ledger import gitcmd
from ledger import lease as L
from ledger.records import Record
from ledger.store import Ledger, LedgerUnreachable, PushOutcome
from obligations.named import Asked, named
from supervisor.cycle import SAME
from supervisor.plan import values
from supervisor.preflight import held_stop

STOPS = ("owner", "budget", "not-enabled", "usage-limit", "cannot-start")


def unfit(records: list[Record], host: str, now: datetime) -> str | None:
    """Why that host can take no more work now."""
    mine = [r for r in records if r.host == host]
    state = [r.body.get("state") for r in mine if r.kind == "setup" and not r.opaque]
    if state[-1:] != ["admitted"]:
        return "it is not admitted"
    if host in retired(records):
        return "it is retired"
    return next((f"it holds a {kind} stop" for kind in STOPS if held_stop(mine, kind, now) is not None), None)



class _Waits(Exception):
    """A conductor record that the ledger did not take."""

class Hand:
    def __init__(self, ledger: Ledger, view: LedgerView, *, constants: Callable[[], dict], holds: Callable[[], bool],
                 date: Callable[[], datetime | None], keep: Callable[[list[Record], set[str]], list[dict]] = lambda records, retired: [],
                 raise_it: Callable[[str, str], None] = lambda condition, why: None):
        self._ledger, self._view, self._keep = ledger, view, keep
        self._constants, self._holds, self._date, self.raise_it = constants, holds, date, raise_it
        self._untold: list[str] = []        # the lines that are new, and that nobody was told of yet
        self.without: list[str] = []         # what waits for a platform that no host has, as of the last step

    def step(self, verdicts: dict[str, Verdict]) -> str | None:
        if not self._holds():
            return None
        try:
            self._view.refresh()
            if self._view.halted() is not None:
                return SAME
            self._retire(verdicts)
            self._items(verdicts)
            self._asked(verdicts)
            records = self._records()
            for body in self._keep(records, retired(records)):
                self._record("judgement", body)
            return None
        except _Waits as exc:
            return str(exc)
        except (LedgerUnreachable, ValueError, gitcmd.GitError, OSError) as exc:
            return f"nothing is reassigned: {exc}"
        except L.NotHolder:
            return None                  # the role is gone, and so is the right to say it

    def _record(self, kind: str, body: dict) -> None:
        """One conductor record. The pass ends at the first one that the ledger did not take: each
        would cost a retry window, and the ledger chore pushes what stays in the clone."""
        outcome = L.conductor_record(self._ledger, kind, body)
        if outcome is not PushOutcome.PUSHED:
            raise _Waits(f"the fleet writes no more records in this pass: the ledger push is {outcome.value}")

    def tell(self, lines: list[str]) -> None:
        """What the owner needs from the fleet, as one record while it does not change. Each new line is raised once,
        by the conductor that wrote it."""
        if not self._holds():
            return
        try:
            self._view.refresh()
        except LedgerUnreachable:
            return
        rows = self._rows()          # the hosts that status reads, and no other
        told = [r for r in self._records() if r.host in rows and r.kind == "judgement" and not r.opaque
                and r.body.get("what") == "needs-you"]
        newest = max(told, key=L.place, default=None)
        before = newest.body.get("lines") if newest is not None else []
        if before != lines:
            try:
                L.conductor_record(self._ledger, "judgement", {"what": "needs-you", "lines": list(lines)})
            except (L.NotHolder, LedgerUnreachable, gitcmd.GitError, OSError):
                return               # the next pass says it again
            self._untold += [line for line in lines if not isinstance(before, list) or line not in before]
        self._untold = [line for line in dict.fromkeys(self._untold) if line in lines and not self._raised(line)]

    def _raised(self, line: str) -> bool:
        try:
            self.raise_it(line, line)
            return True
        except Exception:
            return False             # the next pass tries again

    # -- reading -----------------------------------------------------------------------

    def _records(self) -> list[Record]:
        return self._view.with_own(self._ledger)

    def _rows(self) -> dict[str, dict]:
        return {h["host_id"]: h for h in (self._view.host_map() or {"hosts": []})["hosts"]}

    def _gone(self, host: str, verdicts: dict[str, Verdict], records: list[Record]) -> bool:
        dead = host in verdicts and verdicts[host].name in ("dead", "hiding")
        return dead or self._never(host, records)

    def _never(self, host: str, records: list[Record]) -> bool:
        """Whether it does no more work, or has not done any yet, until somebody sets it up."""
        return host in retired(records) or host not in {h["host_id"] for h in set_up(self._view.host_map(), records)}

    def _able(self, verdicts: dict[str, Verdict], records: list[Record]) -> list[str]:
        """Who can take more work now."""
        now, me, found = self._date(), self._ledger.host_id, []
        for host in self._rows():
            well = host == me or (host in verdicts and verdicts[host].name in ("idle", "healthy"))
            if now is not None and well and unfit(records, host, now) is None:
                found.append(host)
        return found

    def _held(self, records: list[Record]) -> dict[str, dict]:
        """The newest assignment of each item that is not closed."""
        found: dict[str, dict] = {}
        for r in records:
            b = r.body
            if r.kind == "assignment" and not r.opaque and isinstance(b.get("item"), str) and type(b.get("epoch")) is int \
                    and (b["item"] not in found or b["epoch"] >= found[b["item"]]["epoch"]):
                found[b["item"]] = b
        states = {item: current(records, item) for item in found}
        return {item: b for item, b in found.items() if states[item] is None or states[item].state != "closed"}

    # -- acting ------------------------------------------------------------------------

    def _retire(self, verdicts: dict[str, Verdict]) -> None:
        records, now, rows = self._records(), self._date(), self._rows()
        gone = retired(records)
        for r in records:
            host = r.body.get("host") if r.kind == "retire-request" and not r.opaque else None
            # The conductor retires itself too: then it lets the role go, and the next one hands on what it owed.
            if isinstance(host, str) and host in rows and host not in gone \
                    and r.id not in answered(records, host):
                self._record("retirement", {"host": host, "reason": str(r.body.get("reason")), "by": "owner", "request": r.id})
                gone.add(host)
        for host, verdict in verdicts.items():
            age = since(newest(records, "first-dead", host), now)
            if verdict.name == "dead" and host not in gone and age is not None and age >= self._constants()["retirement_window_s"]:
                self._record("retirement", {"host": host, "reason": verdict.why, "by": "conductor"})

    def _items(self, verdicts: dict[str, Verdict]) -> None:
        records, rows = self._records(), self._rows()
        held = self._held(records)
        # A command line host compiles nothing, so it implements nothing.
        able = [h for h in self._able(verdicts, records) if rows[h]["profile"] != "cli"]
        load = {h: sum(b.get("host") == h for b in held.values()) for h in able}
        for item, b in sorted(held.items()):
            if able and isinstance(b.get("host"), str) and self._gone(b["host"], verdicts, records):
                new = min(able, key=lambda h: (load[h], h))
                load[new] += 1
                self._record("assignment", {"item": item, "host": new, "epoch": b["epoch"] + 1, "repos": b.get("repos", []),
                                                                **(values(records, item) or {})})

    def _asked(self, verdicts: dict[str, Verdict]) -> None:
        # A record that nobody can read names no host, so it is in no host's way.
        records = [r for r in self._records() if not (r.opaque and r.kind in ("obligation", "request"))]
        rows = self._rows()
        able, held, without = self._able(verdicts, records), self._held(records), set()
        approvals = any(r.kind == "request" and not r.opaque and r.body.get("what") == "approval" for r in records)
        for host in sorted({r.body.get("host") for r in records if r.kind in ("obligation", "request", "judgement") and not r.opaque} - {None}):
            gone = self._gone(host, verdicts, records)
            if not gone and (host == self._ledger.host_id or not approvals):
                continue
            try:
                # What the conductor must approve goes with the role, also from a host that is alive.
                asked = [a for a in named(records, host) if a.left and (gone or a.body["what"] == "approval")]
            except ValueError:
                continue             # one host's record that cannot be read stops no other
            for one in asked:
                new = self._other(one, host, able, held, rows)
                if new is not None:
                    self._record("judgement", {"what": "reassign", "id": one.id, "host": new, "item": one.body["item"]})
                elif one.body.get("platform") and self._never(host, records):
                    without.add(no_host(one.body["platform"], one.body["item"]))
        self.without = sorted(without)

    def _other(self, one: Asked, host: str, able: list[str], held: dict[str, dict], rows: dict[str, dict]) -> str | None:
        if one.body["what"] == "approval":
            return self._ledger.host_id                  # only the conductor may, and it is this host
        assignee = held.get(one.body["item"], {}).get("host")
        if one.body.get("platform"):
            fit = [h for h in able if h != host and rows[h]["platform"] == one.body["platform"]]
        else:
            machine = rows.get(assignee, {}).get("machine_id")
            fit = [h for h in able if h not in (host, assignee) and (one.body["what"] != "code-review" or rows[h]["machine_id"] != machine)]
        return min(fit) if fit else None
