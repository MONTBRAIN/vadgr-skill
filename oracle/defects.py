"""The defects of the oracle: the minor plus the chain of commits that fixed it, each counted
once, with its weight."""

from __future__ import annotations

from dataclasses import dataclass

from oracle.signals import Signal, number


@dataclass(frozen=True)
class Defect:
    key: str
    repo: str
    minors: tuple
    at: str
    weight: int
    kinds: tuple
    sources: tuple
    times: tuple               # of each signal that is no patch of it: the brake counts the defect at each


def _first(signals: list[Signal]) -> Signal:
    return min(signals, key=lambda s: (s.at or "", s.source))


def _above(patch: Signal, minors: list[str]) -> bool:
    """Above one of the minors on the same line: the same first two digits, a higher third."""
    mine = number(patch.minor)
    return mine is not None and any((n := number(m)) is not None and n[:2] == mine[:2] and n[2] < mine[2] for m in minors)


def _own(s: Signal) -> set[str]:
    """The revert commit of a revert: its source is revert:<commit>, or revert:<commit>:<reverted>."""
    return {s.source.split(":")[1]} if s.kind == "revert" else set()


def _joined(a: Signal, b: Signal) -> bool:
    """A shared commit, other than the one revert commit of both: one commit that reverts two is two."""
    return bool((a.commits & b.commits) - (_own(a) & _own(b)))


def defects(found: list[Signal]) -> list[Defect]:
    chains: list[list[Signal]] = []
    for one in sorted((s for s in found if s.kind != "patch"), key=lambda s: (s.at or "", s.source)):
        same = [c for c in chains if c[0].repo == one.repo and any(_joined(s, one) for s in c)]
        chains = [c for c in chains if c not in same] + [[s for c in same for s in c] + [one]]
    patches = sorted((s for s in found if s.kind == "patch"), key=lambda s: number(s.minor) or (0, 0, 0))
    taken: set[tuple[str, str]] = set()
    out = []
    for chain in sorted(chains, key=lambda c: (_first(c).at or "", _first(c).source)):
        first = _first(chain)
        # A revert's newest release that shipped the defect too: its patch can only be on the newest line.
        minors = [m for s in chain for m in (s.minor, s.newest) if m]
        own = {c for s in chain for c in _own(s)}
        fits = [p for p in patches if p.repo == first.repo and p.at is not None and p.at > (first.at or "")
                and (_above(p, minors) or own & p.commits)]
        chosen = fits[0] if fits else None
        if chosen is not None:
            taken.add((chosen.repo, chosen.source))
        kinds = {s.kind for s in chain} | ({"patch"} if chosen else set())
        out.append(Defect(first.source, first.repo, tuple(sorted(set(minors), key=number)), first.at or "",
                          2 if "quiet-fix" in kinds else 1, tuple(sorted(kinds)),
                          tuple(sorted({s.source for s in chain} | ({chosen.source} if chosen else set()))),
                          tuple(sorted(s.at or "" for s in chain))))
    for p in patches:
        if (p.repo, p.source) not in taken:
            out.append(Defect(p.source, p.repo, (p.minor,), p.at or "", 1, ("patch",), (p.source,), (p.at or "",)))
    return sorted(out, key=lambda d: (d.at, d.key))
