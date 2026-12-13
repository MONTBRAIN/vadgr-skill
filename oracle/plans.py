"""The iterations of the plan: each row of an iteration table of PLANS.md, with the versions each
repository's column names. The oracle and the gates read the plan with this one reader."""

from __future__ import annotations

import re
from dataclasses import dataclass

RULING = "2026-12-05T00:00:00Z"     # an iteration counts when it started after 2026-12-04
_PHASE = re.compile(r"^## Phase ([0-9]{1,18})\b")     # a longer number, or other digits, is no phase
_IN_PHASE = "### The iterations in this phase"
_VERSION = re.compile(r"`(\d+\.\d+\.\d+)`")
_FENCE = re.compile(r" {0,3}```")
_N = r"(?:0|[1-9][0-9]{0,17})"
# A patch is named by the version that it ships, which is never the first of its line.
PATCH = re.compile(rf"\Apatch-([A-Za-z0-9_][A-Za-z0-9_.-]*)-({_N}\.{_N}\.[1-9][0-9]{{0,17}})\Z")
_TAG = re.compile(rf"\Av({_N}\.{_N}\.{_N})\Z")


@dataclass(frozen=True)
class Iteration:
    phase: int
    number: int
    versions: dict[str, tuple[str, ...]]    # repository name -> each version of its column

    @property
    def name(self) -> str:
        return f"{self.phase}.{self.number}"


@dataclass(frozen=True)
class Row:
    phase: int
    section: int                # counts the iterations headings of the file from 1
    cells: tuple[str, ...]


def fences(lines: list[str]) -> tuple[list[bool], bool]:
    """For each line, whether it lies in a code fence, the opening and closing lines included, and
    whether every fence closes. A line that starts with three backquotes after at most three spaces
    opens a fence, and the next such line closes it. Every reader of the documents finds fences here."""
    out, inside = [], False
    for line in lines:
        fence = _FENCE.match(line) is not None
        out.append(inside or fence)
        if fence:
            inside = not inside
    return out, not inside


def rows(text: str) -> list[Row]:
    """Every line of each table under the iterations heading of a phase, its header and delimiter
    row included, in file order. The comparison and the oracle read the plan's rows here."""
    found, phase, inside, section = [], None, False, 0
    # Lines end at line feeds, as for every document, a carriage return before one dropped.
    every = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    # What is in a code fence is an example, and no plan; a fence that does not close runs to the end.
    for line, fenced in zip(every, fences(every)[0]):
        if fenced:
            continue
        if re.match(r"^#{1,2} ", line):
            at = _PHASE.match(line)
            phase, inside = (int(at.group(1)) if at is not None else None), False
        elif line.startswith("#"):
            inside = line.strip() == _IN_PHASE and phase is not None
            section += inside
        elif inside and line.startswith("|"):
            found.append(Row(phase, section, tuple(c.strip() for c in line.strip().strip("|").split("|"))))
    return found


def iterations(text: str) -> list[Iteration]:
    found, at, names = [], None, []
    for row in rows(text):
        if (row.phase, row.section) != at:
            at, names = (row.phase, row.section), []
        cells = row.cells
        if cells[0] == "#":
            names = [c.strip("`") for c in cells]
        elif re.fullmatch(r"[0-9]{1,18}", cells[0]) and names:
            versions = {n: tuple(_VERSION.findall(c)) for n, c in zip(names, cells) if n.startswith("vadgr")}
            found.append(Iteration(row.phase, int(cells[0]), {n: v for n, v in versions.items() if v}))
    if not found:
        raise ValueError("PLANS.md names no iteration")
    return found


# -- a patch ----------------------------------------------------------------------------------

def patch_named(item: str) -> tuple[str, str] | None:
    """The repository and the version of an item that is a patch; None for any other item."""
    named = PATCH.match(item)
    return None if named is None else (named.group(1), named.group(2))


def numbers(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in version.split("."))


def highest(tags: list) -> str | None:
    """The highest version among the version tags."""
    found = [m.group(1) for m in (_TAG.match(t) for t in tags if type(t) is str) if m is not None]
    return max(found, key=numbers, default=None)


def next_patch(tags: list) -> str | None:
    """The one version that a patch may ship: the highest released one with its third number one
    higher. None when nothing was released."""
    top = highest(tags)
    if top is None:
        return None
    major, minor, third = numbers(top)
    return f"{major}.{minor}.{third + 1}"


def patched(order: list[Iteration], name: str, version: str) -> tuple[Iteration, str] | None:
    """The iteration whose row has the highest version of that repository below that one on the same
    line, and that version: what the patch is of. None when no row has one."""
    mine = numbers(version)
    below = [(numbers(v), it, v) for it in order for v in it.versions.get(name, ())
             if numbers(v)[:2] == mine[:2] and numbers(v) < mine]
    if not below:
        return None
    _, it, found = max(below, key=lambda b: b[0])
    return it, found
