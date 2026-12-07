"""The iterations of the plan: each row of an iteration table of PLANS.md, with the versions each
repository's column names. The oracle and the gates read the plan with this one reader."""

from __future__ import annotations

import re
from dataclasses import dataclass

RULING = "2026-12-05T00:00:00Z"     # an iteration counts when it started after 2026-12-04
_PHASE = re.compile(r"^## Phase (\d+)\b")
_IN_PHASE = "### The iterations in this phase"
_VERSION = re.compile(r"`(\d+\.\d+\.\d+)`")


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
    cells: tuple[str, ...]


def rows(text: str) -> list[Row]:
    """Every line of each table under the iterations heading of a phase, its header and delimiter
    row included, in file order. The comparison and the oracle read the plan's rows here."""
    found, phase, inside = [], None, False
    # What is in a code fence is an example, and no plan.
    for line in re.sub(r"^```.*?^```\s*$", "", text, flags=re.MULTILINE | re.DOTALL).splitlines():
        if re.match(r"^#{1,2} ", line):
            at = _PHASE.match(line)
            phase, inside = (int(at.group(1)) if at is not None else None), False
        elif line.startswith("#"):
            inside = line.strip() == _IN_PHASE and phase is not None
        elif inside and line.startswith("|"):
            found.append(Row(phase, tuple(c.strip() for c in line.strip().strip("|").split("|"))))
    return found


def iterations(text: str) -> list[Iteration]:
    found, phase, names = [], None, []
    for row in rows(text):
        if row.phase != phase:
            phase, names = row.phase, []
        cells = row.cells
        if cells[0] == "#":
            names = [c.strip("`") for c in cells]
        elif cells[0].isdigit() and names:
            versions = {n: tuple(_VERSION.findall(c)) for n, c in zip(names, cells) if n.startswith("vadgr")}
            found.append(Iteration(row.phase, int(cells[0]), {n: v for n, v in versions.items() if v}))
    if not found:
        raise ValueError("PLANS.md names no iteration")
    return found
