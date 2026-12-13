"""The owner's mode of each iteration, from what no host can write: the iteration tables of
PLANS.md at the tip of the documents, his reviews and the releases on GitHub, and his record on the
control branch. Times are GitHub's, "YYYY-MM-DDTHH:MM:SSZ", so they compare as text.

What GitHub records is read through `Answers`, any object with `get(path)`; what cannot be read is
a ValueError."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple

from oracle.answers import listed
from oracle.plans import RULING, Iteration, patch_named
from verify.control import Mode

FIVE = 5
_BRANCH = re.compile(r"\Avadgr/([0-9]+)\.([0-9]+)/(.+)\Z")
# A comment, or a review not yet sent, decides nothing; any other state, even one not known
# here, ends an earlier approval.
_UNDECIDED = ("COMMENTED", "PENDING")


class Pull(NamedTuple):
    repo: str                # repository name
    number: int
    phase: int
    iteration: int
    design: bool
    created: str
    merged: str | None
    approved: str | None     # when he approved its head, if he did


@dataclass(frozen=True)
class Facts:
    pulls: tuple[Pull, ...]                  # each pull request of an iteration created after the ruling
    releases: dict[tuple[str, str], str]     # (repository name, version) -> published_at, published ones only


# -- one iteration ----------------------------------------------------------------------

def approval(reviews: list, owner: str, head: str) -> str | None:
    """When he approved that head: his latest review that is not a comment, if it approves it."""
    latest = None
    for r in reviews:
        user = r.get("user") if isinstance(r, dict) else None
        if isinstance(user, dict) and str(user.get("login", "")).casefold() == owner.casefold() and r.get("state") not in _UNDECIDED:
            latest = r
    if latest is None or latest.get("state") != "APPROVED" or latest.get("commit_id") != head:
        return None
    at = latest.get("submitted_at")
    return at if isinstance(at, str) else None


def _of(it: Iteration, facts: Facts) -> list[Pull]:
    return [p for p in facts.pulls if (p.phase, p.iteration) == (it.phase, it.number)]


def started(it: Iteration, facts: Facts) -> str | None:
    """When its first design pull request was created. One created after the last release of the row
    is the design of a patch, and starts nothing."""
    ended = max(facts.releases[(repo, v)] for repo, vs in it.versions.items() for v in vs) if released(it, facts) else None
    return min((p.created for p in _of(it, facts) if p.design and (ended is None or p.created <= ended)), default=None)


def run_in_a(it: Iteration, facts: Facts) -> bool:
    merged = [p for p in _of(it, facts) if p.merged is not None]
    implemented = {p.repo for p in merged if not p.design}
    return (any(p.design for p in merged) and all(repo in implemented for repo in it.versions)
            and all(p.approved is not None and p.approved <= p.merged for p in merged))


def released(it: Iteration, facts: Facts) -> bool:
    return bool(it.versions) and all((repo, v) in facts.releases for repo, vs in it.versions.items() for v in vs)


def successful(it: Iteration, facts: Facts) -> bool:
    start = started(it, facts)
    return start is not None and start >= RULING and run_in_a(it, facts) and released(it, facts)


# -- the schedule -----------------------------------------------------------------------

def as_of(facts: Facts, at: str) -> Facts:
    """What GitHub had recorded before that time: a pull request created later is not there, and a
    merge, an approval or a release made later is not yet."""
    pulls = tuple(p._replace(merged=p.merged if p.merged is not None and p.merged < at else None,
                             approved=p.approved if p.approved is not None and p.approved < at else None)
                  for p in facts.pulls if p.created < at)
    return Facts(pulls, {key: when for key, when in facts.releases.items() if when < at})


def count(order: list[Iteration], facts: Facts, before: str) -> int:
    """The successful A iterations done before that time, read from what was recorded before it,
    so nothing merged or approved later changes the count at an iteration's start."""
    then = as_of(facts, before)
    return sum(1 for it in order if successful(it, then))


def modes(order: list[Iteration], facts: Facts, record: Mode, now: str) -> dict[str, str]:
    """The mode of each iteration by its name."""
    if record.mode == "A":
        return {it.name: "A" for it in order}
    begun = [started(it, facts) for it in order]
    counts = [count(order, facts, start or now) for start in begun]
    # The first B is the earliest row that starts with five or more counted. Until one does, it
    # is the earliest unstarted row after all the started ones, since a row before them was skipped.
    # Once it has started it never moves, so a row that starts late takes the mode of its place.
    last = max((i for i, start in enumerate(begun) if start is not None), default=-1)
    at_five = [(start, i) for i, start in enumerate(begun) if start is not None and counts[i] >= FIVE]
    first = min(at_five)[1] if at_five else next((i for i in range(last + 1, len(order)) if counts[i] >= FIVE), None)
    got = {}
    for i, it in enumerate(order):
        start, n = begun[i], counts[i]
        mode = "A" if first is None or n < FIVE else ("B" if (i - first) % 2 == 0 else "A")
        if record.mode == "B" and (start is None or start > str(record.since)):
            mode = "B"
        got[it.name] = mode
    return got


def open_iteration(order: list[Iteration], facts: Facts) -> Iteration | None:
    return next((it for it in order if not released(it, facts)), None)


# -- what GitHub records ----------------------------------------------------------------

def _pulls(answers, repo: str, owner: str, docs: bool) -> list[Pull]:
    found = []
    for row in listed(answers, f"repos/{repo}/pulls?state=all&sort=created&direction=desc&", until=RULING):
        head, created, merged = row.get("head"), row.get("created_at"), row.get("merged_at")
        if not isinstance(head, dict) or not isinstance(created, str) or not isinstance(row.get("number"), int) \
                or not (merged is None or isinstance(merged, str)):
            raise ValueError(f"a pull request of {repo} cannot be read")
        named = _BRANCH.match(str(head.get("ref", "")))
        if created < RULING or named is None or (docs and named.group(3) != "design"):
            continue
        if not docs and patch_named(named.group(3)) is not None:
            continue                     # a patch is no work of the row that it patches
        approved = None
        if merged is not None:
            reviews = listed(answers, f"repos/{repo}/pulls/{row['number']}/reviews?")
            approved = approval(reviews, owner, str(head.get("sha")))
        found.append(Pull(repo.rpartition("/")[2], row["number"], int(named.group(1)), int(named.group(2)), docs,
                          created, merged, approved))
    return found


def _release(answers, repo: str | None, version: str) -> str | None:
    if repo is None:
        return None
    answer = answers.get(f"repos/{repo}/releases/tags/v{version}")
    if answer.status == 404:
        return None
    if answer.status != 200 or not isinstance(answer.body, dict):
        raise ValueError(f"the release v{version} of {repo}: {answer.said}")
    body = answer.body
    published = body.get("published_at")
    return published if body.get("draft") is False and body.get("prerelease") is False and isinstance(published, str) else None


def read_facts(answers, owner: str, docs: str, products: list[str], order: list[Iteration]) -> Facts:
    """The pull requests of every iteration since the ruling, and the releases of each
    iteration that has one, and of each up to the first that is not released."""
    pulls = tuple(_pulls(answers, docs, owner, True)) + tuple(p for repo in products for p in _pulls(answers, repo, owner, False))
    full = {repo.rpartition("/")[2]: repo for repo in products}
    begun = {(p.phase, p.iteration) for p in pulls}
    releases: dict[tuple[str, str], str] = {}
    before_open = True
    for it in order:
        if not before_open and (it.phase, it.number) not in begun:
            continue
        for repo, versions in it.versions.items():
            for v in versions:
                published = _release(answers, full.get(repo), v)
                if published is not None:
                    releases[(repo, v)] = published
        before_open = before_open and released(it, Facts(pulls, releases))
    return Facts(pulls, releases)
