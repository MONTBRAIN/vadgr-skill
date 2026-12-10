"""A transport stand-in that also takes writes: `GitHubFromGit` with the merge route and a pull
request's own GET. It keeps every request, with its method, in `log`, in the order it came. A merge
is applied to the clone as GitHub would apply a squash merge, or refused, or its answer is lost,
as the test scripts it. Any other write is kept and answered 404, so a test can assert none came."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import subprocess
import urllib.response
from typing import Callable

from tests.github_from_git import GitHubFromGit

_FULL = r"(?P<full>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
_MERGE = re.compile(rf"repos/{_FULL}/pulls/(?P<number>[0-9]+)/merge")
_PULL = re.compile(rf"repos/{_FULL}/pulls/(?P<number>[0-9]+)")
MERGED_AT = "2026-12-20T00:00:00Z"
_MERGER = {"GIT_AUTHOR_NAME": "stand-in", "GIT_AUTHOR_EMAIL": "stand-in@vadgr.invalid",
           "GIT_COMMITTER_NAME": "stand-in", "GIT_COMMITTER_EMAIL": "stand-in@vadgr.invalid",
           "GIT_AUTHOR_DATE": MERGED_AT, "GIT_COMMITTER_DATE": MERGED_AT}


class Lost(OSError):
    """A request whose answer never came back."""


class GitHubWrites(GitHubFromGit):
    """`script` maps (owner/name, number) to how the next merge of that pull request goes:
    "apply" (the default), ("status", n) to answer n and change nothing, "lose before" to drop the
    request unapplied, "lose after" to apply it and drop the answer, or "garbled" to apply it and
    answer 200 with a body that is not JSON. `refuse` answers every write
    403 and applies none. `after` is called once each write is handled, so a test can move a branch
    between two writes."""

    def __init__(self, repos):
        super().__init__(repos)
        self.log: list[tuple[str, str]] = []
        self.script: dict[tuple[str, int], object] = {}
        self.refuse = False
        self.after: Callable[[str, str], None] | None = None
        self.pulls: dict[tuple[str, int], dict] = {}     # a pull request GitHub changed, as its GET gives it

    # -- what a GET of one pull request gives -------------------------------------------------------

    def _open_row(self, full: str, number: int) -> tuple[str, dict] | None:
        for key, rows in self.lists.items():
            if key.startswith(f"repos/{full}/pulls?state=open&"):
                for row in rows:
                    if row.get("number") == number:
                        return key, row
        return None

    def pull(self, full: str, number: int) -> dict | None:
        if (full, number) in self.pulls:
            return self.pulls[(full, number)]
        found = self._open_row(full, number)
        if found is None:
            return None
        return {**found[1], "state": "open", "merged": False, "merged_at": None, "merge_commit_sha": None}

    def answer(self, path: str, accept: str = "application/vnd.github+json"):
        m = _PULL.fullmatch(path)
        if m is not None and m["full"] in self.repos and path not in self.fixture and not self.faults.get(path):
            self.asked.append(path)
            body = self.pull(m["full"], int(m["number"]))
            return (200, json.loads(json.dumps(body))) if body is not None else (404, {"message": "Not Found"})
        return super().answer(path, accept)

    # -- the merge ---------------------------------------------------------------------------------

    def _as_merger(self, full: str, *args: str) -> str:
        """One git command in the clone, as the merging account; a failure fails the test."""
        out = subprocess.run(["git", "-C", str(self.repos[full][0]), *args], capture_output=True, check=True,
                             env={**os.environ, **_MERGER}, timeout=600)
        return out.stdout.decode("utf-8").strip()

    def _merge(self, full: str, number: int, sent: dict) -> tuple[int, dict]:
        how = self.script.pop((full, number), "apply")
        if how == "lose before":
            raise Lost("the request was dropped before GitHub read it")
        if isinstance(how, tuple) and how[0] == "status":
            return how[1], {"message": "refused by the stand-in"}
        pull = self.pull(full, number)
        if pull is None:
            return 404, {"message": "Not Found"}
        if pull["state"] != "open":
            return 405, {"message": "Pull Request is not mergeable"}
        if sent.get("sha") != pull["head"]["sha"]:
            return 409, {"message": "Head branch was modified. Review and try the merge again."}
        base = pull["base"]["ref"]
        tip = self._as_merger(full, "rev-parse", f"refs/heads/{base}")
        tree = self._as_merger(full, "rev-parse", f"{pull['head']['sha']}^{{tree}}")
        commit = self._as_merger(full, "commit-tree", tree, "-p", tip, "-m", f"squash #{number}")
        self._as_merger(full, "update-ref", f"refs/heads/{base}", commit, tip)
        merged = {**pull, "state": "closed", "merged": True, "merged_at": MERGED_AT, "merge_commit_sha": commit,
                  "updated_at": MERGED_AT}
        self.pulls[(full, number)] = merged
        found = self._open_row(full, number)
        if found is not None:
            self.lists[found[0]] = [r for r in self.lists[found[0]] if r.get("number") != number]
        every = self.lists.setdefault(f"repos/{full}/pulls?state=all&sort=created&direction=desc&", [])
        every[:] = [r for r in every if r.get("number") != number] + [
            {k: v for k, v in merged.items() if k not in ("merged", "merge_commit_sha")}]
        if how == "lose after":
            raise Lost("the answer was dropped after GitHub merged")
        if how == "garbled":
            return 200, b"<html>not JSON</html>"
        return 200, {"sha": commit, "merged": True, "message": "Pull Request successfully merged"}

    def https_open(self, req):
        path = req.full_url.removeprefix("https://api.github.com/")
        method = req.get_method()
        self.log.append((method, path))
        if method == "GET":
            return super().https_open(req)
        try:
            m = _MERGE.fullmatch(path)
            if self.refuse:
                status, body = 403, {"message": "the stand-in refuses every write"}
            elif method == "PUT" and m is not None and m["full"] in self.repos:
                status, body = self._merge(m["full"], int(m["number"]), json.loads(req.data or b"{}"))
            else:
                status, body = 404, {"message": "Not Found"}
        finally:
            if self.after is not None:
                self.after(method, path)
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        response = urllib.response.addinfourl(io.BytesIO(data), http.client.HTTPMessage(),
                                              req.full_url, status)
        response.msg = "stand-in"
        return response

    def writes(self) -> list[tuple[str, str]]:
        """Every request of the log that was not a GET."""
        return [(method, path) for method, path in self.log if method != "GET"]
