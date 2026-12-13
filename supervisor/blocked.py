"""What waits for something, what the last look at its cause found, and when the next look is due.
Each thing is of the host that recorded the block, since what is missing on one machine can be there
on the next."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from obligations.named import Asked, by_item, named, whole
from verify import cells
from verify.records import Record, current, in_order

# The hands that only the owner has: a phone or a device to connect, a protected prompt, an account
# of the owner's, and a change that only the owner may make.
OWNER = ("phone", "prompt", "account", "change")
_ASKS = ("obligation", "request")


@dataclass(frozen=True)
class Blocked:
    item: str
    cell: str                    # or "" for the item itself
    host: str
    why: str
    owner: str                   # one of OWNER, or ""
    at: str | None               # of the newest look, or of the block


def _readable(record: Record) -> bool:
    if record.kind in _ASKS:
        try:
            whole(record)
        except ValueError:
            return False
    # A result of no item would stand in the way of every one.
    return not record.opaque and (record.kind != "cell" or isinstance(record.body.get("item"), str))


def asked_cells(its: list[Record]) -> Iterator[tuple[str, Asked]]:
    """Every host that is asked for parts of an item, and what it was asked."""
    for host in sorted({r.body["host"] for r in its if r.kind in (*_ASKS, "judgement") and isinstance(r.body.get("host"), str)}):
        yield from ((host, asked) for asked in named(its, host) if asked.body["what"] == "cells")


def _cells(result: dict) -> Iterator[tuple[str, dict]]:
    return ((cell, row) for cell, row in result["cells"].items() if isinstance(row, dict) and row.get("result") == "blocked")


def _of_item(its: list[Record], name: str) -> Iterator[tuple[tuple[str, str, str], Record]]:
    item = current(its, name)
    if item is not None and item.state == "closed":
        return
    for host, asked in asked_cells(its):
        b = asked.body
        now, want = cells.newest_results(its, name, b["platform"], b["qualified"]), b.get("definitions") or {}
        for part in asked.left:
            one = now.get(part)
            if one is not None and one["result"] == "blocked" and any(_cells(one)) and one["definitions"] == want.get(part, one["definitions"]):
                result = next(r for r in its if r.body is one)
                if result.host in (host, cells.holder(its, name)):
                    yield (name, b["platform"], part), result


def parts(records: list[Record]) -> dict[tuple[str, str, str], Record]:
    """Each part that is still owed and whose newest result is blocked: the item, the platform and
    the part, and that result. It is of the host that is asked for the part or holds the item."""
    records = [r for r in records if _readable(r)]
    of, found = by_item(records), {}
    for name in dict.fromkeys(r.body["item"] for r in records if r.kind in _ASKS):
        try:
            found.update(_of_item(of(name), name))
        except (ValueError, KeyError, TypeError):
            continue                             # one item that cannot be read hides no other
    return found


def _items(records: list[Record]) -> Iterator[tuple[str, str, Record, str]]:
    """Each blocked item, its holder, the record of the block and its reason."""
    of = by_item(records)
    for name in dict.fromkeys(r.body["item"] for r in records if r.kind == "item" and isinstance(r.body.get("item"), str)):
        its = of(name)
        try:
            now, holder = current(its, name), cells.holder(its, name)
        except (ValueError, KeyError, TypeError):
            continue
        if now is not None and now.state == "blocked" and holder is not None:
            block = [r for r in its if r.kind == "item" and r.body.get("item") == name and r.body["epoch"] == now.epoch][-1]
            yield name, holder, block, now.why


def stopped(records: list[Record]) -> set[str]:
    """The items that are blocked. What was asked for one is no work now: no new head of it comes."""
    return {name for name, *_ in _items([r for r in records if _readable(r)])}


def _look(its: list[Record], item: str, cell: str, host: str, block: Record) -> Record | None:
    """The newest one of that host since the block."""
    rows = in_order([r for r in its if r is block or r.kind == "look" and r.host == host
                     and (r.body.get("item"), r.body.get("cell")) == (item, cell)])
    return rows[-1] if rows[-1] is not block else None


def blocked(records: list[Record], host_id: str | None = None) -> list[Blocked]:
    """What that host has blocked, or every host, the oldest look first."""
    readable = [r for r in records if _readable(r)]
    of, rows = by_item(readable), [(item, "", host, why, block) for item, host, block, why in _items(readable)]
    for (item, _, _), result in parts(readable).items():
        rows += [(item, cell, str(result.host), str(row.get("observed", "")), result) for cell, row in _cells(result.body)]
    found = []
    for item, cell, host, why, block in rows:
        if host_id in (None, host):
            look = _look(of(item), item, cell, host, block)
            said = look.body if look is not None else {}
            found.append(Blocked(item, cell, host, said["found"] if isinstance(said.get("found"), str) else why,
                                 said["owner"] if said.get("owner") in OWNER else "", (look or block).at))
    return sorted(found, key=lambda b: (b.at or "", b.item, b.cell))


def next_look(row: Blocked, interval_s: int) -> datetime | None:
    """None when its time cannot be read."""
    try:
        return datetime.strptime(row.at or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) + timedelta(seconds=interval_s)
    except (ValueError, OverflowError):
        return None


def due(rows: list[Blocked], now: datetime, interval_s: int) -> list[Blocked]:
    """Those to look at now. One of a time that is still to come is of a clock that went back."""
    left = [(row, next_look(row, interval_s)) for row in rows]
    return [row for row, then in left if then is None or not now < then <= now + timedelta(seconds=interval_s)]
