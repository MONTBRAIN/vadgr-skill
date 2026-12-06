"""The signals of the oracle: whether the system shipped a defect, read from git, GitHub and the
cell records, never from what it says of itself."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gates.desk import Unjudged
from gates.items import Item, current
from gates.mode import RULING, Iteration, listed
from ledger import gitcmd
from ledger.records import Record
from oracle.paths import pinned, source

START = RULING
_TIMEOUT_S = 300
_PAGE, _PAGES = 100, 20
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_VERSION = re.compile(r"\Av(\d+)\.(\d+)\.(\d+)\Z")
_NUMBER = re.compile(r"\A(\d+)\.(\d+)\.(\d+)\Z")
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})\b")
_BUTTON = re.compile(r"Reverts ([\w.-]+/[\w.-]+)#(\d+)\b")
_BRANCH = re.compile(r"\Avadgr/(\d+)\.(\d+)/(.+)\Z")
_PATCH = re.compile(r"\Apatch-(\d+\.\d+\.\d+)\Z")
_CANDIDATE = ".github/workflows/candidate.yml"
_FAILED = ("failure", "timed_out", "startup_failure")
# GitHub dates a commit of the line by its merge, at most a day after the committer date, so a
# commit dated a day before the start or earlier never counts.
_SLACK_S = 86400

# What never changes once a pull request is merged, kept for the life of the process: its
# commits and its files by (repository, number), and a commit's merge times by (repository, sha)
# once a merged pull request contains it.
_COMMITS: dict[tuple[str, int], list[dict]] = {}
_FILES: dict[tuple[str, int], list[str]] = {}
_MERGED: dict[tuple[str, str], list[str]] = {}


@dataclass(frozen=True)
class Repo:
    name: str          # the column of the plan, `vadgr`
    full: str          # `MONTBRAIN/vadgr`
    clone: Path
    head: str          # the ref of the upstream's default branch in the clone
    tags: str          # the ref prefix of the upstream's tags in the clone
    base: str          # the name of the default branch on GitHub


@dataclass(frozen=True)
class Signal:
    kind: str
    repo: str
    minor: str
    at: str | None
    commits: frozenset
    weight: int
    source: str


@dataclass(frozen=True)
class Minor:
    version: str
    merge: str
    tag: str | None
    number: int        # its pull request


def number(version: str) -> tuple[int, int, int] | None:
    found = _NUMBER.match(version)
    return tuple(int(x) for x in found.groups()) if found else None  # type: ignore[return-value]


def _iso(when: str) -> str:
    return datetime.fromisoformat(when).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(when: str) -> float:
    return datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _get(api, path: str, missing: bool = False) -> Any:
    answer = api.get(path)
    if missing and answer.status == 404:
        return None
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    return answer.body


class Line:
    """The first-parent commits of the default branch, oldest first, and what git says of them."""

    def __init__(self, repo: Repo):
        self.repo = repo
        self.commits: list[str] = []
        self.dates: dict[str, str] = {}
        self.parents: dict[str, list[str]] = {}
        out = self._git("log", "--first-parent", "--reverse", "--format=%H%x00%cI%x00%P", repo.head)
        for row in out.splitlines():
            sha, date, parents = row.split("\0")
            self.commits.append(sha)
            self.dates[sha] = _iso(date)
            self.parents[sha] = parents.split()
        self.index = {sha: n for n, sha in enumerate(self.commits)}
        # A commit's time is never earlier than a first-parent commit before it.
        self.bounded: dict[str, str] = {}
        highest = ""
        for sha in self.commits:
            highest = max(highest, self.dates[sha])
            self.bounded[sha] = highest
        self._versions: list[tuple[tuple[int, int, int], str, str]] | None = None

    def _git(self, *args: str, check: bool = True) -> str:
        try:
            return gitcmd.run(self.repo.clone, *args, timeout=_TIMEOUT_S, check=check).stdout
        except gitcmd.GitError as exc:
            raise ValueError(str(exc)) from exc

    def since(self, start: str) -> list[str]:
        """The line commits whose time can be from the start on."""
        floor = datetime.fromtimestamp(_seconds(start) - _SLACK_S, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [sha for sha in self.commits if self.bounded[sha] >= floor]

    def _answer(self, *args: str) -> bool:
        """Exit 0 is yes and 1 is no; anything else is git failing, which is no answer."""
        out = gitcmd.run(self.repo.clone, *args, timeout=_TIMEOUT_S, check=False)
        if out.returncode not in (0, 1):
            raise ValueError(f"git {' '.join(args)}: {out.stderr.strip()}")
        return out.returncode == 0

    def resolve(self, ref: str) -> str | None:
        args = ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        return self._git(*args).strip() if self._answer(*args) else None

    def ancestor(self, older: str, newer: str) -> bool:
        return self._answer("merge-base", "--is-ancestor", older, newer)

    def files(self, old: str | None, new: str) -> list[str]:
        out = self._git("diff", "--name-only", "-z", "--no-renames", old or _EMPTY_TREE, new)
        return [f for f in out.split("\0") if f]

    def changed(self, sha: str) -> list[str]:
        parents = self.parents.get(sha) or self._git("rev-list", "--parents", "-n", "1", sha).split()[1:]
        return self.files(parents[0] if parents else None, sha)

    def committed(self, sha: str) -> str:
        return self.dates.get(sha) or _iso(self._git("log", "-1", "--format=%cI", sha).strip())

    def message(self, sha: str) -> str:
        return self._git("log", "-1", "--format=%B", sha)

    def brought(self, sha: str) -> list[str]:
        """What a line commit brings in: the other side of a merge, or itself."""
        parents = self.parents[sha]
        if len(parents) > 1:
            return self._git("rev-list", f"{parents[0]}..{sha}").split()
        return [sha]

    def versions(self) -> list[tuple[tuple[int, int, int], str, str]]:
        """Each version tag of the upstream: its number, its name and its commit, lowest first."""
        if self._versions is None:
            found = []
            out = self._git("for-each-ref", "--format=%(refname)%00%(objectname)%00%(*objectname)", self.repo.tags)
            for row in out.splitlines():
                ref, obj, peeled = row.split("\0")
                name = ref[len(self.repo.tags):]
                version = _VERSION.match(name)
                if version is not None:
                    found.append((tuple(int(x) for x in version.groups()), name, peeled or obj))
            self._versions = sorted(found)
        return self._versions

    def tag(self, name: str) -> str | None:
        return next((commit for _, n, commit in self.versions() if n == name), None)

    def minor_of(self, sha: str) -> str:
        """The lowest version tag that contains the commit, or "" when none does."""
        return next((name[1:] for _, name, commit in self.versions() if self.ancestor(sha, commit)), "")

    def before(self, name: str) -> tuple[str, str] | None:
        """The version tag before a tag: the highest lower version whose commit is its ancestor."""
        mine = next((n, c) for n, t, c in self.versions() if t == name)
        lower = [(n, t, c) for n, t, c in self.versions() if n < mine[0] and self.ancestor(c, mine[1])]
        return (lower[-1][1], lower[-1][2]) if lower else None


class Times:
    """GitHub's clock, the one seam to it: every time a signal carries comes from here."""

    def __init__(self, api, repo: Repo, line: Line):
        self.api, self.repo, self.line = api, repo, line
        self._merged: dict[str, list[str]] = {}

    def _merges(self, sha: str) -> list[str]:
        """The merge times of the merged pull requests that contain it. One that has some keeps
        them; one that has none may gain one, and is read again at the next reading."""
        kept = _MERGED.get((self.repo.full, sha))
        if kept is not None:
            return kept
        if sha not in self._merged:
            rows = _get(self.api, f"repos/{self.repo.full}/commits/{sha}/pulls")
            if not isinstance(rows, list):
                raise ValueError(f"the pull requests of {sha[:8]} cannot be read")
            self._merged[sha] = sorted(str(p["merged_at"]) for p in rows if isinstance(p, dict) and p.get("merged_at")
                                       and isinstance(p.get("base"), dict) and p["base"].get("ref") == self.repo.base)
            if self._merged[sha]:
                _MERGED[(self.repo.full, sha)] = self._merged[sha]
        return self._merged[sha]

    def commit(self, sha: str) -> str:
        merged = self._merges(sha)
        if merged:
            return merged[0]
        return self.line.bounded.get(sha) or self.line.committed(sha)

    def tag(self, tag: str, commit: str) -> str | None:
        found = []
        release = _get(self.api, f"repos/{self.repo.full}/releases/tags/{tag}", missing=True)
        if isinstance(release, dict) and isinstance(release.get("published_at"), str):
            found.append(release["published_at"])
        found += [str(r.get("created_at")) for r in runs(self.api, self.repo.full, branch=tag)
                  if r.get("event") == "push" and r.get("head_sha") == commit
                  and isinstance(r.get("head_repository"), dict) and r["head_repository"].get("full_name") == self.repo.full]
        floor = self.commit(commit)
        if found:
            return max(min(found), floor)
        return None if self._merges(commit) else floor


def _updated(api, path: str) -> list[dict]:
    """Pull requests by their last update, newest first, every page down to one that ends before
    the start: a pull request merged from the start on was updated from then on."""
    rows: list[dict] = []
    for page in range(1, _PAGES + 1):
        some = _get(api, f"{path}per_page={_PAGE}&page={page}")
        if not isinstance(some, list) or not all(isinstance(r, dict) for r in some):
            raise ValueError(f"{path} cannot be read")
        rows += some
        if len(some) < _PAGE or str(some[-1].get("updated_at")) < START:
            return rows
    raise ValueError(f"{path} has more than {_PAGES} pages")


def _every(api, path: str) -> list[dict]:
    try:
        return listed(api, path)
    except Unjudged as exc:
        raise ValueError(str(exc)) from exc


class Pulls:
    """The repository's pull requests merged into the default branch from the start, and their
    commits and files, which never change once merged and so are read once per process."""

    def __init__(self, api, repo: Repo):
        self.api, self.repo = api, repo
        rows = _updated(api, f"repos/{repo.full}/pulls?state=closed&base={repo.base}&sort=updated&direction=desc&")
        self.merged = [p for p in rows if isinstance(p.get("merged_at"), str) and p["merged_at"] >= START]

    def commits(self, number_: int) -> list[dict]:
        key = (self.repo.full, number_)
        if key not in _COMMITS:
            _COMMITS[key] = _every(self.api, f"repos/{self.repo.full}/pulls/{number_}/commits?")
        return _COMMITS[key]

    def files(self, number_: int) -> list[str]:
        """Every path the pull request changed, both names of a rename, whatever its merge method
        kept on the line."""
        key = (self.repo.full, number_)
        if key not in _FILES:
            rows = _every(self.api, f"repos/{self.repo.full}/pulls/{number_}/files?")
            _FILES[key] = [str(f[k]) for f in rows for k in ("filename", "previous_filename") if isinstance(f.get(k), str)]
        return _FILES[key]

    def of(self, sha: str) -> dict | None:
        return next((p for p in self.merged if p.get("merge_commit_sha") == sha), None)

    def number(self, n: int) -> dict | None:
        return next((p for p in self.merged if p.get("number") == n), None)


def runs(api, full: str, *, branch: str | None = None, workflow: str | None = None) -> list[dict]:
    """The runs of a repository, by tag or branch or of one workflow, every page, with the
    total GitHub gives checked."""
    path = (f"repos/{full}/actions/workflows/{workflow}/runs?created=%3E%3D{START[:10]}&" if workflow
            else f"repos/{full}/actions/runs?branch={branch}&")
    rows: list[dict] = []
    for page in range(1, _PAGES + 1):
        body = _get(api, f"{path}per_page={_PAGE}&page={page}")
        some = body.get("workflow_runs") if isinstance(body, dict) else None
        total = body.get("total_count") if isinstance(body, dict) else None
        if not isinstance(some, list) or type(total) is not int:
            raise ValueError(f"{path} cannot be read")
        rows += [r for r in some if isinstance(r, dict)]
        if len(rows) >= total or len(some) < _PAGE:
            if len(rows) != total:
                raise ValueError(f"{path} lists {len(rows)} of {total}")
            return rows
    raise ValueError(f"{path} has more than {_PAGES} pages")


# -- the signals ----------------------------------------------------------------------------------

def reverts(repo: Repo, line: Line, times, pulls: Pulls) -> list[Signal]:
    found = []
    for c in line.since(START):
        parents = line.parents[c]
        if not parents:
            continue
        messages = [line.message(one) for one in line.brought(c)]
        targets: set[str] = set()
        pull = pulls.of(c) if len(parents) == 1 else None
        if pull is not None:
            messages += [str(one.get("commit", {}).get("message", "")) for one in pulls.commits(int(pull["number"]))]
            button = _BUTTON.search(str(pull.get("body") or ""))
            if str(pull.get("title", "")).startswith('Revert "') and button and button.group(1) == repo.full:
                reverted = pulls.number(int(button.group(2)))
                if reverted is not None and reverted.get("merge_commit_sha"):
                    targets.add(str(reverted["merge_commit_sha"]))
        for text in messages:
            for named in _REVERTS.findall(text):
                sha = line.resolve(named)
                if sha is not None:
                    targets.add(sha)
        targets = {r for r in targets if r != c and line.ancestor(r, parents[0])}
        if not targets:
            continue
        at = times.commit(c)
        if at < START:
            continue
        minors = sorted((m for m in (line.minor_of(r) for r in targets) if m), key=number)
        found.append(Signal("revert", repo.name, minors[0] if minors else "", at, frozenset({c, *targets}), 1, f"revert:{c}"))
    return found


def patches(repo: Repo, line: Line, times, logged: dict[str, str], planned: set[str]) -> list[Signal]:
    found = []
    for _, name, commit in line.versions():
        version = name[1:]
        row = logged.get(version)
        if not ((row is not None and not row.lower().startswith("planned")) or version not in planned):
            continue
        before = line.before(name)
        if all(pinned(f) for f in line.files(before[1] if before else None, commit)):
            continue
        at = times.tag(name, commit)
        if at is not None and at < START:
            continue
        span = f"{before[1]}..{commit}" if before else commit
        commits = frozenset(line._git("rev-list", span).split())
        found.append(Signal("patch", repo.name, version, at, commits, 1, f"patch:{name}"))
    return found


def _merges(repo: Repo, line: Line, it: Iteration, pulls: Pulls) -> list[tuple[str, int]]:
    """The merges of an iteration's branches on the line, in line order, each with its pull
    request, leaving out a patch of a version of the row tagged on the line before it."""
    versions = list(it.versions.get(repo.name, ()))
    merges = []
    for p in pulls.merged:
        branch = _BRANCH.match(str((p.get("head") or {}).get("ref", "")))
        sha = str(p.get("merge_commit_sha") or "")
        if branch is None or (int(branch[1]), int(branch[2])) != (it.phase, it.number) or branch[3] == "design" or sha not in line.index:
            continue
        patch = _PATCH.match(branch[3])
        if patch is not None and patch[1] in versions:
            tagged = line.tag(f"v{patch[1]}")
            if tagged is not None and line.parents[sha] and line.ancestor(tagged, line.parents[sha][0]):
                continue
        merges.append((sha, int(p["number"])))
    merges.sort(key=lambda m: line.index[m[0]])
    return merges


def minors_of(repo: Repo, line: Line, order: list[Iteration], pulls: Pulls) -> list[Minor]:
    found = []
    for it in order:
        versions = list(it.versions.get(repo.name, ()))
        if not versions:
            continue
        merges = _merges(repo, line, it, pulls)
        after: str | None = None
        for n, version in enumerate(versions):
            if n > 0 and after is None:
                break
            first = next((m for m in merges if after is None or not line.ancestor(m[0], after)), None)
            tag = f"v{version}" if line.tag(f"v{version}") is not None else None
            if first is not None:
                found.append(Minor(version, first[0], tag, first[1]))
            after = line.tag(tag) if tag else None
    return found


def quiet(repo: Repo, line: Line, times, minors: list[Minor], pulls: Pulls) -> list[Signal]:
    """A later commit on the source the minor's pull request touched, whatever its branch: no
    branch is exempt."""
    found = []
    for m in minors:
        touched = {f for f in pulls.files(m.number) if source(f)}
        end = line.tag(m.tag) if m.tag else line.commits[-1]
        for c in line.commits[line.index[m.merge] + 1:]:
            if not line.ancestor(c, end):
                break
            if touched & {f for f in line.changed(c) if source(f)}:
                at = times.commit(c)
                if at >= START:
                    found.append(Signal("quiet-fix", repo.name, m.version, at, frozenset({c}), 2, f"quiet-fix:{c}"))
    return found


def failed(repo: Repo, line: Line, all_runs: list[dict], api) -> list[Signal]:
    """The verdict of each line commit is its first run that was not cancelled or skipped, as its
    first attempt ended; a run not completed is no verdict yet."""
    first: dict[str, dict] = {}
    for r in sorted(all_runs, key=lambda r: int(r.get("run_number") or 0)):
        sha = str(r.get("head_sha"))
        if r.get("path") != _CANDIDATE or r.get("conclusion") in ("cancelled", "skipped"):
            continue
        if sha in line.index and sha not in first:
            first[sha] = r
    found = []
    for sha, r in first.items():
        if r.get("status") != "completed":
            continue
        if int(r.get("run_attempt") or 1) > 1:
            r = _get(api, f"repos/{repo.full}/actions/runs/{r.get('id')}/attempts/1")
            if not isinstance(r, dict):
                raise ValueError(f"the first attempt of run {sha[:8]} cannot be read")
        at = str(r.get("created_at"))
        if r.get("conclusion") in _FAILED and at >= START:
            found.append(Signal("failed-gate", repo.name, line.minor_of(sha), at, frozenset({sha}), 1, f"failed-gate:{r.get('id')}"))
    return found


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


# -- the documents --------------------------------------------------------------------------------

def logged_of(text: str, name: str) -> dict[str, str]:
    """What the patch log says found each version of that repository."""
    found = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.startswith("|") else []
        if len(cells) > 3 and number(cells[0].strip("`")) is not None and cells[1].strip("`") == name:
            found[cells[0].strip("`")] = cells[3].replace("`", "").strip()
    return found


def planned_of(order: list[Iteration], name: str) -> set[str]:
    return {v for it in order for v in it.versions.get(name, ())}
