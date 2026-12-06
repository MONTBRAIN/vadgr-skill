"""The work of a host that is gone, kept and told."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from effects.kinds import KINDS, Found, problem
from ledger import gitcmd
from ledger.records import Record
from supervisor.config import Config

_TIMEOUT_S = 600
_BRANCH = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
_ITEM = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")


def _epochs(records: list[Record]) -> dict[str, dict[int, str]]:
    """The host of each epoch of each item."""
    found: dict[str, dict[int, str]] = {}
    for r in records:
        b = r.body
        if r.kind == "assignment" and not r.opaque and isinstance(b.get("item"), str) and type(b.get("epoch")) is int \
                and isinstance(b.get("host"), str):
            found.setdefault(b["item"], {})[b["epoch"]] = b["host"]
    return found


def _said(records: list[Record], what: str) -> list[dict]:
    return [r.body for r in records if r.kind == "judgement" and not r.opaque and r.body.get("what") == what]


def archive_ref(repo: str, item: str, branch: str, epoch: int, *end: str) -> str:
    for part in (repo, item, branch, *end):
        if not _BRANCH.match(part) or ".." in part or part.endswith((".", ".lock")) or ".lock/" in part:
            raise ValueError(f"{part!r} makes no ref name")
    return f"refs/vadgr/archive/{repo}/{item}/{branch}/{epoch}/{'/'.join(end)}"


# -- by the conductor --------------------------------------------------------------------

def branches(home: Path, config: Config, records: list[Record]) -> list[tuple[dict, str, str]]:
    """Every branch that an earlier assignee pushed, now in the store. Each is said once."""
    epochs, done = _epochs(records), {b.get("ref") for b in _said(records, "archived")}
    found = []
    for r in records:
        claim = r.body.get("claim") if r.kind == "intent" and not r.opaque and r.body.get("kind") == "push-branch" else None
        fields = r.body.get("fields")
        if not isinstance(claim, dict) or not isinstance(fields, dict):
            continue
        item, epoch = claim.get("item"), claim.get("epoch")
        of = epochs.get(item, {}) if isinstance(item, str) and _ITEM.match(item) else {}
        if type(epoch) is not int or of.get(epoch) != r.host or epoch >= max(of, default=0):
            continue
        repo, branch = str(fields.get("repo")).rpartition("/")[2], str(fields.get("branch"))
        clone = next((c for c in config.clones if c.path == f"repos/{repo}"), None)
        try:
            ref = archive_ref(repo, item, branch, epoch, "pushed", r.host)
        except ValueError:
            continue
        if clone is None or ref in done:
            continue
        done.add(ref)
        path = home / clone.path
        there = gitcmd.run(path, "ls-remote", clone.origin, f"refs/heads/{branch}", timeout=_TIMEOUT_S).stdout.split("\t")[0].strip()
        if there:
            gitcmd.run(path, "fetch", "-q", "--no-tags", "--refmap=", clone.origin, f"+refs/heads/{branch}:refs/vadgr-work/kept", timeout=_TIMEOUT_S)
            there = gitcmd.run(path, "rev-parse", "refs/vadgr-work/kept", timeout=_TIMEOUT_S).stdout.strip()
            gitcmd.run(path, "push", "-q", "--no-verify", config.store_url, f"{there}:{ref}", timeout=_TIMEOUT_S)
        found.append(({"what": "archived", "item": item, "host": r.host, "ref": ref, "commit": there}, ref, there))
    return found


def intents(records: list[Record], retired: set[str], look: Callable[[str, dict], Found]) -> list[dict]:
    """What a retired host left open, read and never made."""
    settled = {(b.get("host"), b.get("key")) for b in _said(records, "reconciled")}
    found = []
    for host in sorted(h for h in retired if isinstance(h, str)):
        mine = [r for r in records if r.host == host and not r.opaque]
        closed = {r.body.get("key") for r in mine if r.kind == "completion"}
        for r in mine:
            key, kind, fields = (r.body.get(k) for k in ("key", "kind", "fields"))
            if r.kind != "intent" or key in closed or (host, key) in settled or problem(KINDS, kind, fields) is not None:
                continue
            got = look(kind, fields)
            if got.state in ("done", "absent"):
                settled.add((host, key))
                found.append({"what": "reconciled", "host": host, "key": key, "result": "done" if got.state == "done" else "void",
                              "detail": got.detail})
    return found


# -- by the new assignee -------------------------------------------------------------------

def inherited(records: list[Record], item: str, epoch: int) -> list[dict]:
    """Every place of the work of the earlier epochs of that item."""
    places = [{"what": "archived", "host": b.get("host"), "ref": b.get("ref"), "commit": b.get("commit")}
              for b in _said(records, "archived") if b.get("item") == item and b.get("commit")]
    newest: dict[tuple, dict] = {}
    for r in records:
        parts = str(r.body.get("key")).split("/") if r.kind in ("snapshot", "abandoned") and not r.opaque else []
        if len(parts) < 4 or parts[1] != item or not parts[-1].isdigit() or int(parts[-1]) >= epoch or not r.body.get("commit"):
            continue
        ref = r.body.get("ref") if r.kind == "abandoned" else f"refs/vadgr/wip/{r.body['key']}/{r.host}/{r.body.get('slot')}"
        newest[(r.kind, r.host, r.body["key"])] = {"what": r.kind, "host": r.host, "ref": ref, "commit": r.body["commit"]}
    return places + sorted(newest.values(), key=lambda p: (p["what"], p["host"], p["ref"]))
