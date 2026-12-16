"""What a host was asked for, from the records alone."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from ledger.lease import place as lease_place
from ledger.records import Record
from verify import cells
from verify.parts import PLATFORMS
from verify.records import name_of
from verify.verdict import MODEL

_HEAD = re.compile(r"\A[0-9a-f]{40}\Z")
_PLACE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
_TEXTS = ("item", "head", "qualified", "what", "host", "repo", "branch")


@dataclass(frozen=True)
class Asked:
    id: str
    body: dict
    left: list[str]                 # the parts, or what was asked

    def shown(self) -> dict:
        return {"id": self.id, **{k: self.body[k] for k in ("what", "item", "head", "repo", "exclusions") if k in self.body}}


def by_item(records: list[Record]) -> Callable[[str], list[Record]]:
    """The records of one item, read once for all of them. A result or a finding that may be of any
    item is with each, so that its reader still refuses it."""
    of: dict[str, list[Record]] = {}
    loose = []
    for r in records:
        name = r.body.get("item")
        if r.kind == "cell" and r.opaque or r.kind in ("cell", "finding", "owner-finding") and not isinstance(name, str):
            loose.append(r)
        elif isinstance(name, str):
            of.setdefault(name, []).append(r)
    return lambda item: of.get(item, []) + loose


def answered(records: list[Record], item: str) -> set[tuple]:
    """The exclusions that the conductor approved, or refused with a finding."""
    return cells.approved(records, item) | {tuple(map(str, r.body["exclusion"])) for r in records if r.kind == "finding" and not r.opaque
                                            and r.body.get("item") == item and isinstance(r.body.get("exclusion"), list)}


def whole(r: Record) -> None:
    """Raises for one that nobody can act on."""
    b = r.body
    if r.opaque or not all(isinstance(b.get(k), str) for k in _TEXTS) or type(b.get("epoch")) is not int or not _HEAD.match(b["head"]) \
            or not _PLACE.match(b["repo"]) or not _PLACE.match(b["branch"]) or ".." in b["branch"] + b["repo"] \
            or not isinstance(b.get("refused", []), list) or not isinstance(b.get("platform"), (str, type(None))):
        raise ValueError("a request to a host cannot be read")
    given = b.get("exclusions", [])
    if not isinstance(given, list) or not all(isinstance(one, list) and len(one) == 3 and all(isinstance(t, str) for t in one) for one in given):
        raise ValueError("a request to approve cannot be read")
    if r.kind == "obligation" and (b.get("platform") not in PLATFORMS or not isinstance(b.get("parts"), list)
                                   or not all(isinstance(p, str) for p in b["parts"])
                                   or not isinstance(b.get("definitions", {}), dict)):
        raise ValueError("an obligation cannot be read")


def named(records: list[Record], me: str) -> list[Asked]:
    """Everything that this host was asked for, and what is left of it."""
    newest: dict[tuple, Record] = {}
    moved = {r.body.get("id"): r.body.get("host") for r in sorted(records, key=lease_place)
             if r.kind == "judgement" and not r.opaque and r.body.get("what") == "reassign" and isinstance(r.body.get("id"), str)}
    of = by_item(records)
    rebuild: dict[tuple, Record] = {}

    def mine(r: Record) -> bool:
        return r.opaque or moved.get(name_of(r), r.body.get("host")) == me

    for r in records:
        if r.kind not in ("obligation", "request"):
            continue
        try:
            whole(r)
        except ValueError:
            if mine(r):
                raise
            continue                     # what nobody can act on asks nothing anew
        place = (r.kind, r.body["item"], r.body["what"], r.body.get("platform"))
        if r.kind == "request" and not mine(r):
            continue                     # a request is of its host: closing passes are asked of several at once
        if _rebuild(of(r.body["item"]), r):
            if mine(r):
                rebuild[place] = r
        elif r.host == cells.holder(of(r.body["item"]), r.body["item"], r.body["epoch"]):
            newest[place] = r            # an obligation of every host: one host owes a platform's cells
    return [Asked(name_of(r), r.body, _left(of(r.body["item"]), me, r)) for r in {**newest, **rebuild}.values() if mine(r)]


def _rebuild(records: list[Record], r: Record) -> bool:
    """A host that was given the WSL cells says that the archive is bad. It is owed again, as long as the same head is asked for."""
    b = r.body
    if b["what"] != "wsl-archive" or not b.get("refused"):
        return False
    owed = [one for one in records if one.kind == "obligation" and not one.opaque and one.host == cells.holder(records, b["item"], b["epoch"])
            and (one.body.get("what"), one.body.get("platform")) == ("cells", "wsl")]
    return bool(owed) and owed[-1].body.get("qualified") == b["qualified"] and r.host in cells.testers(records, b["item"], b["qualified"])


def _left(records: list[Record], me: str, r: Record) -> list[str]:
    b, mine = r.body, [one for one in records if one.host == me and not one.opaque and one.body.get("item") == r.body["item"]]
    if b["what"] == "cells":
        now, want = cells.newest_results(records, b["item"], b["platform"], b["qualified"]), b.get("definitions") or {}
        return [part for part in b["parts"] if part not in now or now[part]["result"] != "pass"
                or (part in want and now[part]["definitions"] != want[part])]
    if b["what"] == "approval":
        done = answered(records, b["item"])
        return [f"{platform} {part}" for part, platform, why in b.get("exclusions", []) if (part, platform, why) not in done]
    if b["what"] == "wsl-archive":
        # A refusal names the archive records that were not what they said, so a rebuild of
        # the same bytes is a new record that answers it.
        mine = [one for one in mine if one.id not in b.get("refused", [])]
    answer = {"wsl-archive": "archive", "closing": "closing", "code-review": "gate"}.get(b["what"])
    for one in mine:
        # A review answers the request of its own epoch: after a takeover it is asked again.
        if one.kind == answer and (one.body.get("head") == b["head"] and one.body.get("epoch") == b["epoch"]
                                   and MODEL.fullmatch(str(one.body.get("model"))) if answer == "gate"
                                   else one.body.get("qualified") == b["qualified"]) and one.body.get("gate") in (None, b["what"]):
            return []
    return [b["what"]]
