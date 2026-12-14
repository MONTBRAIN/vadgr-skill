"""What the records of the cells say is proved, and the rules of the gates that read them: every
platform's cells, the closing passes and the evidence. Each rule reads records and what its caller
gathered, and gives "" for a pass or the reason it refuses."""

from __future__ import annotations

import hashlib
import re

from verify.parts import PLATFORMS, Runbook
from verify.records import Record, in_order

SHA = re.compile(r"\A[0-9a-f]{64}\Z")
BLOB = re.compile(r"\A[0-9a-f]{40}\Z")
_FILE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")

_FIELDS = {"platform": str, "head": str, "qualified": str, "part": str, "result": str, "cells": dict, "definitions": dict}

CLOSINGS = 3
# Every evidence folder holds a .gitattributes of exactly these bytes, so git stores each file below
# it as written, whatever line conversion the clone that commits it sets.
ATTRIBUTES = b"* -text\n"
CONVERTED = "the evidence folder stores its files with line conversion: it needs a .gitattributes of '* -text' first"

# The evidence and the runbooks, which a qualified head leaves out.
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


def archive(records: list[Record], item: str, qualified: str) -> Record | None:
    """The newest WSL archive of that head, of a host that the holder asked to build it."""
    epoch, who = _newest(records, item)
    builders = {r.body["host"] for r in records if r.kind == "obligation" and not r.opaque and r.host == who
                and r.body.get("epoch") == epoch and isinstance(r.body.get("host"), str)
                and r.body.get("what") == "wsl-archive" and r.body.get("item") == item and r.body.get("qualified") == qualified}
    found = in_order([r for r in records if r.kind == "archive" and not r.opaque and r.host in builders
                      and r.body.get("item") == item and r.body.get("qualified") == qualified and _whole_archive(r.body, qualified)])
    return found[-1] if found else None


def newest_results(records: list[Record], item: str, platform: str, qualified: str) -> dict[str, dict]:
    """The newest result of each part on that head. One of WSL is of the newest archive."""
    built = archive(records, item, qualified) if platform == "wsl" else None
    return {body["part"]: body for body in _rows(records, item, platform) if body["qualified"] == qualified
            and (platform != "wsl" or (built is not None and body.get("artifact") == built.body["sha256"]))}


def unproved(book: Runbook, records: list[Record], item: str, platform: str, qualified: str, parts: list[str]) -> list[str]:
    now = newest_results(records, item, platform, qualified)
    return [part for part in parts if part not in now or now[part]["result"] != "pass"
            or any(now[part]["definitions"].get(c.id) != c.definition for c in book.cells if c.part == part)]


def last_proved(records: list[Record], item: str, platform: str) -> tuple[str, dict[str, str]] | None:
    """The newest head of which this platform passed a part, and the definition of each
    cell that it passed there."""
    at, head, proved = None, "", {}
    for body in _rows(records, item, platform):
        if body["result"] == "pass":
            if body["qualified"] != at:
                at, proved = body["qualified"], {}
            head = body["head"]
            proved = {**proved, **body["definitions"]}
        elif body["qualified"] == at:
            proved = {name: d for name, d in proved.items() if name not in body["definitions"]}
    return None if at is None else (head, proved)


# -- the rules of the gates ---------------------------------------------------------------

def _lacked(records: list[Record], item: str, platform: str, qualified: str) -> dict[str, bool]:
    """Each cell that this platform says it does not have, and whether the conductor approved that
    for this reason and this text of the cell."""
    approved = {(b.get("cell"), b.get("why"), b.get("definition")) for b in (r.body for r in records if r.kind == "judgement" and not r.opaque)
                if b.get("what") == "not-needed" and b.get("item") == item and b.get("platform") == platform}
    return {name: (name, row.get("observed"), body["definitions"].get(name)) in approved
            for body in newest_results(records, item, platform, qualified).values()
            for name, row in body["cells"].items() if row.get("result") == "elsewhere"}


def every(book: Runbook, records: list[Record], item: str, qualified: str) -> str:
    """Every platform passed every part its matrix owes on that head, every cell ran somewhere, and
    the conductor approved for its reason each exclusion and each cell that a platform does not have."""
    left, ran = [], set()
    for platform in PLATFORMS:
        parts = book.owed(platform)
        left += [f"{platform} {part}" for part in unproved(book, records, item, platform, qualified, parts)]
        for body in newest_results(records, item, platform, qualified).values():
            ran |= {name for name, row in body["cells"].items() if row.get("result") == "pass"}
    if left:
        return "not passed on this head: " + ", ".join(left)
    parts = {part for platform in PLATFORMS for part in book.owed(platform)}
    nobody = [cell.id for cell in book.cells if cell.part in parts and cell.id not in ran]
    if nobody:
        return "run by nobody: " + ", ".join(nobody)
    approved = {(b.get("part"), b.get("platform"), b.get("why")) for b in (r.body for r in records if r.kind == "judgement" and not r.opaque)
                if b.get("what") == "not-needed" and b.get("item") == item and b.get("cell") is None}
    alone = [f"{platform} {part}" for (part, platform), why in book.excluded.items() if (part, platform, why) not in approved]
    if alone:
        return "excluded and not approved: " + ", ".join(alone)
    alone = [f"{platform} {name}" for platform in PLATFORMS for name, yes in _lacked(records, item, platform, qualified).items() if not yes]
    if alone:
        return "elsewhere and not approved: " + ", ".join(alone)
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
    owed = set()
    for platform in {h["platform"] for h in hosts["hosts"] if h["host_id"] in {r.host for r in rows}}:
        parts, lacked = book.owed(platform), _lacked(records, item, platform, qualified)
        owed |= {cell.id for cell in book.cells if cell.part in parts and not lacked.get(cell.id)}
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

def qualified(rows: list[str]) -> str:
    """The hash of the product tree without its evidence and its runbooks, from its rows as
    `git ls-tree -r -z` prints them."""
    kept = [row for row in rows if not row.partition("\t")[2].startswith(OUTSIDE)]
    return hashlib.sha256("\0".join(kept).encode("utf-8", "surrogateescape")).hexdigest()
