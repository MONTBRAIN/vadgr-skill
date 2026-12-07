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
