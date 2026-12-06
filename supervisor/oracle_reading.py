"""What a host does to read the oracle: it fetches each product's upstream into private refs, asks
git in the clones under the home and GitHub through its api, reads the plan and the patch log at the
documents' tip, and reads the one signal that lives on the ledger, the regression. The rules
themselves are the oracle's, over the answers this file gives."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gates.desk import Unjudged
from gates.items import Item, current
from gates.mode import plan_at_tip
from ledger import gitcmd
from ledger.records import Record
from oracle import signals as S
from oracle.answers import Run
from oracle.read import Inputs, Reading, compute
from oracle.signals import START, Repo, Signal, number

_TIMEOUT_S = 600
_DOCS_REF = "refs/vadgr-work/plans"


class HostAnswers:
    """Git in each product's clone under the home, and GitHub through `api`. It holds, for its own
    life, each answer the oracle says never changes; one is built for the process."""

    def __init__(self, home: Path, api):
        self.home, self.api = Path(home), api
        self.repos: dict[str, Repo] = {}       # name -> Repo, which an answer is held for
        self._held: dict[str, Any] = {}

    def clone(self, name: str) -> Path:
        return self.home / "repos" / name

    def git(self, repo: str, *args: str) -> Run:
        try:
            out = gitcmd.run(self.clone(repo), *args, timeout=_TIMEOUT_S, check=False)
        except (gitcmd.GitError, OSError) as exc:      # no exit code: no answer
            raise ValueError(f"git {' '.join(args)} in {repo}: {exc}") from exc
        return Run(out.returncode, out.stdout, out.stderr)

    def get(self, path: str) -> Any:
        if path in self._held:
            return self._held[path]
        answer = self.api.get(path)
        repo = next((r for r in self.repos.values() if path.startswith(f"repos/{r.full}/")), None)
        if repo is not None and S.kept(repo, path, answer):
            self._held[path] = answer
        return answer


def _remote(clone: Path) -> str:
    return "upstream" if "upstream" in gitcmd.run(clone, "remote", timeout=_TIMEOUT_S).stdout.split() else "origin"


def fetched(home: Path, answers: HostAnswers, full: str) -> Repo:
    """The upstream's default branch and tags, into refs of their own, so no fork's tag is read."""
    name = full.rpartition("/")[2]
    clone = Path(home) / "repos" / name
    head, tags = f"refs/vadgr-work/oracle/{name}/head", f"refs/vadgr-work/oracle/{name}/tags/"
    about = S._get(answers, f"repos/{full}")
    base = about.get("default_branch") if isinstance(about, dict) else None
    if not isinstance(base, str) or not base:
        raise ValueError(f"the default branch of {full} cannot be read")
    try:
        gitcmd.run(clone, "fetch", "-q", "--prune", "--no-tags", "--refmap=", _remote(clone), f"+refs/heads/{base}:{head}",
                   f"+refs/tags/*:{tags}*", timeout=_TIMEOUT_S)
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"{full} cannot be fetched: {exc}") from exc
    return Repo(name, full, head, tags, base)


def _patch_log(home: Path, docs: str) -> str:
    clone = Path(home) / "repos" / docs.rpartition("/")[2]
    try:
        return gitcmd.run(clone, "show", f"{_DOCS_REF}:general/PATCHES.md", timeout=_TIMEOUT_S).stdout
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"PATCHES.md cannot be read: {exc}") from exc


def read(home: Path, settings: dict, answers: HostAnswers, records: list[Record] | None, now: str,
         first_seen: dict[tuple[str, str], str] | None = None) -> Reading:
    """One reading on this host. `records=None` leaves out the regression, as the verifying job
    does. `first_seen` gives the time an untimed tag was first seen, which it counts at; one not in
    it counts at `now`."""
    try:
        plan = plan_at_tip(home, settings["docs"])
    except Unjudged as exc:
        raise ValueError(str(exc)) from exc
    log = _patch_log(home, settings["docs"])
    products = []
    for full in settings["products"]:
        repo = fetched(home, answers, full)
        answers.repos[repo.name] = repo
        products.append(repo)
    extra: list[Signal] = []
    if records is not None:
        releases: dict[tuple[str, str], str] = {}
        for full in settings["products"]:
            for r in records:
                item = current(records, r.body.get("item")) if r.kind == "item" and not r.opaque else None
                if item is not None and item.repo == full and item.state == "released" and (full, item.minor) not in releases:
                    release = S._get(answers, f"repos/{full}/releases/tags/v{item.minor}", missing=True)
                    if isinstance(release, dict) and isinstance(release.get("published_at"), str):
                        releases[(full, item.minor)] = release["published_at"]
        extra = regressions(records, releases)
    return compute(answers, Inputs(tuple(products), plan, log, now, first_seen), extra)


def regressions(records: list[Record], releases: dict[tuple[str, str], str]) -> list[Signal]:
    """A cell that passed in an earlier released version and fails in a later one."""
    released: dict[str, Item] = {}
    for r in records:
        if r.kind == "item" and not r.opaque and isinstance(r.body.get("item"), str):
            item = current(records, r.body["item"])
            if item is not None and item.state == "released" and number(item.minor) is not None:
                released[item.item] = item
    results: dict[str, dict[tuple[str, str], tuple[str, str]]] = {}
    for name in released:
        # The oldest first by when each was written, as obligations/state.py reads them: records of
        # several hosts come in no order of time.
        rows = [r for r in records if r.kind == "cell" and not r.opaque and r.body.get("item") == name
                and isinstance(r.body.get("cells"), dict) and isinstance(r.body.get("definitions"), dict)]
        cells = [r.body for r in sorted(rows, key=lambda r: r.at or "")]
        if not cells:
            continue
        tree = cells[-1].get("qualified")
        mine: dict[tuple[str, str], tuple[str, str]] = {}
        for body in cells:
            if body.get("qualified") != tree:
                continue
            for cell, row in body["cells"].items():
                if isinstance(row, dict):
                    mine[(str(body.get("platform")), cell)] = (str(row.get("result")), str(body["definitions"].get(cell)))
        results[name] = mine
    found = []
    by_repo: dict[str, list[Item]] = {}
    for item in released.values():
        by_repo.setdefault(item.repo, []).append(item)
    for full, items in by_repo.items():
        items.sort(key=lambda i: number(i.minor))
        for n, later in enumerate(items):
            at = releases.get((full, later.minor))
            if at is None or at < START:
                continue
            for (platform, cell), (result, definition) in sorted(results.get(later.item, {}).items()):
                if result != "fail":
                    continue
                if any(results.get(earlier.item, {}).get((platform, cell)) == ("pass", definition) for earlier in items[:n]):
                    found.append(Signal("regression", full.rpartition("/")[2], later.minor, at, frozenset({later.head}), 1,
                                        f"regression:{later.item}:{platform}:{cell}"))
    return found
