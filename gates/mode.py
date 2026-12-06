"""The owner's mode of each iteration, from what no host can write: the
iteration tables of PLANS.md at the tip of the documents, his reviews and the releases on
GitHub, and his record on the control branch. Times are GitHub's, "YYYY-MM-DDTHH:MM:SSZ",
so they compare as text."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from commands.protections import check_records
from gates.desk import Unjudged
from ledger import gitcmd
from ledger.control import MODE, Mode, mode_of

RULING = "2026-12-05T00:00:00Z"     # an iteration counts when it started after 2026-12-04
FIVE = 5
_PHASE = re.compile(r"^## Phase (\d+)\b")
_IN_PHASE = "### The iterations in this phase"
_VERSION = re.compile(r"`(\d+\.\d+\.\d+)`")
_BRANCH = re.compile(r"\Avadgr/(\d+)\.(\d+)/(.+)\Z")
# A comment, or a review not yet sent, decides nothing; any other state, even one not known
# here, ends an earlier approval.
_UNDECIDED = ("COMMENTED", "PENDING")
_PAGE, _PAGES, _TIMEOUT_S = 100, 20, 600


@dataclass(frozen=True)
class Iteration:
    phase: int
    number: int
    versions: dict[str, tuple[str, ...]]    # repository name -> each version of its column

    @property
    def name(self) -> str:
        return f"{self.phase}.{self.number}"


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


# -- the plan -------------------------------------------------------------------------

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
    return min((p.created for p in _of(it, facts) if p.design), default=None)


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

def _get(api, path: str) -> Any:
    answer = api.get(path)
    if answer.status != 200:
        raise Unjudged(f"{path}: {answer.said}")
    return answer.body


def listed(api, path: str, *, until: str | None = None) -> list[dict]:
    rows: list[dict] = []
    for page in range(1, _PAGES + 1):
        some = _get(api, f"{path}per_page={_PAGE}&page={page}")
        if not isinstance(some, list) or not all(isinstance(r, dict) for r in some):
            raise Unjudged(f"{path} cannot be read")
        rows += some
        if len(some) < _PAGE or (until is not None and some and str(some[-1].get("created_at")) < until):
            return rows
    raise Unjudged(f"{path} has more than {_PAGES} pages")


def _pulls(api, repo: str, owner: str, docs: bool) -> list[Pull]:
    found = []
    for row in listed(api, f"repos/{repo}/pulls?state=all&sort=created&direction=desc&", until=RULING):
        head, created, merged = row.get("head"), row.get("created_at"), row.get("merged_at")
        if not isinstance(head, dict) or not isinstance(created, str) or not isinstance(row.get("number"), int) \
                or not (merged is None or isinstance(merged, str)):
            raise Unjudged(f"a pull request of {repo} cannot be read")
        named = _BRANCH.match(str(head.get("ref", "")))
        if created < RULING or named is None or (docs and named.group(3) != "design"):
            continue
        approved = None
        if merged is not None:
            reviews = listed(api, f"repos/{repo}/pulls/{row['number']}/reviews?")
            approved = approval(reviews, owner, str(head.get("sha")))
        found.append(Pull(repo.rpartition("/")[2], row["number"], int(named.group(1)), int(named.group(2)), docs,
                          created, merged, approved))
    return found


def _release(api, repo: str | None, version: str) -> str | None:
    if repo is None:
        return None
    answer = api.get(f"repos/{repo}/releases/tags/v{version}")
    if answer.status == 404:
        return None
    if answer.status != 200 or not isinstance(answer.body, dict):
        raise Unjudged(f"the release v{version} of {repo}: {answer.said}")
    body = answer.body
    published = body.get("published_at")
    return published if body.get("draft") is False and body.get("prerelease") is False and isinstance(published, str) else None


def read_facts(api, owner: str, docs: str, products: list[str], order: list[Iteration]) -> Facts:
    """The pull requests of every iteration since the ruling, and the releases of each
    iteration that has one, and of each up to the first that is not released."""
    pulls = tuple(_pulls(api, docs, owner, True)) + tuple(p for repo in products for p in _pulls(api, repo, owner, False))
    full = {repo.rpartition("/")[2]: repo for repo in products}
    begun = {(p.phase, p.iteration) for p in pulls}
    releases: dict[tuple[str, str], str] = {}
    before_open = True
    for it in order:
        if not before_open and (it.phase, it.number) not in begun:
            continue
        for repo, versions in it.versions.items():
            for v in versions:
                published = _release(api, full.get(repo), v)
                if published is not None:
                    releases[(repo, v)] = published
        before_open = before_open and released(it, Facts(pulls, releases))
    return Facts(pulls, releases)


# -- what a host shows and gates on -----------------------------------------------------

def digest(text: str | None) -> str:
    """Which record of his mode a pass read: "" for none."""
    return "" if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def plan_at_tip(home: Path, docs: str) -> str:
    """PLANS.md at the tip of the documents' default branch, from this host's clone."""
    clone = Path(home) / "repos" / docs.rpartition("/")[2]
    try:
        remote = "upstream" if "upstream" in gitcmd.run(clone, "remote", timeout=_TIMEOUT_S).stdout.split() else "origin"
        gitcmd.run(clone, "fetch", "-q", "--no-tags", "--refmap=", remote, "+HEAD:refs/vadgr-work/plans", timeout=_TIMEOUT_S)
        return gitcmd.run(clone, "show", "refs/vadgr-work/plans:PLANS.md", timeout=_TIMEOUT_S).stdout
    except (gitcmd.GitError, OSError) as exc:
        raise Unjudged(f"PLANS.md cannot be read: {exc}")


def settings_of(view) -> dict:
    settings, _ = check_records(view)
    if settings is None:
        raise Unjudged("authority/settings.json cannot be read")
    return settings


@dataclass(frozen=True)
class Now:
    order: list[Iteration]
    facts: Facts
    modes: dict[str, str]
    count: int
    open: Iteration | None
    schedule: dict[str, str] = field(default_factory=dict)     # the modes with his record set aside


def current(home: Path, view, api, now: str) -> Now:
    """The schedule as it stands now, or Unjudged when something it reads cannot be read."""
    settings = settings_of(view)
    try:
        order = iterations(plan_at_tip(home, settings["docs"]))
    except ValueError as exc:
        raise Unjudged(str(exc))
    facts = read_facts(api, settings["owner"], settings["docs"], settings["products"], order)
    return Now(order, facts, modes(order, facts, mode_of(view.control_text(MODE)), now), count(order, facts, now),
               open_iteration(order, facts), modes(order, facts, Mode("schedule", None, ""), now))
