"""The minors of an iteration as items, the patch that a defect asks for, who has each, and the items
whose number is no longer theirs."""

from __future__ import annotations

from dataclasses import dataclass

from gates.findings import closures
from ledger.records import Record
from oracle.plans import Iteration, highest, next_patch, numbers, patch_named, patched
from oracle.signals import number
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


def _unread(records: list[Record]) -> set:
    """The items with an assignment that cannot be read."""
    return {r.body.get("item") for r in records if r.kind == "assignment" and (r.opaque or type(r.body.get("epoch")) is not int)}


def _state(records: list[Record], item: str) -> str:
    """The state of the item, or the one that it was blocked in."""
    there = current(records, item)
    return "" if there is None else there.from_ if there.state == "blocked" else there.state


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
    full, given, unread = {_name(repo): repo for repo in products}, _assignments(records), _unread(records)

    def holder(item: str) -> str | None:
        if item in unread:
            return "?"
        return str(given[item][-1].get("host")) if item in given else None

    return [Planned(item, full[name], minor, holder(item)) for name, versions in it.versions.items() if name in full
            for minor in versions if (name, minor) not in facts.releases for item in [f"{name}-{minor}"]]


def astray(order: list[Iteration], facts: Facts, records: list[Record], tags: dict[str, tuple[str, ...]],
           marked: set[str] = frozenset()) -> list[dict]:
    """Each item that somebody has, with its values, when no row has them any more, or when its minor
    was released and the item has not merged. A patch is in no row: it is one that has not merged when a
    row or a release took its number. `tags` is by the whole name of the repository, and a patch of one that
    is not there keeps the mark that it had in `marked`."""
    rows, found = {(it.phase, it.number): it.versions for it in order}, []
    for item in sorted(_assignments(records)):
        has, state = values(records, item), _state(records, item)
        if has is None or state == "closed":
            continue
        name, minor = _name(has["repo"]), has["minor"]
        if patch_named(item) is not None:
            top = highest(list(tags.get(has["repo"], ())))
            taken = item in marked if has["repo"] not in tags else top is not None and numbers(top) >= numbers(minor)
            if state not in _MERGED and (taken or _planned(order, name, minor)):
                found.append({"item": item, **has})
            continue
        planned = minor in rows.get((has["phase"], has["iteration"]), {}).get(name, ())
        if not planned or ((name, minor) in facts.releases and state not in _MERGED):
            found.append({"item": item, **has})
    return found


# -- what asks for a patch --------------------------------------------------------------

@dataclass(frozen=True)
class Defect:
    key: str
    repo: str                # its name alone
    at: str
    kinds: tuple[str, ...]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Fix:
    """The item that takes a fix, and the values of its assignment when it is a new patch."""
    item: str
    epoch: int
    new: dict | None


def _planned(order: list[Iteration], name: str, version: str) -> bool:
    return any(version in it.versions.get(name, ()) for it in order)


def defects(records: list[Record]) -> tuple[list[Defect], list[str]]:
    """Each defect as its newest record has it, the oldest defect first, and the ids of the records that cannot be read."""
    newest: dict[tuple, Record] = {}
    for r in sorted((r for r in records if r.kind == "defect" and not r.opaque), key=place):
        newest[(str(r.body.get("key")), str(r.body.get("repo")))] = r
    found, bad = [], []
    for r in newest.values():
        texts, lists = [r.body.get(k) for k in ("key", "repo", "at")], [r.body.get(k) for k in ("kinds", "sources")]
        if not all(type(t) is str for t in texts) or not all(isinstance(x, list) and all(type(t) is str for t in x) for x in lists):
            bad.append(r.id)
            continue
        found.append(Defect(*texts, *(tuple(x) for x in lists)))
    return sorted(found, key=lambda d: (d.at, d.repo, d.key)), sorted(bad)


def asks(defect: Defect, tags: tuple[str, ...], after: frozenset[str]) -> bool:
    """Whether what was released still has it: a revert that the highest release does not hold, or a
    regression with no release above the version of its item, since that one passed its own cells."""
    top = highest(list(tags))
    for kind, _, rest in (source.partition(":") for source in defect.sources):
        if kind == "revert" and rest in after:
            return True
        if kind == "regression":
            of = number(rest.partition(":")[0].rpartition("-")[2])
            if of is not None and (top is None or numbers(top) <= of):
                return True
    return False


def given(records: list[Record]) -> set[str]:
    """Each defect and request that a finding ever named."""
    return {str(r.body.get("finding")) for r in records if r.kind in ("finding", "owner-finding") and not r.opaque}


def in_hand(records: list[Record], gone: set[str]) -> dict[str, str]:
    """Each defect and request that a finding names, with its item, but for the items that are `gone`. A
    finding that was still open when its item merged holds nothing: that release does not have its fix."""
    found: dict[str, str] = {}
    for r in records:
        if r.kind in ("finding", "owner-finding") and not r.opaque and r.body.get("item") not in gone:
            name, item = str(r.body.get("finding")), str(r.body.get("item"))
            if _state(records, item) not in _MERGED or name in closures(records, item):
                found.setdefault(name, item)
    return found


def fix(order: list[Iteration], records: list[Record], repo: str, tags: tuple[str, ...], waiting: tuple[dict, ...]) -> Fix | str:
    """Where a fix of that repository goes, or why nowhere yet. The number of a patch is the next one
    after the highest release, and a row that has it keeps it."""
    name, version = _name(repo), next_patch(list(tags))
    if waiting:
        return f"{repo}#{waiting[0]['number']} merged and is not released"
    if version is None:
        return f"nothing of {repo} is released"
    given = _assignments(records)

    def there(item: str, new: dict | None) -> Fix | str:
        if item in _unread(records):
            return f"the assignment of {item} cannot be read"
        state = _state(records, item)
        if state in ("ready", *_MERGED):              # it can merge at any time, and no gate would read the finding
            return f"{item} is {state}, so the one after it takes the fix"
        return Fix(item, given[item][-1]["epoch"], None) if item in given else Fix(item, 1, new)

    if _planned(order, name, version):
        return there(f"{name}-{version}", None)
    of = patched(order, name, version)
    if of is None:
        return f"no row of the plan has a version of {name} below {version} on its line"
    return there(f"patch-{name}-{version}", {"phase": of[0].phase, "iteration": of[0].number, "repo": repo, "minor": version})
