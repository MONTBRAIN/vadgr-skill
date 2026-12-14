"""What a considered pull request is, what its branch names, and where its evidence is: no token
and no request, so the fetch job and compute read the same set the same way."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Literal

from oracle.plans import patch_named
from verify.records import ITEM_ID, Item

# A branch of an iteration that may merge: the phase and the iteration of 1 to 18 ASCII digits
# each, so no number is too long to read, and an item id. Narrower than the fetch job's ITEM on
# purpose: ITEM chooses what to ask, this chooses what may merge.
BRANCH = re.compile(r"\Avadgr/([0-9]{1,18})\.([0-9]{1,18})/(" + ITEM_ID.pattern[2:-2] + r")\Z")
_OBJECT = re.compile(r"\A[0-9a-f]{40}\Z")
DESIGN = "design"
ROLES = ("docs", "skill", "product")

Kind = Literal["item", "patch", "design", "evidence", "other"]


@dataclass(frozen=True)
class Pull:
    repo: str        # owner/name
    number: int
    head: str
    ref: str
    order: int       # its place in row 10's answers


def considered(rows: list, machine: str, base: str) -> list[tuple[int, str, str]]:
    """The rows by the machine account, case ignored, to the base: each one's number, head and head
    branch. A kept row of another shape raises ValueError, which ends the run."""
    found = []
    for row in rows:
        login = row.get("user", {}).get("login") if isinstance(row.get("user"), dict) else None
        ref = row.get("base", {}).get("ref") if isinstance(row.get("base"), dict) else None
        if type(login) is str and login.casefold() == machine.casefold() and ref == base:
            number, head = row.get("number"), row.get("head")
            if type(number) is not int or number <= 0:
                raise ValueError("a number that is not a whole number above 0")
            if not isinstance(head, dict) or type(head.get("sha")) is not str or not _OBJECT.match(head["sha"]):
                raise ValueError("an object id that is not 40 lower-case hexadecimal characters")
            if type(head.get("ref")) is not str:
                raise ValueError("a head branch that is not text")
            found.append((number, head["sha"], head["ref"]))
    return found


def kind(pull: Pull, role: str) -> tuple[Kind, int | None, int | None, str | None, str | None]:
    """The kind of a pull request of a repository of this role, with the phase, the iteration, the
    item and the version its branch names."""
    if role not in ROLES:
        raise ValueError(f"{role}: no role of a repository")
    named = BRANCH.match(pull.ref) if role != "skill" else None
    if named is None:
        return "other", None, None, None, None
    phase, iteration, item = int(named.group(1)), int(named.group(2)), named.group(3)
    if pull.ref != f"vadgr/{phase}.{iteration}/{item}":    # a leading zero: the host takes only the exact name
        return "other", None, None, None, None
    if role == "docs":
        return ("design", phase, iteration, None, None) if item == DESIGN else ("evidence", phase, iteration, item, None)
    patch = patch_named(item)
    if patch is not None:
        return "patch", phase, iteration, item, patch[1]
    return "item", phase, iteration, item, None


def unreleased(rows: list, base: str, held: Callable[[str], bool]) -> list[dict]:
    """The merged pull requests of an item or a patch to the default branch whose merge the highest
    release does not hold, as `held` says of a commit; the lowest number first."""
    found = []
    for row in rows:
        ref = row["head"].get("ref") if isinstance(row.get("head"), dict) else None
        into = row["base"].get("ref") if isinstance(row.get("base"), dict) else None
        if type(row.get("merged_at")) is not str or into != base or type(ref) is not str \
                or kind(Pull("", 0, "", ref, 0), "product")[0] not in ("item", "patch"):
            continue
        commit = row.get("merge_commit_sha")
        if type(commit) is not str or not _OBJECT.match(commit):
            raise ValueError("a merged pull request with no merge commit")
        if not held(commit):
            found.append(row)
    return sorted(found, key=lambda row: row["number"])


def evidence_commit(pull: Pull, docs_open: list[Pull], docs_tip: str) -> tuple[str, int | None] | str:
    """The commit an item's evidence is read at: the head of its one open evidence pull request in
    the documents, or the documents' tip when there is none; the reason when there are two."""
    same = [d for d in docs_open if d.ref == pull.ref and kind(d, "docs")[0] == "evidence"]
    if len(same) > 1:
        return "two open evidence pull requests on the branch"
    return (same[0].head, same[0].number) if same else (docs_tip, None)


def folder(item: Item) -> str:
    """The item's evidence folder, the host's."""
    return f"e2e_evidence/{item.repo.rpartition('/')[2]}-{item.minor}/"
