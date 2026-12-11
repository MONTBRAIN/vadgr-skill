"""The one way a set one job reaches GitHub, with the standard library.

Every request goes to one host over HTTPS with the default TLS context. A caller passes a path,
never a URL. No redirect is followed and no proxy is taken from the environment, since either would
carry the token to an address the job did not choose. The token is `GH_TOKEN`, read at each
request; it is never returned and never in an error, and this module starts no process.

`get` is the one read. Each write is one function with its fixed method and path, whose every field
is checked before the request, and which calls its guard, the run-attempt and tip check, first. A
job may narrow the writes the module sends with `limit`, once or more, and never widen them."""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

HOST = "api.github.com"
JSON = "application/vnd.github+json"
RAW = "application/vnd.github.raw+json"
DIFF = "application/vnd.github.diff"
MOST = 10 * 1024 * 1024          # bytes of one body
TIMEOUT_S = 60                   # of one request, well inside the job's
TITLE, SUMMARY = 1000, 65535     # characters of a check run's title and summary

_VERSION = "2022-11-28"
# Letters, digits and /_.,=&?- only, so no white space, no ':', no '#' and no '%', which could
# spell any of them.
_PATH = re.compile(r"[A-Za-z0-9/_.,=&?-]+")
# The one escape a path may hold: the candidate runs' filter, a whole parameter after the first '?'.
_CREATED = re.compile(r"created=%3E%3D[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TOKEN = re.compile(r"[A-Za-z0-9_.-]+")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
COMMIT = re.compile(r"[0-9a-f]{40}")
TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_CONCLUSIONS = ("success", "failure")
_CANDIDATE = "candidate.yml"
ARCHITECTURES = ("x64", "arm64")  # the one input a dispatch of the candidate workflow sends
_DIGITS = re.compile(r"[0-9]+")
_METHOD = re.compile(r"[A-Z]+")
# The writes a job still allows, as (method, compiled pattern) pairs; None until it calls `limit`.
_allowed: frozenset | None = None


@dataclass(frozen=True)
class Answer:
    status: int | None           # None: no answer
    body: Any                    # JSON, or bytes for a raw or diff media type
    said: str


def transport() -> urllib.request.HTTPSHandler:
    """The handler that carries a request: HTTPS with the default TLS context."""
    return urllib.request.HTTPSHandler(context=ssl.create_default_context())


class _Every(urllib.request.HTTPErrorProcessor):
    """Every status comes back as an answer, so a 3xx is never followed and a 4xx never raises."""

    def https_response(self, request, response):
        return response


def _unescaped(path: Any) -> Any:
    """The path with its one allowed parameter, when it holds a `%`, put as a parameter of no
    escape, so every other rule still reads the rest; any other `%` is left for them to refuse."""
    if type(path) is not str or "%" not in path:
        return path
    start, mark, query = path.partition("?")
    params = query.split("&") if mark else []
    if sum(1 for p in params if _CREATED.fullmatch(p)) != 1:
        return path
    return start + mark + "&".join("created=" if _CREATED.fullmatch(p) else p for p in params)


def _check_path(path: Any) -> None:
    path = _unescaped(path)
    if (type(path) is not str or not _PATH.fullmatch(path) or path.startswith("/")
            or "//" in path or ".." in path):
        raise ValueError("a path of a shape the API module does not send")


def _token() -> str:
    token = os.environ.get("GH_TOKEN", "")
    if not _TOKEN.fullmatch(token):
        raise ValueError("GH_TOKEN is not set, or holds a character no token has")
    return token


def limit(allowed: tuple) -> None:
    """From now on a request other than GET is sent only when its method and whole path match one
    (method, compiled pattern) pair of `allowed`. A later call may keep or drop pairs and never add
    one; nothing here lifts the limit once it is set."""
    if type(allowed) is not tuple or not all(
            type(pair) is tuple and len(pair) == 2 and type(pair[0]) is str and _METHOD.fullmatch(pair[0])
            and isinstance(pair[1], re.Pattern) for pair in allowed):
        raise ValueError("a list of writes that is not a tuple of (method, compiled pattern) pairs")
    global _allowed
    wanted = frozenset(allowed)
    if _allowed is not None and not wanted <= _allowed:
        raise ValueError("a limit may only narrow the writes allowed before it")
    _allowed = wanted


def _limited(method: str, path: str) -> None:
    if method == "GET" or _allowed is None:
        return
    if not any(method == allowed_method and type(path) is str and pattern.fullmatch(path)
               for allowed_method, pattern in _allowed):
        raise ValueError("a write outside the list this job allows")


def _request(method: str, path: str, payload: dict | None = None, accept: str = JSON,
             most: int = MOST) -> Answer:
    _limited(method, path)
    _check_path(path)
    if accept not in (JSON, RAW, DIFF):
        raise ValueError("a media type the API module does not ask for")
    if type(most) is not int or most <= 0:
        raise ValueError("most is not a positive whole number")
    headers = {"Accept": accept, "Authorization": f"Bearer {_token()}",
               "X-GitHub-Api-Version": _VERSION, "User-Agent": "vadgr-verify"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"https://{HOST}/{path}", data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Every(), transport())
    try:
        with opener.open(request, timeout=TIMEOUT_S) as response:
            status, raw = response.getcode(), response.read(most + 1)
            length = response.headers.get("Content-Length")
    except (OSError, http.client.HTTPException) as exc:
        return Answer(None, None, f"no answer ({type(exc).__name__})")
    if len(raw) > most:
        raise ValueError(f"{method} {path}: the body is over {most} bytes")
    # A sized read can return fewer bytes, with no error, when the connection closes mid-body; a
    # body shorter than its Content-Length is that, and no answer. A body with no Content-Length,
    # as a chunked one, is read as before: its end is the stream's.
    if length is not None and _DIGITS.fullmatch(length.strip()) and len(raw) < int(length):
        return Answer(None, None, "no answer (a body shorter than its Content-Length)")
    if accept != JSON:
        return Answer(status, raw, f"GitHub answered {status}")
    try:
        body = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        if 200 <= status < 300:
            raise ValueError(f"{method} {path}: GitHub answered {status} with a body that is not JSON") from None
        body = None
    return Answer(status, body, f"GitHub answered {status}")


def get(path: str, accept: str = JSON, most: int = MOST) -> Answer:
    """One GET of a path of the API; every status is returned and no header is."""
    return _request("GET", path, None, accept, most)


# -- the writes ---------------------------------------------------------------------------------

def _guarded(guard: Callable[[], bool]) -> None:
    if guard() is not True:
        raise ValueError("the run-attempt and tip check refused the write")


def _repository(repositories: Any, repo: Any) -> str:
    """A repository the constants' `repositories` mapping names, as owner/name."""
    if (not isinstance(repositories, dict) or type(repo) is not str or not REPOSITORY.fullmatch(repo)
            or repo not in repositories.values()):
        raise ValueError("a repository the constants do not name")
    return repo


def _number(value: Any, what: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"a {what} that is not a positive whole number")
    return value


def _commit(value: Any) -> str:
    if type(value) is not str or not COMMIT.fullmatch(value):
        raise ValueError("a commit id that is not 40 lower-case hexadecimal characters")
    return value


def _text(value: Any, most: int, what: str) -> str:
    if type(value) is not str or not value or len(value) > most:
        raise ValueError(f"a check run {what} that is empty or over {most} characters")
    return value


def merge(guard: Callable[[], bool], repositories: dict, repo: str, number: int, head: str) -> Answer:
    """Merge a pull request only while its head is still the decided head."""
    _guarded(guard)
    repo, number, head = _repository(repositories, repo), _number(number, "pull request number"), _commit(head)
    return _request("PUT", f"repos/{repo}/pulls/{number}/merge", {"sha": head, "merge_method": "squash"})


def tag(guard: Callable[[], bool], repositories: dict, repo: str, name: str, commit: str) -> Answer:
    """Create a release tag on a commit."""
    _guarded(guard)
    repo, commit = _repository(repositories, repo), _commit(commit)
    if type(name) is not str or not TAG.fullmatch(name):
        raise ValueError("a tag outside the release pattern")
    return _request("POST", f"repos/{repo}/git/refs", {"ref": f"refs/tags/{name}", "sha": commit})


def dispatch(guard: Callable[[], bool], repositories: dict, repo: str, branch: str, architecture: str) -> Answer:
    """Start the candidate workflow on a branch for one architecture; a dispatch names a branch,
    never a commit."""
    _guarded(guard)
    repo = _repository(repositories, repo)
    if type(branch) is not str or not BRANCH.fullmatch(branch) or ".." in branch or COMMIT.fullmatch(branch):
        raise ValueError("a branch of a shape the API module does not send")
    if type(architecture) is not str or architecture not in ARCHITECTURES:
        raise ValueError("an architecture outside the list")
    return _request("POST", f"repos/{repo}/actions/workflows/{_CANDIDATE}/dispatches",
                    {"ref": branch, "inputs": {"architecture": architecture}})


def publish(guard: Callable[[], bool], repositories: dict, repo: str, release: int) -> Answer:
    """Make a draft release public; the one field it sends is draft false."""
    _guarded(guard)
    repo, release = _repository(repositories, repo), _number(release, "release id")
    return _request("PATCH", f"repos/{repo}/releases/{release}", {"draft": False})


def rerun(guard: Callable[[], bool], repositories: dict, repo: str, run: int) -> Answer:
    """Re-run the failed jobs of a workflow run."""
    _guarded(guard)
    repo, run = _repository(repositories, repo), _number(run, "run id")
    return _request("POST", f"repos/{repo}/actions/runs/{run}/rerun-failed-jobs")


def check_run(guard: Callable[[], bool], repositories: dict, repo: str, head: str, conclusion: str,
              title: str, summary: str) -> Answer:
    """Post the completed `review` check run on a head."""
    _guarded(guard)
    repo, head = _repository(repositories, repo), _commit(head)
    if conclusion not in _CONCLUSIONS:
        raise ValueError("a conclusion other than success or failure")
    output = {"title": _text(title, TITLE, "title"), "summary": _text(summary, SUMMARY, "summary")}
    return _request("POST", f"repos/{repo}/check-runs", {"name": "review", "head_sha": head,
                                                       "status": "completed", "conclusion": conclusion,
                                                       "output": output})
