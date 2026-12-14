"""What reviews found of an item, and what is still open."""

from __future__ import annotations

from ledger.records import Record


def findings(records: list[Record], item: str) -> list[Record]:
    """Each once. A record that cannot be read is an error, and never no finding."""
    found: dict[str, Record] = {}
    for r in records:
        if r.kind not in ("finding", "owner-finding"):     # a review's, or the owner's that the conductor relayed
            continue
        named = r.body.get("item")
        if isinstance(named, str) and named != item:
            continue                # another item's, broken or not: that item reads it
        if r.opaque or not all(isinstance(r.body.get(k), str) for k in ("item", "finding", "title", "where", "detail")):
            raise ValueError("a finding cannot be read")
        if r.body["item"] == item:
            found.setdefault(r.body["finding"], r)
    return list(found.values())


def closures(records: list[Record], item: str) -> dict[str, dict]:
    hosts = [r.body.get("host") for r in records if r.kind == "assignment" and not r.opaque and r.body.get("item") == item]
    return {r.body["finding"]: r.body for r in records if r.kind == "closure" and not r.opaque and r.body.get("item") == item
            and r.host in hosts and isinstance(r.body.get("finding"), str)}


def open_ones(records: list[Record], item: str) -> list[dict]:
    closed = closures(records, item)
    return [r.body for r in findings(records, item) if r.body["finding"] not in closed]


def still_open(records: list[Record], item: str) -> list[str]:
    return [b["finding"] for b in open_ones(records, item)]


def shown(body: dict, *names: str) -> dict:
    """What a session reads of one."""
    return {name: body.get(name, "") for name in ("finding", "gate", "title", "where", *names)}
