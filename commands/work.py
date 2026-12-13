"""The work as the records say it: the items, what the hosts owe of them, and how a host is. Records
in, rows out. What cannot be read is named beside the rows and hides none of them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from commands.screen import age_of, short
from fleet.judge import newest, since
from fleet.verdicts import owes
from gates.findings import findings
from ledger.records import Record
from obligations.named import by_item, named, whole
from supervisor.blocked import stopped
from verify import cells
from verify.records import Item, current, in_order

_ASKS = ("obligation", "request")
_FINDINGS = ("finding", "owner-finding")
_SAID = {"cell": "cells", **dict.fromkeys(_FINDINGS, "findings")}
# The order of the judge: a machine that is off shows its last tick outside too.
_DATES = (("first-dead", "dead"), ("first-stale", "away"), ("first-outside", "outside"))
DOWN = ("dead", "away", "outside", "silent")


@dataclass(frozen=True)
class Work:
    item: str
    repo: str
    minor: str
    iteration: int
    state: str
    head: str
    why: str
    epoch: int
    host: str | None
    age_s: int | None            # since it came to its state


@dataclass(frozen=True)
class Owed:
    host: str
    platform: str | None         # a request is of no platform
    item: str
    repo: str
    what: str
    left: int
    of: int


@dataclass(frozen=True)
class BlockedCell:
    item: str
    platform: str
    cell: str
    why: str


def _item_of(record: Record) -> str | None:
    name = record.body.get("item")
    return name if isinstance(name, str) else None


def _once(lines: list[str]) -> list[str]:
    return list(dict.fromkeys(lines))


def _raises(read: Callable[[], object]) -> bool:
    try:
        read()
    except ValueError:
        return True
    return False


def items(records: list[Record]) -> list[str]:
    """Every item that the records name, closed ones too."""
    return _once([name for r in records if r.kind in ("item", "assignment") for name in [_item_of(r)] if name is not None])


def work_of(records: list[Record], item: str, now: datetime) -> Work | None:
    """None with no record of it. One that cannot be read is an error, and never its older state."""
    rows = in_order([r for r in records if r.kind == "item" and _item_of(r) == item])
    if not rows:
        return None
    if rows[-1].opaque:
        raise ValueError(f"the newest record of {item} cannot be read")
    at: Item = current(records, item)
    began = rows[-1]
    for r in reversed(rows):
        if r.body.get("state") != at.state:
            break
        began = r
    epochs = [r.body["epoch"] for r in records if r.kind == "assignment" and not r.opaque and _item_of(r) == item
              and type(r.body.get("epoch")) is int]
    return Work(item, at.repo, at.minor, at.iteration, at.state, at.head, at.why, max(epochs, default=at.epoch),
                cells.holder(records, item), age_of([began], now)[0])


def works(records: list[Record], now: datetime) -> tuple[list[Work], list[str]]:
    """The items that are not closed, as the screen orders them."""
    found, bad = [], []
    for r in records:
        if r.kind == "item" and _item_of(r) is None:
            bad.append(f"{short(str(r.host))} items unreadable")
    of = by_item(records)
    for name in _once([_item_of(r) for r in records if r.kind == "item" and _item_of(r) is not None]):
        try:
            one = work_of(of(name), name, now)
        except ValueError:
            bad.append(f"{name} unreadable")
            continue
        if one.state != "closed":
            found.append(one)
    return sorted(found, key=lambda w: (-w.iteration, w.state != "blocked", w.item)), _once(bad)


def _closed(records: list[Record]) -> set[str | None]:
    return {_item_of(r) for r in records if r.kind == "item" and not r.opaque and r.body.get("state") == "closed"}


def _assignments(records: list[Record]) -> list[str]:
    """Those that cannot be read and may be the newest of an open item: its holder is then not sure."""
    newest_of: dict[str | None, int] = {}
    odd, bad, closed = [], [], _closed(records)
    for r in records:
        name, epoch = _item_of(r), r.body.get("epoch")
        if r.kind != "assignment":
            continue
        if name is None:
            bad.append(f"{short(str(r.host))} assignment unreadable")
        elif r.opaque or type(epoch) is not int or not isinstance(r.body.get("host"), str):
            odd.append((name, epoch))
        else:
            newest_of[name] = max(epoch, newest_of.get(name, epoch))
    return bad + [f"{name} assignment unreadable" for name, epoch in odd
                  if name not in closed and (type(epoch) is not int or epoch >= newest_of.get(name, epoch))]


def _readable(records: list[Record]) -> tuple[list[Record], list[str], set[str]]:
    """The records that the readers of the asks can take, what is not among them, and the items
    whose results cannot be counted."""
    bad, uncounted, kept = [], set(), []
    for r in records:
        name, said = _item_of(r), _SAID.get(r.kind)
        if r.kind in _ASKS and _raises(lambda: whole(r)):
            bad.append(f"owes: {short(str(r.host))} unreadable")
        elif said is not None and name is None:
            bad.append(f"{short(str(r.host))} {said} unreadable")
        else:
            kept.append(r)
    bad += _assignments(records)
    results: dict[str, list[Record]] = {}
    for r in kept:
        if r.kind == "cell":
            results.setdefault(_item_of(r), []).append(r)
    for item, rows in results.items():
        # Any platform asks the reader to read every result of that item.
        if _raises(lambda: cells.last_proved(rows, item, "")):
            uncounted.add(item)
            bad.append(f"{item} cells unreadable")
    of = by_item([r for r in kept if r.kind in _FINDINGS])
    for item in _once([_item_of(r) for r in kept if r.kind in _FINDINGS]):
        if _raises(lambda: findings(of(item), item)):
            bad.append(f"{item} findings unreadable")
    return [r for r in kept if r.kind != "cell" or _item_of(r) not in uncounted], _once(bad), uncounted


def _cells(body: dict, parts: list[str]) -> int:
    """A part counts whole while it is left, as the gate counts it."""
    given = body.get("definitions") or {}
    return sum(len(given[p]) if isinstance(given.get(p), dict) and given[p] else 1 for p in parts)


def owed(records: list[Record], hosts: list[str]) -> tuple[list[Owed], list[str]]:
    """What each host was asked for, also when nothing of it is left. What was asked for a blocked
    item waits with it."""
    records, bad, uncounted = _readable(records)
    found, still = [], stopped(records)
    for host in hosts:
        for a in named(records, host):
            b, counts = a.body, a.body["what"] == "cells"
            if b["item"] in still or counts and b["item"] in uncounted:
                continue
            left, of = (_cells(b, a.left), _cells(b, b["parts"])) if counts else (len(a.left), 1)
            found.append(Owed(host, b.get("platform"), b["item"], b["repo"], b["what"], left, of))
    return found, bad


def word(records: list[Record], host: str, holder: str | None, now: datetime, constants: dict) -> str:
    """How that host is, as far as the ledger proves it."""
    if host != holder:                   # nobody judges the conductor, so its own dates are old
        for kind, name in _DATES:
            if newest(records, kind, host) is not None:
                return name
        silent = since(newest(records, "first-silent", host), now)
        # The date opens after the stale limit of silence.
        if silent is not None and silent > constants["stuck_threshold_s"] - constants["stale_limit_s"]:
            return "silent"
    return "healthy" if owes(records, host) else "idle"


def blocked_cells(records: list[Record]) -> list[BlockedCell]:
    """Each cell that the newest result of its part says is blocked, of the items still open."""
    closed = _closed(records)
    newest_of: dict[tuple, dict] = {}
    for r in in_order([r for r in records if r.kind == "cell" and not r.opaque]):
        key = tuple(r.body.get(k) for k in ("item", "platform", "part"))
        if all(isinstance(k, str) for k in key) and isinstance(r.body.get("cells"), dict) and key[0] not in closed:
            newest_of[key] = r.body["cells"]
    return [BlockedCell(item, platform, name, str(row.get("observed", ""))) for (item, platform, _), rows in newest_of.items()
            for name, row in rows.items() if isinstance(row, dict) and row.get("result") == "blocked"]
