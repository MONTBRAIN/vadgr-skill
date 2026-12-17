"""The signals of the oracle: whether the system shipped a defect, read from git's and GitHub's
answers, never from what it says of itself. The one signal that lives on the ledger, the
regression, is the host's."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from oracle.answers import PAGE, PAGES, Answers, body, listed
from oracle.paths import pinned, source
from oracle.plans import RULING, Iteration, patch_named

START = RULING
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_N = r"(0|[1-9][0-9]*)"
_VERSION = re.compile(rf"\Av{_N}\.{_N}\.{_N}\Z")       # the tags that the job's own requests ask about
_NUMBER = re.compile(r"\A(\d+)\.(\d+)\.(\d+)\Z")
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})\b")
_BUTTON = re.compile(r"Reverts ([\w.-]+/[\w.-]+)#(\d+)\b")
_BRANCH = re.compile(r"\Avadgr/([0-9]+)\.([0-9]+)/(.+)\Z")
_CANDIDATE = ".github/workflows/candidate.yml"
_FAILED = ("failure", "timed_out", "startup_failure")
# GitHub dates a commit of the line by its merge, at most a day after the committer date, so a
# commit dated a day before the start or earlier never counts.
_SLACK_S = 86400

@dataclass(frozen=True)
class Repo:
    name: str          # the column of the plan, `vadgr`
    full: str          # `MONTBRAIN/vadgr`
    head: str          # the ref of the upstream's default branch in the product's history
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
    newest: str = ""        # a revert's: the newest version tag that shipped what it reverts without it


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


class Line:
    """The first-parent commits of the default branch, oldest first, and what git says of them."""

    def __init__(self, repo: Repo, answers: Answers):
        self.repo, self.answers = repo, answers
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

    def _git(self, *args: str) -> str:
        """Git's output; any exit but 0 is no answer."""
        run = self.answers.git(self.repo.name, *args)
        if run.code != 0:
            raise ValueError(f"git {' '.join(args)}: {run.err.strip() or f'exit {run.code}'}")
        return run.out

    def since(self, start: str) -> list[str]:
        """The line commits whose time can be from the start on."""
        floor = datetime.fromtimestamp(_seconds(start) - _SLACK_S, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [sha for sha in self.commits if self.bounded[sha] >= floor]

    def _answer(self, *args: str) -> bool:
        """Exit 0 is yes and 1 is no; anything else is git failing, which is no answer."""
        run = self.answers.git(self.repo.name, *args)
        if run.code not in (0, 1):
            raise ValueError(f"git {' '.join(args)}: {run.err.strip() or f'exit {run.code}'}")
        return run.code == 0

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

    def has(self, path: str) -> bool:
        """Whether the tip of the default branch has that file."""
        return bool(self._git("ls-tree", "--name-only", self.repo.head, "--", path).strip())

    def minor_of(self, sha: str) -> str:
        """The lowest version tag that contains the commit, or "" when none does."""
        return next((name[1:] for _, name, commit in self.versions() if self.ancestor(sha, commit)), "")

    def shipped(self, sha: str, fix: str) -> str:
        """The newest version tag that contains the commit and not its fix, or "" when none does."""
        return next((name[1:] for _, name, commit in reversed(self.versions())
                     if self.ancestor(sha, commit) and not self.ancestor(fix, commit)), "")

    def before(self, name: str) -> tuple[str, str] | None:
        """The version tag before a tag: the highest lower version whose commit is its ancestor."""
        mine = next((n, c) for n, t, c in self.versions() if t == name)
        lower = [(n, t, c) for n, t, c in self.versions() if n < mine[0] and self.ancestor(c, mine[1])]
        return (lower[-1][1], lower[-1][2]) if lower else None


class Times:
    """GitHub's clock, the one seam to it: every time a signal carries comes from here."""

    def __init__(self, answers: Answers, repo: Repo, line: Line):
        self.answers, self.repo, self.line = answers, repo, line
        self._merged: dict[str, list[str]] = {}

    def _merges(self, sha: str) -> list[str]:
        """The merge times of the merged pull requests that contain it, asked once in a reading: a
        pull request merged while it reads counts at the next reading."""
        if sha not in self._merged:
            rows = body(self.answers, f"repos/{self.repo.full}/commits/{sha}/pulls")
            if not isinstance(rows, list):
                raise ValueError(f"the pull requests of {sha[:8]} cannot be read")
            self._merged[sha] = sorted(str(p["merged_at"]) for p in rows if _merged_into(p, self.repo.base))
        return self._merged[sha]

    def commit(self, sha: str) -> str:
        merged = self._merges(sha)
        if merged:
            return merged[0]
        return self.line.bounded.get(sha) or self.line.committed(sha)

    def tag(self, tag: str, commit: str) -> str | None:
        found = []
        release = body(self.answers, f"repos/{self.repo.full}/releases/tags/{tag}", missing=True)
        if isinstance(release, dict) and isinstance(release.get("published_at"), str):
            found.append(release["published_at"])
        found += [str(r.get("created_at")) for r in runs(self.answers, self.repo.full, branch=tag)
                  if r.get("event") == "push" and r.get("head_sha") == commit
                  and isinstance(r.get("head_repository"), dict) and r["head_repository"].get("full_name") == self.repo.full]
        floor = self.commit(commit)
        if found:
            return max(min(found), floor)
        return None if self._merges(commit) else floor


def _merged_into(pull: Any, base: str) -> bool:
    return (isinstance(pull, dict) and bool(pull.get("merged_at")) and isinstance(pull.get("base"), dict)
            and pull["base"].get("ref") == base)


_PAGES_OF_A_PULL = re.compile(r"\Arepos/(?P<full>[^/]+/[^/]+)/pulls/\d+/(?:commits|files)\?per_page=\d+&page=\d+\Z")
_PULLS_OF_A_COMMIT = re.compile(r"\Arepos/(?P<full>[^/]+/[^/]+)/commits/[0-9a-f]{40}/pulls\Z")


def kept(repo: Repo, path: str, answer: Any) -> bool:
    """Whether an answer of that repository never changes once given: a page of the commits or the
    files of a pull request whose body is a list of objects, which the rules ask only of merged ones,
    and the pull requests of a commit once one of them is merged into the default branch. A body that
    cannot be read is asked again."""
    if answer.status != 200:
        return False
    pages, pulls = _PAGES_OF_A_PULL.match(path), _PULLS_OF_A_COMMIT.match(path)
    if pages is not None:
        return (pages["full"] == repo.full and isinstance(answer.body, list)
                and all(isinstance(r, dict) for r in answer.body))
    return (pulls is not None and pulls["full"] == repo.full and isinstance(answer.body, list)
            and any(_merged_into(p, repo.base) for p in answer.body))


def _updated(answers: Answers, path: str) -> list[dict]:
    """Pull requests by their last update, newest first, every page down to one that ends before
    the start: a pull request merged from the start on was updated from then on."""
    return listed(answers, path, until=START, by="updated_at")


class Pulls:
    """The repository's pull requests merged into the default branch from the start, and their
    commits and files, each asked once in a reading."""

    def __init__(self, answers: Answers, repo: Repo):
        self.answers, self.repo = answers, repo
        rows = _updated(answers, f"repos/{repo.full}/pulls?state=closed&base={repo.base}&sort=updated&direction=desc&")
        self.merged = [p for p in rows if isinstance(p.get("merged_at"), str) and p["merged_at"] >= START]
        self._commits: dict[int, list[dict]] = {}
        self._files: dict[int, list[str]] = {}

    def commits(self, number_: int) -> list[dict]:
        if number_ not in self._commits:
            self._commits[number_] = listed(self.answers, f"repos/{self.repo.full}/pulls/{number_}/commits?")
        return self._commits[number_]

    def files(self, number_: int) -> list[str]:
        """Every path the pull request changed, both names of a rename, whatever its merge method
        kept on the line."""
        if number_ not in self._files:
            rows = listed(self.answers, f"repos/{self.repo.full}/pulls/{number_}/files?")
            self._files[number_] = [str(f[k]) for f in rows for k in ("filename", "previous_filename")
                                    if isinstance(f.get(k), str)]
        return self._files[number_]

    def of(self, sha: str) -> dict | None:
        return next((p for p in self.merged if p.get("merge_commit_sha") == sha), None)

    def number(self, n: int) -> dict | None:
        return next((p for p in self.merged if p.get("number") == n), None)


def runs(answers: Answers, full: str, *, branch: str | None = None, workflow: str | None = None,
         head_sha: str | None = None) -> list[dict]:
    """The runs of a repository, by tag or branch, on one head commit, or of one workflow, every
    page, with the total GitHub gives checked."""
    path = (f"repos/{full}/actions/workflows/{workflow}/runs?created=%3E%3D{START[:10]}&" if workflow
            else f"repos/{full}/actions/runs?head_sha={head_sha}&" if head_sha
            else f"repos/{full}/actions/runs?branch={branch}&")
    rows: list[dict] = []
    for page in range(1, PAGES + 1):
        given = body(answers, f"{path}per_page={PAGE}&page={page}")
        some = given.get("workflow_runs") if isinstance(given, dict) else None
        total = given.get("total_count") if isinstance(given, dict) else None
        if not isinstance(some, list) or type(total) is not int:
            raise ValueError(f"{path} cannot be read")
        rows += [r for r in some if isinstance(r, dict)]
        if len(rows) >= total or len(some) < PAGE:
            if len(rows) != total:
                raise ValueError(f"{path} lists {len(rows)} of {total}")
            return rows
    raise ValueError(f"{path} has more than {PAGES} pages")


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
        # One for each reverted commit: one commit that reverts two weighs what two reverts weigh.
        for r in sorted(targets):
            source = f"revert:{c}" if len(targets) == 1 else f"revert:{c}:{r}"
            found.append(Signal("revert", repo.name, line.minor_of(r), at, frozenset({c, r}), 1, source, line.shipped(r, c)))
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


def _merges(repo: Repo, line: Line, it: Iteration, pulls: Pulls, planned: set[str]) -> list[tuple[str, int]]:
    """The merges of an iteration's branches on the line, in line order, each with its pull
    request, leaving out a patch of this repository: its version is one that no row names."""
    merges = []
    for p in pulls.merged:
        branch = _BRANCH.match(str((p.get("head") or {}).get("ref", "")))
        sha = str(p.get("merge_commit_sha") or "")
        if branch is None or (int(branch[1]), int(branch[2])) != (it.phase, it.number) or branch[3] == "design" or sha not in line.index:
            continue
        patch = patch_named(branch[3])
        if patch is not None and patch[0] == repo.name and patch[1] not in planned:
            continue
        merges.append((sha, int(p["number"])))
    merges.sort(key=lambda m: line.index[m[0]])
    return merges


def minors_of(repo: Repo, line: Line, order: list[Iteration], pulls: Pulls) -> list[Minor]:
    found, planned = [], planned_of(order, repo.name)
    for it in order:
        versions = list(it.versions.get(repo.name, ()))
        if not versions:
            continue
        merges = _merges(repo, line, it, pulls, planned)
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


def failed(repo: Repo, line: Line, all_runs: list[dict], answers: Answers) -> list[Signal]:
    """The verdict of each line commit, on each architecture, is its first run that was not cancelled or
    skipped, as its first attempt ended; a run not completed is no verdict yet. A run's title says its
    architecture."""
    first: dict[tuple[str, str], dict] = {}
    for r in sorted(all_runs, key=lambda r: int(r.get("run_number") or 0)):
        sha = str(r.get("head_sha"))
        if r.get("path") != _CANDIDATE or r.get("conclusion") in ("cancelled", "skipped"):
            continue
        if sha in line.index:
            first.setdefault((sha, str(r.get("display_title"))), r)
    found = []
    for (sha, _), r in first.items():
        if r.get("status") != "completed":
            continue
        if int(r.get("run_attempt") or 1) > 1:
            r = body(answers, f"repos/{repo.full}/actions/runs/{r.get('id')}/attempts/1")
            if not isinstance(r, dict):
                raise ValueError(f"the first attempt of run {sha[:8]} cannot be read")
        at = str(r.get("created_at"))
        if r.get("conclusion") in _FAILED and at >= START:
            found.append(Signal("failed-gate", repo.name, line.minor_of(sha), at, frozenset({sha}), 1, f"failed-gate:{r.get('id')}"))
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
