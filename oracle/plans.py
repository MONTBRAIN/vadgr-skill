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


def iterations(text: str) -> list[Iteration]:
    found, phase, inside, names = [], None, False, []
    # What is in a code fence is an example, and no plan.
    for line in re.sub(r"^```.*?^```\s*$", "", text, flags=re.MULTILINE | re.DOTALL).splitlines():
        if re.match(r"^#{1,2} ", line):
            at = _PHASE.match(line)
            phase, inside = (int(at.group(1)) if at is not None else None), False
        elif line.startswith("#"):
            inside, names = line.strip() == _IN_PHASE and phase is not None, []
        elif inside and line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells[0] == "#":
                names = [c.strip("`") for c in cells]
            elif cells[0].isdigit() and names:
                versions = {n: tuple(_VERSION.findall(c)) for n, c in zip(names, cells) if n.startswith("vadgr")}
                found.append(Iteration(phase, int(cells[0]), {n: v for n, v in versions.items() if v}))
    if not found:
        raise ValueError("PLANS.md names no iteration")
    return found
