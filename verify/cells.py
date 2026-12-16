"""What the records of the cells say is proved, and the rules of the gates that read them: every
platform's cells, the closing passes and the evidence. Each rule reads records and what its caller
gathered, and gives "" for a pass or the reason it refuses."""

from __future__ import annotations

import hashlib
import re

from verify.parts import PLATFORMS, Runbook
from verify.records import Record, in_order, name_of

SHA = re.compile(r"\A[0-9a-f]{64}\Z")
BLOB = re.compile(r"\A[0-9a-f]{40}\Z")
_FILE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")

_FIELDS = {"platform": str, "head": str, "qualified": str, "part": str, "result": str, "cells": dict, "definitions": dict}

CLOSINGS = 3
# Every evidence folder holds a .gitattributes of exactly these bytes, so git stores each file below
# it as written, whatever line conversion the clone that commits it sets.
ATTRIBUTES = b"* -text\n"
CONVERTED = "the evidence folder stores its files with line conversion: it needs a .gitattributes of '* -text' first"

# What an export of the product leaves out: the runbooks, their harness and the evidence.
OUTSIDE = ("E2E/", "e2e_evidence/")


def _rows(records: list[Record], item: str, platform: str) -> list[dict]:
    """Of that platform, the oldest first. One that cannot be read is an error."""
    found = []
    for r in records:
        if r.kind != "cell":
            continue
        if r.opaque or not isinstance(r.body.get("item"), str):
            raise ValueError("a result cannot be read")
        if r.body["item"] != item:
            continue
        if not all(isinstance(r.body.get(k), t) for k, t in _FIELDS.items()):
            raise ValueError(f"a result of {item} cannot be read")
        if r.body["platform"] == platform:
            found.append(r)
    return [r.body for r in in_order(found)]


def _newest(records: list[Record], item: str) -> tuple[int | None, str | None]:
    """The newest epoch of that item, and who holds it when exactly one host does."""
    found = [r.body for r in records if r.kind == "assignment" and not r.opaque and r.body.get("item") == item
             and type(r.body.get("epoch")) is int]
    newest = max((b["epoch"] for b in found), default=None)
    hosts = {b["host"] if isinstance(b.get("host"), str) else None for b in found if b["epoch"] == newest}
    return newest, hosts.pop() if len(hosts) == 1 else None


def holder(records: list[Record], item: str, epoch: int | None = None) -> str | None:
    """Who holds the newest epoch of that item, when it is that epoch or none is named."""
    newest, who = _newest(records, item)
    return who if newest is not None and epoch in (None, newest) else None


def _whole_archive(b: dict, qualified: str) -> bool:
    name = b.get("name")
    return isinstance(name, str) and bool(_FILE.match(name)) and not name.endswith(".") and isinstance(b.get("sha256"), str) \
        and bool(SHA.match(b["sha256"])) and b.get("place") == f"artifacts/{qualified[:16]}/{name}"


def _asked(records: list[Record], item: str, qualified: str) -> tuple[str | None, list[Record]]:
    """Who holds that item, and what was asked of hosts for that head under its newest epoch."""
    epoch, who = _newest(records, item)
    return who, [r for r in records if r.kind == "obligation" and not r.opaque and r.body.get("epoch") == epoch
                 and r.body.get("item") == item and r.body.get("qualified") == qualified]


def _given(records: list[Record], asked: list[Record]) -> list:
    """The hosts that those obligations name, and the ones to which the conductor moved them."""
    names = [name_of(r) for r in asked]
    return [r.body.get("host") for r in asked] + [r.body.get("host") for r in records if r.kind == "judgement" and not r.opaque
                                                  and r.body.get("what") == "reassign" and r.body.get("id") in names]


def testers(records: list[Record], item: str, qualified: str) -> list:
    """Each host that was given the WSL cells of that head. What one refused stays refused when the cells go on."""
    who, asked = _asked(records, item, qualified)
    return _given(records, [r for r in asked if r.host == who and (r.body.get("what"), r.body.get("platform")) == ("cells", "wsl")])


def archive(records: list[Record], item: str, qualified: str) -> Record | None:
    """The newest WSL archive of that head that no tester refused, of a host that was given the work to build it."""
    who, asked = _asked(records, item, qualified)
    orders = [r for r in asked if r.body.get("what") == "wsl-archive" and r.host in (who, *testers(records, item, qualified))]
    builders, refused = _given(records, orders), [one for r in orders if isinstance(r.body.get("refused"), list) for one in r.body["refused"]]
    found = in_order([r for r in records if r.kind == "archive" and not r.opaque and r.host in builders and r.id not in refused
                      and r.body.get("item") == item and r.body.get("qualified") == qualified and _whole_archive(r.body, qualified)])
    return found[-1] if found else None


def newest_results(records: list[Record], item: str, platform: str, qualified: str) -> dict[str, dict]:
    """The newest result of each part on that head. One of WSL is of the newest archive, and with no
    archive it can only be blocked."""
    built = archive(records, item, qualified) if platform == "wsl" else None

    def counts(body: dict) -> bool:
        return platform != "wsl" or (body["result"] == "blocked" if built is None else body.get("artifact") == built.body["sha256"])
    return {body["part"]: body for body in _rows(records, item, platform) if body["qualified"] == qualified and counts(body)}


def _passed(body: dict) -> dict[str, str]:
    """Each cell that passed there, and its definition."""
    rows = body["cells"]
    return {name: d for name, d in body["definitions"].items() if isinstance(rows.get(name), dict) and rows[name].get("result") == "pass"}


def unproved(book: Runbook, records: list[Record], item: str, platform: str, qualified: str, parts: list[str]) -> list[str]:
    now = newest_results(records, item, platform, qualified)
    return [part for part in parts if part not in now or now[part]["result"] != "pass"
            or any(_passed(now[part]).get(c.id) != c.definition for c in book.cells_of(platform, part))]


def last_proved(records: list[Record], item: str, platform: str) -> tuple[str, dict[str, str]] | None:
    """The newest head of which this platform passed a part, and the definition of each
    cell that it passed there."""
    at, head, proved = None, "", {}
    for body in _rows(records, item, platform):
        if body["result"] == "pass":
            if body["qualified"] != at:
                at, proved = body["qualified"], {}
            head = body["head"]
            proved = {**proved, **_passed(body)}
        elif body["qualified"] == at:
            proved = {name: d for name, d in proved.items() if name not in body["definitions"]}
    return None if at is None else (head, proved)


# -- the rules of the gates ---------------------------------------------------------------

def approved(records: list[Record], item: str) -> set[tuple]:
    """The part, the platform and the reason of each exclusion that the conductor approved."""
    return {(b.get("part"), b.get("platform"), b.get("why")) for b in (r.body for r in records if r.kind == "judgement" and not r.opaque)
            if b.get("what") == "not-needed" and b.get("item") == item}


def every(book: Runbook, records: list[Record], item: str, qualified: str) -> str:
    """Every platform passed every part that it owes on that head, and the conductor approved each
    exclusion of the matrix for its reason."""
    left = [f"{platform} {part}" for platform in PLATFORMS
            for part in unproved(book, records, item, platform, qualified, book.owed(platform))]
    if left:
        return "not passed on this head: " + ", ".join(left)
    done = approved(records, item)
    alone = [f"{platform} {part}" for (part, platform), why in book.excluded.items() if (part, platform, why) not in done]
    if alone:
        return "excluded and not approved: " + ", ".join(alone)
    return ""


def closing(book: Runbook, records: list[Record], item: str, qualified: str, hosts: dict) -> str:
    """Three closing passes on that head, none failed, over as many machines of the host map as can
    run a part, up to three, that together ran every cell that their platforms owe."""
    machines = {h["host_id"]: h["machine_id"] for h in hosts["hosts"]}
    able = {h["machine_id"] for h in hosts["hosts"] if book.owed(h["platform"])}
    rows = [r for r in records if r.kind == "closing" and not r.opaque and r.body.get("item") == item
            and r.body.get("qualified") == qualified]
    failed = [r.host for r in rows if r.body.get("result") != "pass"]
    if failed:
        return f"a closing pass failed on this head: {', '.join(failed)}"
    runs = {(r.host, r.body.get("run")) for r in rows}
    if len(runs) < CLOSINGS:
        return f"{len(runs)} of {CLOSINGS} closing passes"
    over = {machines.get(r.host) for r in rows} - {None}
    if len(over) < min(CLOSINGS, len(able)):
        return f"the passes are of {len(over)} machines, and {len(able)} can run it"
    ran = {name for r in rows if isinstance(r.body.get("ran"), dict) for name in r.body["ran"]}
    owed = {cell.id for h in hosts["hosts"] if h["host_id"] in {r.host for r in rows} for cell in book.cells_of(h["platform"])}
    nobody = [cell.id for cell in book.cells if cell.id in owed - ran]
    if nobody:
        return "no closing pass ran: " + ", ".join(nobody)
    return ""


def blob(data: bytes) -> str:
    """The git blob id of those bytes, as `git hash-object --no-filters` gives it."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _whole_evidence(one: object) -> bool:
    return isinstance(one, dict) and isinstance(one.get("sha256"), str) and bool(SHA.match(one["sha256"])) \
        and isinstance(one.get("blob"), str) and bool(BLOB.match(one["blob"]))


def evidence(records: list[Record], item: str, qualified: str, committed: set[str]) -> str:
    """Every file that a result of that head names is committed, by its git blob id: committed
    holds the blob ids of the files of the evidence folder at the evidence commit. A row with no
    blob id beside its sha256 is refused, and its host records the part again."""
    named = [(f"{platform} {cell}", one) for platform in PLATFORMS
             for body in newest_results(records, item, platform, qualified).values()
             for cell, row in body["cells"].items() for one in row["evidence"]]
    if not named:
        return "no result of this head names any evidence"
    # The rule sees ids and no paths: that this blob is the folder's own .gitattributes, at its
    # top, is for the caller to check, as the host's gate does from ls-tree.
    if blob(ATTRIBUTES) not in committed:
        return CONVERTED
    old = sorted({who for who, one in named if not _whole_evidence(one)})
    if old:
        return "recorded with no git blob id beside its sha256, so its host records it again: " + ", ".join(old)
    left = sorted({who for who, one in named if one["blob"] not in committed})
    if left:
        return "not committed: " + ", ".join(left)
    return ""


# -- the qualified head -------------------------------------------------------------------

def outside(path: str) -> bool:
    """The evidence and the runbooks, which no cell runs. A harness under E2E/ is code: it judges
    cells, so a change of it moves the qualified head."""
    return path.startswith("e2e_evidence/") or path.startswith("E2E/") and path.endswith(".md")


def qualified(rows: list[str]) -> str:
    """The hash of the product tree without its evidence and its runbooks, from its rows as
    `git ls-tree -r -z` prints them."""
    kept = [row for row in rows if not outside(row.partition("\t")[2])]
    return hashlib.sha256("\0".join(kept).encode("utf-8", "surrogateescape")).hexdigest()
