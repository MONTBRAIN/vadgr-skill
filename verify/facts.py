"""What GitHub says that the comparison needs: the releases and tags of each repository, its merged
pull requests, the status checks a branch requires and the check runs of a head.

Every question is fixed before an answer is read: `wanted` names each path from the repository
names, the branch and the head alone, so the fetch job asks them without reading a file of either
tree. `Facts` reads the answers through an `oracle.answers.Answers`, which the compute job makes a
`Stored` of the file the fetch job wrote."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from oracle.answers import PAGE, PAGES, body

_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_PULLS = "pulls?state=closed&sort=created&direction=desc&"


class Beyond(Exception):
    """A question that the part of a list read up to page 20 cannot decide."""

    def __init__(self) -> None:
        super().__init__(f"beyond the {PAGES} pages read")


@dataclass(frozen=True)
class Answer:
    status: int
    body: Any
    said: str


class Stored:
    """An `oracle.answers.Answers` that answers only the paths it was given, as
    `{path: {"status": int, "body": value}}`; any other question raises ValueError."""

    def __init__(self, answers: dict) -> None:
        self._answers = answers

    def get(self, path: str) -> Answer:
        if path not in self._answers:
            raise ValueError(f"{path} was not fetched")
        stored = self._answers[path]
        if not isinstance(stored, dict) or type(stored.get("status")) is not int:
            raise ValueError(f"the stored answer to {path} cannot be read")
        return Answer(stored["status"], stored.get("body"), f"GitHub answered {stored['status']}")

    def git(self, repo: str, *args: str):
        raise ValueError("no git answer is stored")


def wanted(repositories: dict, repo: str, branch: str, sha: str, docs: bool) -> list[tuple[str, str | None]]:
    """Each path the comparison of one pull request may ask, with how its rows are read: None for one
    answer, "cut" for a list read up to page 20, "check_runs" for that field of an object."""
    out: list[tuple[str, str | None]] = []
    if docs:
        for full in repositories.values():
            out += [(f"repos/{full}/releases?", "cut"), (f"repos/{full}/tags?", "cut"), (f"repos/{full}/{_PULLS}", "cut")]
    own = repositories[repo]
    return out + [(f"repos/{own}/rules/branches/{branch}", None), (f"repos/{own}/commits/{sha}/check-runs?", "check_runs")]


class Facts:
    def __init__(self, answers, repositories: dict) -> None:
        self.answers, self.repositories = answers, repositories
        self.stopped: set[str] = set()      # each list that was read to page 20 and stopped there
        self._lists: dict[str, list[dict]] = {}

    def _cut(self, path: str) -> list[dict]:
        if path not in self._lists:
            rows: list[dict] = []
            for page in range(1, PAGES + 1):
                some = body(self.answers, f"{path}per_page={PAGE}&page={page}")
                if not isinstance(some, list) or not all(isinstance(r, dict) for r in some):
                    raise ValueError(f"{path} cannot be read")
                rows += some
                if len(some) < PAGE:
                    break
            else:
                self.stopped.add(path)
            self._lists[path] = rows
        return self._lists[path]

    def _releases(self, repo: str) -> tuple[list[str], bool, set[str], bool]:
        """The versions of the releases that are neither drafts nor prereleases, newest first, and
        the names of the tags, each with whether its list stopped at page 20."""
        full = self.repositories[repo]
        rows, tags = self._cut(f"repos/{full}/releases?"), self._cut(f"repos/{full}/tags?")
        versions = [m for r in rows if not r.get("draft") and not r.get("prerelease")
                    and isinstance(r.get("tag_name"), str) and (m := _VERSION.fullmatch(r["tag_name"]))]
        ordered = [m.group(0)[1:] for m in sorted(versions, key=lambda m: tuple(map(int, m.groups())), reverse=True)]
        return (ordered, f"repos/{full}/releases?" in self.stopped,
                {t.get("name") for t in tags}, f"repos/{full}/tags?" in self.stopped)

    def released(self, repo: str, version: str) -> bool:
        versions, releases_cut, tags, tags_cut = self._releases(repo)
        if version in versions:
            if f"v{version}" in tags:
                return True
            if tags_cut:
                raise Beyond()
            return False
        if releases_cut:
            raise Beyond()
        return False

    def newest(self, repo: str) -> str | None:
        versions, releases_cut, tags, tags_cut = self._releases(repo)
        if releases_cut:
            raise Beyond()
        for version in versions:
            if f"v{version}" in tags:
                return version
            if tags_cut:
                raise Beyond()
        return None

    def merged(self, full: str, number: int) -> bool:
        path = f"repos/{full}/{_PULLS}"
        rows = self._cut(path)
        for row in rows:
            if row.get("number") == number:
                return row.get("merged_at") is not None
        if path in self.stopped and number < min(r.get("number", 0) for r in rows):
            raise Beyond()
        return False

    def required(self, repo: str, branch: str) -> list[tuple[str, int | None]]:
        rules = body(self.answers, f"repos/{self.repositories[repo]}/rules/branches/{branch}")
        if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
            raise ValueError("the rules of the branch cannot be read")
        found = set()
        for rule in (r for r in rules if r.get("type") == "required_status_checks"):
            checks = (rule.get("parameters") or {}).get("required_status_checks")
            if not isinstance(checks, list) or not all(isinstance(c, dict) and isinstance(c.get("context"), str) for c in checks):
                raise ValueError("the required status checks cannot be read")
            found |= {(c["context"], c.get("integration_id")) for c in checks}
        return sorted(found, key=lambda c: (c[0], c[1] is not None, c[1] or 0))

    def ran(self, repo: str, sha: str) -> set[tuple[str, int | None]]:
        path = f"repos/{self.repositories[repo]}/commits/{sha}/check-runs?"
        runs: list[dict] = []
        for page in range(1, PAGES + 1):
            some = body(self.answers, f"{path}per_page={PAGE}&page={page}")
            rows = some.get("check_runs") if isinstance(some, dict) else None
            if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("name"), str) for r in rows):
                raise ValueError(f"{path} cannot be read")
            runs += rows
            if len(rows) < PAGE:
                return {(r["name"], (r.get("app") or {}).get("id")) for r in runs}
        raise ValueError(f"{path} has more than {PAGES} pages")
