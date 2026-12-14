"""What a product has on its default branch after its highest release, as GitHub says now."""

from __future__ import annotations

from dataclasses import dataclass

from oracle.answers import PAGE, PAGES, Answers, body, listed
from oracle.plans import RULING, highest
from verify.pulls import unreleased


@dataclass(frozen=True)
class Shipped:
    tags: tuple[str, ...]
    after: frozenset[str]         # the commits of the default branch that the highest release does not hold
    waiting: tuple[dict, ...]     # the merges of the system that it does not hold, the lowest number first


def _after(answers: Answers, repo: str, top: str, branch: str) -> frozenset[str]:
    found: list[str] = []
    for page in range(1, PAGES + 1):
        got = body(answers, f"repos/{repo}/compare/v{top}...{branch}?per_page={PAGE}&page={page}")
        total, rows = (got.get("total_commits"), got.get("commits")) if isinstance(got, dict) else (None, None)
        if type(total) is not int or not isinstance(rows, list) or not all(isinstance(r, dict) and type(r.get("sha")) is str for r in rows):
            raise ValueError(f"the commits of {repo} after v{top} cannot be read")
        found += [r["sha"] for r in rows]
        if len(found) >= total or not rows:
            break
    if len(found) != total:
        raise ValueError(f"GitHub gives {len(found)} of {total} commits of {repo} after v{top}")
    return frozenset(found)


def shipped(answers: Answers, repo: str) -> Shipped:
    """ValueError when something of it cannot be read."""
    tags = tuple(t["name"] for t in listed(answers, f"repos/{repo}/tags?") if type(t.get("name")) is str)
    said = body(answers, f"repos/{repo}")
    branch = said.get("default_branch") if isinstance(said, dict) else None
    if type(branch) is not str:
        raise ValueError(f"the default branch of {repo} cannot be read")
    rows, top = listed(answers, f"repos/{repo}/pulls?state=closed&sort=created&direction=desc&", until=RULING), highest(list(tags))
    if top is None:
        return Shipped(tags, frozenset(), tuple(unreleased(rows, branch, lambda commit: False)))
    after = _after(answers, repo, top, branch)
    return Shipped(tags, after, tuple(unreleased(rows, branch, lambda commit: commit not in after)))
