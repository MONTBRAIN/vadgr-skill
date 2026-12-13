"""How a host is, from what was seen and from the ledger."""

from __future__ import annotations

from dataclasses import dataclass

from fleet.watch import Seen
from gates.findings import still_open
from gates.items import current
from ledger.records import Record
from obligations.named import by_item, named
from supervisor.blocked import asked_cells, parts, stopped
from verify import cells

# A record of one of these moved work. A heartbeat, a spend or an escalation did not.
ARTIFACTS = frozenset({"item", "step", "gate", "cell", "obligation", "request", "finding", "closure", "archive", "closing", "completion",
                       "snapshot", "assignment", "judgement", "owner-finding", "owner-request", "owner-answer"})
_WORKING = ("planned", "designed", "implementing", "gated")


@dataclass(frozen=True)
class Verdict:
    name: str
    why: str


def verdict(seen: Seen, owes: bool, stale_for: float | None, dead: bool, constants: dict) -> Verdict:
    """`stale_for` is since the first stale look, by GitHub's date; `dead` is a verdict by
    artifacts that no completed tick has lifted."""
    if seen.stale:
        if stale_for is not None and stale_for >= constants["restart_grace_s"]:
            return Verdict("dead", "its heartbeat is stale past the restart grace")
        return Verdict("away", "its heartbeat is stale")
    if dead:
        return Verdict("dead", "no tick completed since its artifacts were silent too long")
    if not owes:
        return Verdict("idle", "it owes nothing now")
    left = seen.declared_left_s
    if left is None:
        if seen.silent_s > constants["stuck_threshold_s"] + constants["hung_holder_past_stuck_s"]:
            return Verdict("dead", "nothing moved past the hung holder limit")
        if seen.silent_s > constants["stuck_threshold_s"]:
            return Verdict("stuck", "nothing moved and nothing was declared")
        return Verdict("healthy", "its work moves")
    # It declared within this silence: what moved before is no longer counted.
    past = min(-left, seen.silent_s)
    if past > constants["hung_holder_past_declared_s"]:
        return Verdict("dead", "nothing moved since its declared duration ended")
    if past > constants["stuck_grace_s"]:
        return Verdict("stuck", "its declared duration ended")
    return Verdict("healthy", "within what it declared")


def artifact(records: list[Record], host: str) -> str:
    ids = [r.id or "" for r in records if r.host == host and r.kind in ARTIFACTS and not r.opaque]
    return ids[-1] if ids else ""


def _mine(records: list[Record], host: str) -> list[tuple[str, int]]:
    newest: dict[str, dict] = {}
    for r in records:
        b = r.body
        if r.kind == "assignment" and not r.opaque and isinstance(b.get("item"), str) and type(b.get("epoch")) is int \
                and (b["item"] not in newest or b["epoch"] >= newest[b["item"]]["epoch"]):
            newest[b["item"]] = b
    return [(b["item"], b["epoch"]) for b in newest.values() if b.get("host") == host]


def _left(records: list[Record], host: str, blocked: frozenset = frozenset()) -> list[dict]:
    """What that host was asked for and can do now. `blocked` holds the parts that it can not."""
    of, still = by_item(records), stopped(records)
    found = [a.body for a in named(records, host) if a.body["item"] not in still and any((a.body["item"], a.body.get("platform"), left) not in blocked for left in a.left)]
    return [b for b in found if not (b["what"] == "cells" and b["platform"] == "wsl"
                                     and cells.archive(of(b["item"]), b["item"], b["qualified"]) is None)]


def _waits(its: list[Record], item: str, blocked: frozenset) -> bool:
    """Whether the holder has blocked each part of its own platform that did not pass, whoever was
    asked for it: no gate passes without those."""
    mine = {platform for one, platform, _ in blocked if one == item}
    return bool(mine) and all((item, asked.body["platform"], part) in blocked for _, asked in asked_cells(its)
                              if asked.body["platform"] in mine for part in asked.left)


def owes(records: list[Record], host: str) -> bool:
    # A record that nobody can read names no host: making every host owe would end each idle
    # one as dead by its artifacts and give its work away. The judge tells the owner instead.
    records = [r for r in records if not (r.opaque and r.kind in ("obligation", "request"))]
    try:
        blocked = frozenset(part for part, result in parts(records).items() if result.host == host)
        if _left(records, host, blocked):
            return True
        of = by_item(records)
        for item, _ in _mine(records, host):
            its = of(item)
            now = current(its, item)
            if now is not None and now.state == "blocked":
                continue
            if still_open(its, item):
                return True
            if now is not None and now.state in ("gated", "proving") and _waits(its, item, blocked):
                continue
            if now is None or now.state in _WORKING:
                return True
            if now.state == "proving":
                hosts = {r.body["host"] for r in its if r.kind in ("obligation", "request") and not r.opaque
                         and isinstance(r.body.get("host"), str)} - {host}
                if not any(b["item"] == item for other in sorted(hosts) for b in _left(records, other)):
                    return True
        return False
    except (ValueError, KeyError):
        return True                  # what cannot be read is not known to be done
