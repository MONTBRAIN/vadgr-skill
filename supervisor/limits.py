"""What one item may cost before it is blocked: entries in a state, rounds of a fix that only another
platform can prove, and hours of work. Everything is counted from the records of the item, so no
host and no session can begin again at nothing, and no clock of a host counts."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass

from verify import cells
from verify.parts import PLATFORMS
from verify.records import Item, Record

# What is proved is held by no limit: a block there would hold a release.
WORKING = ("planned", "designed", "implementing", "gated", "proving")
# From these a new holder has to go back, because it opens a branch of its own.
_FORCED = ("gated", "proving", "ready")


@dataclass(frozen=True)
class Entry:
    state: str
    epoch: int
    host: str | None
    before: Item | None          # the item as it was, or None for the first one


def _state(item: Item) -> str:
    """A blocked item is in the state that it returns to."""
    return item.from_ if item.state == "blocked" else item.state


def entries(records: list[Record], name: str) -> list[Entry]:
    """Each change of state, by epoch. One host writes in one epoch, so its file has the order."""
    rows = sorted(((Item.of(r.body), r.host) for r in records if r.kind == "item" and not r.opaque and r.body.get("item") == name),
                  key=lambda row: row[0].epoch)
    found, was = [], None
    for item, host in rows:
        if was is None or _state(item) != _state(was):
            found.append(Entry(_state(item), item.epoch, host, was))
        was = item
    return found


def _failed(records: list[Record], name: str, entry: Entry) -> list[tuple[str | None, str, str]]:
    """The host, the platform and the cell of each failure on the head that a return left."""
    asks = [r.body for r in records if r.kind == "obligation" and not r.opaque and r.host == entry.host
            and (r.body.get("item"), r.body.get("head")) == (name, entry.before.head if entry.before else None)]
    if not asks:
        return []
    of = {id(r.body): r.host for r in records if r.kind == "cell"}
    return [(of[id(body)], platform, cell) for platform in PLATFORMS
            for body in cells.newest_results(records, name, platform, str(asks[-1].get("qualified"))).values()
            for cell, row in body["cells"].items() if isinstance(row, dict) and row.get("result") == "fail"]


def _laps(records: list[Record], name: str) -> tuple[int, Counter]:
    """The laps that count for the item, and the rounds of each cell of another host. Every lap
    begins at `implementing`, so no state is entered more often than that one."""
    laps, rounds, epoch = 0, Counter(), None
    for entry in entries(records, name):
        was = _state(entry.before) if entry.before else None
        if entry.state == "implementing":
            failed = []
            try:
                failed = _failed(records, name, entry)
            except (ValueError, KeyError, TypeError, AttributeError):
                pass                     # a result that cannot be read excuses nothing
            blind = bool(failed) and all(host != entry.host for host, _, _ in failed)
            forced = epoch is not None and entry.epoch != epoch and was in _FORCED
            if blind and not forced:
                rounds.update({(platform, cell) for _, platform, cell in failed})
            laps += not blind and not forced
        epoch = entry.epoch
    return laps, rounds


def _worked(records: list[Record], name: str) -> int:
    held = {(r.body.get("epoch"), r.body.get("host")) for r in records
            if r.kind == "assignment" and not r.opaque and r.body.get("item") == name
            and type(r.body.get("epoch")) is int and isinstance(r.body.get("host"), str)}
    return sum(r.body["seconds"] for r in records if r.kind == "worked" and not r.opaque and r.body.get("item") == name
               and type(r.body.get("seconds")) is int and r.body["seconds"] > 0 and type(r.body.get("epoch")) is int
               and (r.body["epoch"], r.host) in held)


def over(records: list[Record], name: str, constants: dict) -> str:
    """Why that item is over a limit, or an empty text. One that cannot be read is refused by its gates."""
    try:
        now = entries(records, name)
        if not now or now[-1].state not in WORKING:
            return ""
        laps, rounds = _laps(records, name)
    except (ValueError, KeyError, TypeError):
        return ""
    most = constants["item_attempts_per_state"]
    if laps > most:
        return f"it entered implementing {laps} times, over item_attempts_per_state = {most}"
    most = constants["cross_platform_fix_rounds"]
    for (platform, cell), n in sorted(rounds.items()):
        if n > most:
            return f"{cell} on {platform} took {n} rounds, over cross_platform_fix_rounds = {most}"
    spent, most = _worked(records, name), constants["item_working_clock_s"]
    return f"it took {spent} s of work, over item_working_clock_s = {most}" if spent > most else ""


_DONE = {"cell": ("item", "platform", "part", "qualified", "result"), "gate": ("item", "gate", "head", "result"), "closure": ("item", "finding")}


def changed(own: list[Record]) -> str:
    """A hash of what a host brought about, from its own records: the entries of its items, its results
    and the findings that it closed. These only grow, so the same failure again is no change."""
    rows = {json.dumps([r.kind, *(r.body.get(k) for k in _DONE[r.kind])]) for r in own if r.kind in _DONE and not r.opaque}
    for name in {r.body["item"] for r in own if r.kind == "item" and isinstance(r.body.get("item"), str)}:
        try:
            rows |= {json.dumps(["entry", name, n]) for n, _ in enumerate(entries(own, name))}
        except (ValueError, KeyError, TypeError):
            continue
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()
