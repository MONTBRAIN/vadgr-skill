"""One reading of the oracle: every signal of every product repository from git's and GitHub's
answers, then the defects. It reads no file, holds no token and starts no process: whoever calls it
gives the answers, the plan and the patch log."""

from __future__ import annotations

from dataclasses import dataclass, replace

from oracle import signals as S
from oracle.answers import Answers
from oracle.defects import defects
from oracle.plans import iterations

_CANDIDATE = ".github/workflows/candidate.yml"
PATCH_LOG = "general/PATCHES.md"     # in the documents, read by the host and by the fetch job


@dataclass(frozen=True)
class Reading:
    defects: tuple
    untimed: tuple          # (repository, tag) of each patch tag GitHub has given no time
    now: str                # the time of the scan, which an untimed tag seen first now counts at


@dataclass(frozen=True)
class Inputs:
    products: tuple             # each product's Repo
    plan: str                   # the text of PLANS.md
    patch_log: str              # the text of PATCH_LOG
    now: str
    first_seen: dict | None     # (repository, tag) -> when an untimed tag was first seen; None counts it now


def compute(answers: Answers, inputs: Inputs, extra=()) -> Reading:
    """Every signal of the products, with `extra` given by the caller, grouped into defects."""
    order = iterations(inputs.plan)
    found: list[S.Signal] = []
    floors: dict[tuple[str, str], str] = {}
    for repo in inputs.products:
        line = S.Line(repo, answers)
        times, pulls = S.Times(answers, repo, line), S.Pulls(answers, repo)
        found += S.reverts(repo, line, times, pulls)
        tags = S.patches(repo, line, times, S.logged_of(inputs.patch_log, repo.name), S.planned_of(order, repo.name))
        for s in tags:
            if s.at is None:             # an untimed tag is never dated before its commit reached GitHub
                name = s.source[len("patch:"):]
                floors[(s.repo, name)] = times.commit(line.tag(name) or "")
        found += tags
        found += S.quiet(repo, line, times, S.minors_of(repo, line, order, pulls), pulls)
        if line.has(_CANDIDATE):
            found += S.failed(repo, line, S.runs(answers, repo.full, workflow="candidate.yml"), answers)
    found += list(extra)
    untimed = tuple((s.repo, s.source[len("patch:"):]) for s in found if s.at is None)
    seen = inputs.first_seen or {}
    timed = [s if s.at is not None else replace(s, at=max(seen.get(k, inputs.now), floors[k])) for s in found
             for k in [(s.repo, s.source[len("patch:"):])]]
    return Reading(tuple(defects(timed)), untimed, inputs.now)


__all__ = ["PATCH_LOG", "Inputs", "Reading", "compute"]
