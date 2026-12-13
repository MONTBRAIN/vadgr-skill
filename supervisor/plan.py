"""The minors of an iteration as items, who has each, and the items that the plan no longer names."""

from __future__ import annotations

from dataclasses import dataclass

from ledger.records import Record
from oracle.plans import Iteration
from verify.mode import Facts
from verify.records import current, place

READ = "plan-read"              # when this host last read the plan to its end
VALUES = ("phase", "iteration", "repo", "minor")
_MERGED = ("merged", "released", "closed")


@dataclass(frozen=True)
class Planned:
    item: str
    repo: str                # owner/name
    minor: str
    host: str | None         # None while nobody has it, "?" when its assignment cannot be read


def _name(repo: str) -> str:
    return repo.rpartition("/")[2]


def _assignments(records: list[Record]) -> dict[str, list[dict]]:
    """Those of each item, the newest epoch last."""
    found: dict[str, list[dict]] = {}
    for r in records:
        if r.kind == "assignment" and not r.opaque and isinstance(r.body.get("item"), str) and type(r.body.get("epoch")) is int:
            found.setdefault(r.body["item"], []).append(r.body)
    return {item: sorted(bodies, key=lambda b: b["epoch"]) for item, bodies in found.items()}


def values(records: list[Record], item: str) -> dict | None:
    """Phase, iteration, repository and minor, from the newest assignment of the item that has them."""
    for body in reversed(_assignments(records).get(item, [])):
        if type(body.get("phase")) is int and type(body.get("iteration")) is int \
                and isinstance(body.get("repo"), str) and isinstance(body.get("minor"), str):
            return {name: body[name] for name in VALUES}
    return None


def told(records: list[Record], what: str) -> Record | None:
    """The newest judgement of that name, by the lease."""
    return max((r for r in records if r.kind == "judgement" and not r.opaque and r.body.get("what") == what), key=place, default=None)


def unknown(it: Iteration, products: list[str]) -> list[str]:
    """The repositories of the row that are no product."""
    known = {_name(repo) for repo in products}
    return [name for name in it.versions if name not in known]


def minors(it: Iteration, facts: Facts, products: list[str], records: list[Record]) -> list[Planned]:
    """Each minor of the row that is not released, in the order of the plan."""
    full, given = {_name(repo): repo for repo in products}, _assignments(records)
    unread = {r.body.get("item") for r in records if r.kind == "assignment" and (r.opaque or type(r.body.get("epoch")) is not int)}

    def holder(item: str) -> str | None:
        if item in unread:
            return "?"
        return str(given[item][-1].get("host")) if item in given else None

    return [Planned(item, full[name], minor, holder(item)) for name, versions in it.versions.items() if name in full
            for minor in versions if (name, minor) not in facts.releases for item in [f"{name}-{minor}"]]


def astray(order: list[Iteration], facts: Facts, records: list[Record]) -> list[dict]:
    """Each item that somebody has, with its values, when no row has them any more, or when its minor
    was released and the item has not merged."""
    rows, found = {(it.phase, it.number): it.versions for it in order}, []
    for item, bodies in sorted(_assignments(records).items()):
        has, there = values(records, item), current(records, item)
        state = there.state if there is not None else ""
        if has is None or state == "closed":
            continue
        name, minor = _name(has["repo"]), has["minor"]
        planned = minor in rows.get((has["phase"], has["iteration"]), {}).get(name, ())
        if not planned or ((name, minor) in facts.releases and state not in _MERGED):
            found.append({"item": item, "host": bodies[-1].get("host"), **has})
    return found
