"""A transport stand-in for the API module that answers the REST paths of the fetch job from local
clones the test builds: `commits`, `git/commits`, `git/trees`, `git/blobs`, `git/ref`, `tags` and the
repository itself from git, and pull requests, releases, runs, reviews and check runs from a
fixture. It is an HTTPS handler, given to `verify.api` through its `transport` seam, and also a
`get(path, accept, most)` of its own for a test that holds no API module."""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import re
import subprocess
import tempfile
import urllib.request
import urllib.response
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from verify.record import ACCEPTS

JSON, RAW = ACCEPTS["json"], ACCEPTS["raw"]
_FULL = r"(?P<full>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
_ID = r"(?P<id>[0-9a-f]{40})"
_PAGE = r"per_page=(?P<per>[0-9]+)&page=(?P<page>[0-9]+)"
_ROUTES = [
    ("repo", re.compile(rf"repos/{_FULL}")),
    ("ref", re.compile(rf"repos/{_FULL}/git/ref/heads/(?P<branch>.+)")),
    ("commit", re.compile(rf"repos/{_FULL}/git/commits/{_ID}")),
    ("tree", re.compile(rf"repos/{_FULL}/git/trees/{_ID}\?recursive=1")),
    ("blob", re.compile(rf"repos/{_FULL}/git/blobs/{_ID}")),
    ("commits", re.compile(rf"repos/{_FULL}/commits\?sha={_ID}&{_PAGE}")),
    ("tags", re.compile(rf"repos/{_FULL}/tags\?{_PAGE}")),
    ("release", re.compile(rf"repos/{_FULL}/releases/tags/(?P<tag>[^/?]+)")),
]
_LIST = re.compile(rf"(?P<prefix>.*[?&]){_PAGE}")


@dataclass(frozen=True)
class Answer:
    status: int | None
    body: Any
    said: str


def utc(epoch: str) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHubFromGit(urllib.request.HTTPSHandler):
    """`repos` maps each repository's owner/name to its clone and default branch. `lists` maps a
    list's path up to `per_page=` to its rows, `runs` and `checks` to the rows of a list GitHub
    gives as an object, and `fixture` maps any other path to a body, or to (status, body)."""

    def __init__(self, repos: dict[str, tuple[Path, str]]):
        super().__init__()
        self.repos = {full: (Path(path), branch) for full, (path, branch) in repos.items()}
        self.lists: dict[str, list] = {}
        self.runs: dict[str, list] = {}
        self.checks: dict[str, list] = {}
        self.fixture: dict[str, Any] = {}
        self.faults: dict[str, list] = {}        # path -> answers given first: (status, body) or an exception
        self.raw: dict[str, bytes] = {}          # path -> a raw body given in place of git's
        self.truncated: set[str] = set()         # tree ids GitHub marks truncated
        self.rewrite: Callable[[str, Any], Any] | None = None    # what a test changes in each JSON body
        self.asked: list[str] = []
        self._kept: dict[tuple[str, str], tuple[int, bytes]] = {}

    # -- git ------------------------------------------------------------------------------------

    def _git(self, full: str, *args: str, binary: bool = False):
        out = subprocess.run(["git", "-C", str(self.repos[full][0]), *args], capture_output=True, timeout=600)
        if out.returncode != 0:
            return None
        return out.stdout if binary else out.stdout.decode("utf-8", "surrogateescape")

    def _kind(self, full: str, sha: str) -> str | None:
        got = self._git(full, "cat-file", "-t", sha)
        return got.strip() if got else None

    def _commit(self, full: str, sha: str) -> dict:
        raw = self._git(full, "log", "-1", "--format=%T%x1f%P%x1f%ct%x1f%B", sha)
        tree, parents, when, message = raw.split("\x1f", 3)
        return {"sha": sha, "tree": {"sha": tree}, "parents": [{"sha": p} for p in parents.split()],
                "message": message.rstrip("\n"), "committer": {"date": utc(when)}}

    def _tree(self, full: str, sha: str) -> dict:
        out = self._git(full, "ls-tree", "-r", "-t", "-l", "-z", sha)
        entries = []
        for row in filter(None, out.split("\0")):
            meta, _, path = row.partition("\t")
            mode, kind, obj, size = meta.split()
            entry = {"path": path, "mode": mode, "type": kind, "sha": obj}
            if kind == "blob":
                entry["size"] = int(size)
            entries.append(entry)
        return {"sha": sha, "tree": entries, "truncated": sha in self.truncated}

    def _history(self, full: str, sha: str) -> list:
        out = self._git(full, "log", "--format=%H%x1f%T%x1f%P%x1f%ct%x1f%B%x1e", sha)
        rows = []
        for one in filter(None, (r.lstrip("\n") for r in out.split("\x1e"))):
            commit, tree, parents, when, message = one.split("\x1f", 4)
            rows.append({"sha": commit, "parents": [{"sha": p} for p in parents.split()],
                         "commit": {"message": message.rstrip("\n"), "committer": {"date": utc(when)},
                                    "tree": {"sha": tree}}})
        return rows

    def _tags(self, full: str) -> list:
        out = self._git(full, "for-each-ref", "--format=%(refname:strip=2)%00%(objectname)%00%(*objectname)",
                        "refs/tags/")
        rows = []
        for row in filter(None, out.splitlines()):
            name, obj, peeled = row.split("\0")
            rows.append({"name": name, "commit": {"sha": peeled or obj}})
        return sorted(rows, key=lambda r: r["name"], reverse=True)

    # -- the answers ----------------------------------------------------------------------------

    def page(self, rows: list, per: str, page: str) -> list:
        n, size = int(page), int(per)
        return rows[(n - 1) * size:n * size]

    def _release(self, full: str, tag: str) -> tuple[int, Any]:
        rows = self.lists.get(f"repos/{full}/releases?", [])
        found = next((r for r in rows if r.get("tag_name") == tag and r.get("draft") is False), None)
        return (200, found) if found is not None else (404, {"message": "Not Found"})

    def _routed(self, path: str, accept: str) -> tuple[int, Any] | None:
        for name, pattern in _ROUTES:
            m = pattern.fullmatch(path)
            if m is None or m["full"] not in self.repos:
                continue
            full = m["full"]
            if name == "repo":
                return 200, {"full_name": full, "default_branch": self.repos[full][1], "private": False}
            if name == "ref":
                sha = self._git(full, "rev-parse", "--verify", "--quiet", f"refs/heads/{m['branch']}")
                if not sha:
                    return 404, {"message": "Not Found"}
                return 200, {"ref": f"refs/heads/{m['branch']}", "object": {"type": "commit", "sha": sha.strip()}}
            if name == "release":
                return self._release(full, m["tag"])
            if name == "commits":
                if self._kind(full, m["id"]) != "commit":
                    return 404, {"message": "Not Found"}
                return 200, self.page(self._history(full, m["id"]), m["per"], m["page"])
            if name == "tags" and f"repos/{full}/tags?" not in self.lists:
                return 200, self.page(self._tags(full), m["per"], m["page"])
            if name in ("commit", "tree", "blob"):
                key = (path, accept)
                if key not in self._kept:
                    self._kept[key] = self._object(name, full, m["id"], accept)
                return self._kept[key]
        return None

    def _object(self, name: str, full: str, sha: str, accept: str) -> tuple[int, Any]:
        kind = self._kind(full, sha)
        if name == "commit":
            return (200, self._commit(full, sha)) if kind == "commit" else (404, {"message": "Not Found"})
        if name == "tree":
            return (200, self._tree(full, sha)) if kind in ("tree", "commit") else (404, {"message": "Not Found"})
        if kind != "blob":
            return 404, {"message": "Not Found"}
        data = self._git(full, "cat-file", "blob", sha, binary=True)
        if accept == RAW:
            return 200, data
        return 200, {"sha": sha, "size": len(data), "encoding": "base64", "content": base64.b64encode(data).decode()}

    def answer(self, path: str, accept: str = JSON) -> tuple[int | None, Any]:
        """The status and the body, JSON as a value and a raw body as bytes; None for no answer."""
        self.asked.append(path)
        queue = self.faults.get(path)
        if queue:
            given = queue.pop(0)
            if isinstance(given, BaseException):
                raise given
            return given
        if path in self.raw and accept == RAW:
            return 200, self.raw[path]
        found = self._routed(path, accept)
        if found is None:
            if path in self.fixture:
                given = self.fixture[path]
                found = given if isinstance(given, tuple) else (200, given)
            elif (m := _LIST.fullmatch(path)) and m["prefix"] in self.lists:
                found = 200, self.page(self.lists[m["prefix"]], m["per"], m["page"])
            elif m and m["prefix"] in self.runs:
                rows = self.runs[m["prefix"]]
                found = 200, {"total_count": len(rows), "workflow_runs": self.page(rows, m["per"], m["page"])}
            elif m and m["prefix"] in self.checks:
                rows = self.checks[m["prefix"]]
                found = 200, {"total_count": len(rows), "check_runs": self.page(rows, m["per"], m["page"])}
            else:
                found = self._empty(path, m)
        status, body = found
        if self.rewrite is not None and not isinstance(body, bytes):
            body = self.rewrite(path, json.loads(json.dumps(body)))
        return status, body

    def _empty(self, path: str, listed) -> tuple[int, Any]:
        """What GitHub gives for a list of a known repository that holds nothing: an empty list, an
        empty list of artifacts, runs or check runs, and no pull request of a commit it has."""
        full = next((f for f in self.repos if path.startswith(f"repos/{f}/")), None)
        if full is None:
            return 404, {"message": "Not Found"}
        pulls = re.fullmatch(rf"repos/{re.escape(full)}/commits/{_ID}/pulls", path)
        if pulls is not None:
            return (200, []) if self._kind(full, pulls["id"]) == "commit" else (422, {"message": "No commit"})
        if listed is None:
            return 404, {"message": "Not Found"}
        if "/artifacts?" in path:
            return 200, {"total_count": 0, "artifacts": []}
        if "/actions/" in path:
            return 200, {"total_count": 0, "workflow_runs": []}
        if "/check-runs?" in path:
            return 200, {"total_count": 0, "check_runs": []}
        return 200, []

    # -- the two seams --------------------------------------------------------------------------

    def https_open(self, req):
        path = req.full_url.removeprefix("https://api.github.com/")
        status, body = self.answer(path, req.get_header("Accept"))
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        response = urllib.response.addinfourl(io.BytesIO(data), http.client.HTTPMessage(), req.full_url, status)
        response.msg = "stand-in"
        return response

    def __call__(self, path: str, accept: str = JSON, most: int = 10 * 2**20) -> Answer:
        """`verify.api.get` without the API module: the same answer, the body over `most` failing."""
        try:
            status, body = self.answer(path, accept)
        except OSError as exc:
            return Answer(None, None, f"no answer ({type(exc).__name__})")
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        if len(data) > most:
            raise ValueError(f"GET {path}: the body is over {most} bytes")
        return Answer(status, data if accept != JSON else body, f"GitHub answered {status}")

    def get(self, path: str) -> Answer:
        """An answer as the host's API gives it, for the oracle over git in the clone."""
        return self(path)


def git_run(clone: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, check=True, text=True,
                          encoding="utf-8", errors="surrogateescape").stdout


_PEOPLE = {"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@vadgr.invalid",
           "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@vadgr.invalid"}


class Clone:
    """A repository built with git's plumbing, so a test can give any entry: a file, an executable,
    a link or a submodule, at the committer time it names. `files` is the tree of the next commit:
    a path to bytes or text, or to (mode, bytes or text) with a link's target as its text, or to
    ("160000", commit id) for a submodule."""

    def __init__(self, path: Path, branch: str = "main"):
        self.path, self.branch = Path(path), branch
        subprocess.run(["git", "init", "-q", "-b", branch, str(self.path)], check=True, capture_output=True)
        self.files: dict[str, Any] = {}

    def run(self, *args: str, given: bytes | None = None, env: dict | None = None) -> str:
        out = subprocess.run(["git", "-C", str(self.path), *args], input=given, capture_output=True, check=True,
                             env={**os.environ, **_PEOPLE, **(env or {})})
        return out.stdout.decode("utf-8", "surrogateescape").strip()

    def blob(self, data: bytes | str) -> str:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        return self.run("hash-object", "-w", "--no-filters", "--stdin", given=raw)

    def blobs(self, values: list) -> list[str]:
        """Each value written as a blob by one git process, so a tree of a thousand files is quick."""
        if not values:
            return []
        folder = Path(tempfile.mkdtemp())
        try:
            names = []
            for n, data in enumerate(values):
                name = folder / str(n)
                name.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
                names.append(str(name))
            out = self.run("hash-object", "-w", "--no-filters", "--stdin-paths", given="\n".join(names).encode("utf-8"))
            return out.split()
        finally:
            for name in folder.iterdir():
                os.remove(name)
            os.rmdir(folder)

    def tree(self, files: dict) -> str:
        entries = []
        for path, value in sorted(files.items()):
            mode, data = value if isinstance(value, tuple) else ("100644", value)
            entries.append((path, mode, data))
        shas = iter(self.blobs([data for _, mode, data in entries if mode != "160000"]))
        rows = [f"{mode} {data if mode == '160000' else next(shas)}\t{path}\n" for path, mode, data in entries]
        index = Path(tempfile.mkdtemp()) / "index"
        try:
            self.run("update-index", "--add", "--index-info", given="".join(rows).encode("utf-8"),
                     env={"GIT_INDEX_FILE": str(index)})
            return self.run("write-tree", env={"GIT_INDEX_FILE": str(index)})
        finally:
            if index.exists():
                os.remove(index)
            os.rmdir(index.parent)

    def commit(self, changes: dict | None = None, message: str = "change", when: str = "2026-12-06T00:00:00Z",
               parents: list[str] | None = None, branch: str | None = None) -> str:
        """A commit of the tree with `changes` (None removes a path) on a branch, the current one
        unless named; its parents are the branch's tip unless given."""
        for path, value in (changes or {}).items():
            if value is None:
                self.files.pop(path, None)
            else:
                self.files[path] = value
        branch = branch or self.branch
        if parents is None:
            tip = subprocess.run(["git", "-C", str(self.path), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                                 capture_output=True, text=True).stdout.strip()
            parents = [tip] if tip else []
        args = ["commit-tree", self.tree(self.files)]
        for parent in parents:
            args += ["-p", parent]
        sha = self.run(*args, "-F", "-", given=message.encode("utf-8"),
                       env={"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
        self.run("update-ref", f"refs/heads/{branch}", sha)
        return sha

    def tag(self, name: str, commit: str, annotated: bool = False) -> None:
        if annotated:
            self.run("tag", "-a", name, commit, "-m", f"release {name}")
        else:
            self.run("tag", name, commit)

    def tip(self, branch: str | None = None) -> str:
        return self.run("rev-parse", f"refs/heads/{branch or self.branch}")
