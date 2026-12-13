"""The branches of an iteration: one per item, and the design's in the documents. Each is
made and read here, with the standard library alone, and so is the name of an archive ref."""

from __future__ import annotations

import re

# The oracle's, the mode's and the fetch job's pattern, with the ASCII digits alone.
ITERATION = re.compile(r"\Avadgr/([0-9]+)\.([0-9]+)/(.+)\Z")
DESIGN = "design"
_N = r"(?:0|[1-9][0-9]{0,17})"
# The plan reader's pattern of a patch.
_PATCH = re.compile(rf"\Apatch-([A-Za-z0-9_][A-Za-z0-9_.-]*)-({_N}\.{_N}\.[1-9][0-9]{{0,17}})\Z")
_BRANCH = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")


def item_branch(phase: int, iteration: int, item: str) -> str:
    return f"vadgr/{phase}.{iteration}/{item}"


def design_branch(phase: int, iteration: int) -> str:
    return item_branch(phase, iteration, DESIGN)


def parsed(ref: str) -> tuple[int, int, str] | None:
    """The phase, the iteration and the last part of a branch of an iteration; None for any other."""
    named = ITERATION.match(ref)
    return None if named is None else (int(named.group(1)), int(named.group(2)), named.group(3))


def item_id_problem(item: str) -> str | None:
    """Why an item may not have this id: its branch would read as the design's or as a patch's."""
    if item == DESIGN:
        return f"{item} is reserved for the design's branch"
    if item.startswith("patch-") and not _PATCH.match(item):
        return f"{item} is reserved: an id that starts with patch- is patch-<repository>-<the version that it ships>"
    return None


def archive_ref(repo: str, item: str, branch: str, epoch: int, *end: str) -> str:
    for part in (repo, item, branch, *end):
        if not _BRANCH.match(part) or ".." in part or part.endswith((".", ".lock")) or ".lock/" in part:
            raise ValueError(f"{part!r} makes no ref name")
    return f"refs/vadgr/archive/{repo}/{item}/{branch}/{epoch}/{'/'.join(end)}"
