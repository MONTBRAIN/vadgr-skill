"""One reading of the oracle: every signal of every product repository, then the defects
. The verifying job calls it with `records=None`, which leaves out the one signal
that lives on the ledger."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from gates.desk import Unjudged
from gates.items import current
from gates.mode import iterations, plan_at_tip
from ledger import gitcmd
from ledger.records import Record
from oracle import signals as S
from oracle.defects import Defect, defects

_TIMEOUT_S = 600
_DOCS_REF = "refs/vadgr-work/plans"


@dataclass(frozen=True)
class Reading:
    defects: tuple
    untimed: tuple          # (repository, tag) of each patch tag GitHub has given no time
    now: str                # the time of the scan, which an untimed tag seen first now counts at


def _remote(clone: Path) -> str:
    return "upstream" if "upstream" in gitcmd.run(clone, "remote", timeout=_TIMEOUT_S).stdout.split() else "origin"


def fetched(home: Path, api, full: str) -> S.Repo:
    """The upstream's default branch and tags, into refs of their own, so no fork's tag is read."""
    name = full.rpartition("/")[2]
    clone = Path(home) / "repos" / name
    head, tags = f"refs/vadgr-work/oracle/{name}/head", f"refs/vadgr-work/oracle/{name}/tags/"
    about = S._get(api, f"repos/{full}")
    base = about.get("default_branch") if isinstance(about, dict) else None
    if not isinstance(base, str) or not base:
        raise ValueError(f"the default branch of {full} cannot be read")
    try:
        gitcmd.run(clone, "fetch", "-q", "--prune", "--no-tags", "--refmap=", _remote(clone), f"+refs/heads/{base}:{head}",
                   f"+refs/tags/*:{tags}*", timeout=_TIMEOUT_S)
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"{full} cannot be fetched: {exc}") from exc
    return S.Repo(name, full, clone, head, tags, base)


def _patch_log(home: Path, docs: str) -> str:
    clone = Path(home) / "repos" / docs.rpartition("/")[2]
    try:
        return gitcmd.run(clone, "show", f"{_DOCS_REF}:general/PATCHES.md", timeout=_TIMEOUT_S).stdout
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"PATCHES.md cannot be read: {exc}") from exc


def _has(repo: S.Repo, path: str) -> bool:
    """Whether the tip has that file; a git that fails is no answer."""
    try:
        out = gitcmd.run(repo.clone, "ls-tree", "--name-only", repo.head, "--", path, timeout=_TIMEOUT_S)
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"{repo.full} cannot be read: {exc}") from exc
    return bool(out.stdout.strip())


def read(home: Path, settings: dict, api, records: list[Record] | None, now: str,
         first_seen: dict[tuple[str, str], str] | None = None) -> Reading:
    """`first_seen` gives the time an untimed tag was first seen, which it counts at; one not in
    it counts at `now`."""
    try:
        order = iterations(plan_at_tip(home, settings["docs"]))
    except Unjudged as exc:
        raise ValueError(str(exc)) from exc
    log = _patch_log(home, settings["docs"])
    found: list[S.Signal] = []
    releases: dict[tuple[str, str], str] = {}
    floors: dict[tuple[str, str], str] = {}
    for full in settings["products"]:
        repo = fetched(home, api, full)
        line = S.Line(repo)
        times, pulls = S.Times(api, repo, line), S.Pulls(api, repo)
        found += S.reverts(repo, line, times, pulls)
        tags = S.patches(repo, line, times, S.logged_of(log, repo.name), S.planned_of(order, repo.name))
        for s in tags:
            if s.at is None:             # an untimed tag is never dated before its commit reached GitHub
                name = s.source[len("patch:"):]
                floors[(s.repo, name)] = times.commit(line.tag(name) or "")
        found += tags
        found += S.quiet(repo, line, times, S.minors_of(repo, line, order, pulls), pulls)
        if _has(repo, ".github/workflows/candidate.yml"):
            found += S.failed(repo, line, S.runs(api, full, workflow="candidate.yml"), api)
        if records is not None:
            for r in records:
                item = current(records, r.body.get("item")) if r.kind == "item" and not r.opaque else None
                if item is not None and item.repo == full and item.state == "released" and (full, item.minor) not in releases:
                    release = S._get(api, f"repos/{full}/releases/tags/v{item.minor}", missing=True)
                    if isinstance(release, dict) and isinstance(release.get("published_at"), str):
                        releases[(full, item.minor)] = release["published_at"]
    if records is not None:
        found += S.regressions(records, releases)
    untimed = tuple((s.repo, s.source[len("patch:"):]) for s in found if s.at is None)
    seen = first_seen or {}
    timed = [s if s.at is not None else replace(s, at=max(seen.get(k, now), floors[k])) for s in found
             for k in [(s.repo, s.source[len("patch:"):])]]
    return Reading(tuple(defects(timed)), untimed, now)


__all__ = ["Defect", "Reading", "fetched", "read"]
