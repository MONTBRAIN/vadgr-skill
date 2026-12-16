"""The effects on GitHub that the loop reaches: how each one is
looked up, and how it is made. No answer is never an absence."""

from __future__ import annotations

import re
from typing import Any, Callable

from effects.kind import Found, Kind, key
from ledger.records import is_host_id
from verify.verdict import MODEL

_REPO = re.compile(r"\A[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
_NUMBER = re.compile(r"\A[1-9][0-9]*\Z")
_BRANCH = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_./-]*\Z")
_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")
_LOGIN = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})\Z")      # managed users carry an underscore
_LABEL = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,49}\Z")
_REVIEWS = ("design-review", "code-review")
_COUNT = re.compile(r"\A(0|[1-9][0-9]{0,2})\Z")
_PAGE, _PAGES = 100, 20
# Never the target of a host, at any level.
_FORBIDDEN = {"master", "main", "control", "ledger"}

UNKNOWN = "unknown"
NOBODY = "-"                 # an issue with no assignee: the settings of the owner cannot be read


class Unreadable(Exception):
    pass


def is_login(name: str) -> bool:
    return bool(_LOGIN.match(name))


def checked(fields: dict) -> None:
    if not _REPO.match(fields["repo"]):
        raise ValueError(f"{fields['repo']!r} is not a repository")
    if "number" in fields and not _NUMBER.match(fields["number"]):
        raise ValueError(f"{fields['number']!r} is not a number")
    # Each of these reaches a ref, an option position or a query string.
    for name in ("commit", "head"):
        if name in fields and not _COMMIT.match(fields[name]):
            raise ValueError(f"{fields[name]!r} is not a full commit id")
    if "owner" in fields and not _LOGIN.match(fields["owner"]):
        raise ValueError(f"{fields['owner']!r} is not an account name")
    if "base" in fields and (not _BRANCH.match(fields["base"]) or ".." in fields["base"]):
        raise ValueError(f"{fields['base']!r} is not a branch")
    if fields.get("assignee", NOBODY) != NOBODY and not _LOGIN.match(fields["assignee"]):
        raise ValueError(f"{fields['assignee']!r} is not an account name")
    if "label" in fields and not _LABEL.match(fields["label"]):
        raise ValueError(f"{fields['label']!r} is not a label")
    if "host" in fields and not is_host_id(fields["host"]):
        raise ValueError(f"{fields['host']!r} is not a host id")
    if "gate" in fields and fields["gate"] not in _REVIEWS:
        raise ValueError(f"{fields['gate']!r} is not a review")
    if "findings" in fields and not _COUNT.match(fields["findings"]):
        raise ValueError(f"{fields['findings']!r} is not a count of findings")
    if "model" in fields and not MODEL.fullmatch(fields["model"]):
        raise ValueError(f"{fields['model']!r} is not a Fable model")
    branch = fields.get("branch")
    if branch is not None and (not _BRANCH.match(branch) or ".." in branch or branch in _FORBIDDEN
                               or branch.startswith("owner/")):
        raise ValueError(f"a host never writes the branch {branch!r}")


def object_at(tools, path: str, missing: bool = False) -> dict | None:
    """None for a 404 that the caller takes for an absence."""
    answer = tools.api.get(path)
    if missing and answer.status == 404:
        return None
    if answer.status != 200 or not isinstance(answer.body, dict):
        raise Unreadable(f"{path}: {answer.status}")
    return answer.body


def text_of(obj: Any, *names: str) -> str:
    for name in names:
        obj = obj.get(name) if isinstance(obj, dict) else None
    if not isinstance(obj, str):
        raise Unreadable(f"{'.'.join(names)} is missing")
    return obj


def rows(tools, path: str):
    """Every row of a list, page after page."""
    for page in range(1, _PAGES + 1):
        answer = tools.api.get(f"{path}{'&' if '?' in path else '?'}per_page={_PAGE}&page={page}")
        if answer.status != 200 or not isinstance(answer.body, list) or not all(isinstance(r, dict) for r in answer.body):
            raise Unreadable(f"{path}: {answer.status}")
        yield from answer.body
        if len(answer.body) < _PAGE:
            return
    raise Unreadable(f"{path}: more than {_PAGES} pages")


def _done(detail: str = "") -> Found:
    return Found("done", detail)


_ABSENT = Found("absent", "")


def _same(a: str, b: str) -> bool:
    return a.replace("\r\n", "\n") == b.replace("\r\n", "\n")


def _marker(name: str, fields: dict) -> str:
    return f"<!-- vadgr {key(name, fields)} -->"


def _marked(name: str, fields: dict) -> str:
    return f"{fields['body']}\n\n{_marker(name, fields)}"


def _api(method: str, path: str, *values: str) -> list[str]:
    # -f and never -F, which would read a value that starts with @ as a file.
    return ["gh", "api", "-X", method, path, *(part for v in values for part in ("-f", v))]


def branch_repo(tools, repo: str) -> str:
    """The repository that holds its branches: the machine account's fork, or itself."""
    found = re.search(r"[/:]([^/:]+/[^/:]+?)(\.git)?$", tools.push_url(repo).replace("\\", "/"))
    if found is None or not _REPO.match(found.group(1)):
        raise ValueError(f"the place of the branches of {repo} is no repository")
    return found.group(1)


# -- the lookups -------------------------------------------------------------------

def _push_look(tools, f: dict) -> Found:
    repo = branch_repo(tools, f["repo"])
    ref = object_at(tools, f"repos/{repo}/git/ref/heads/{f['branch']}", missing=True)
    if ref is None:
        return _ABSENT
    if text_of(ref, "object", "sha") == f["commit"]:
        return _done(f["commit"])
    # The branch went on from this commit, or never had it.
    compared = object_at(tools, f"repos/{repo}/compare/{f['commit']}...{f['branch']}", missing=True)
    if compared is None:
        return _ABSENT
    return _done("the branch contains it") if text_of(compared, "status") in ("ahead", "identical") else _ABSENT


def _delete_look(tools, f: dict) -> Found:
    ref = object_at(tools, f"repos/{branch_repo(tools, f['repo'])}/git/ref/heads/{f['branch']}", missing=True)
    if ref is None:
        return _done("there is no such branch")
    text_of(ref, "object", "sha")
    return _ABSENT


def _open_look(tools, f: dict) -> Found:
    """An open one, a closed one of what the branch is now, or a merged one whose branch is gone: a branch
    name is used again, by the next holder of an item and for the design of a patch."""
    ours = [r for r in rows(tools, f"repos/{f['repo']}/pulls?head={f['owner']}:{f['branch']}&state=all")
            if text_of(r, "base", "ref") == f["base"] and text_of(r, "head", "ref") == f["branch"]
            and text_of(r, "head", "user", "login").lower() == f["owner"].lower()]
    found = [r for r in ours if text_of(r, "state") == "open"]
    if ours and not found:
        ref = object_at(tools, f"repos/{branch_repo(tools, f['repo'])}/git/ref/heads/{f['branch']}", missing=True)
        found = [r for r in ours if (r.get("merged_at") if ref is None else text_of(r, "head", "sha") == text_of(ref, "object", "sha"))]
    return _done(f"#{found[0].get('number')}") if found else _ABSENT


def _edit_look(tools, f: dict) -> Found:
    pull = object_at(tools, f"repos/{f['repo']}/pulls/{f['number']}")
    body = pull.get("body") or ""
    if not isinstance(body, str):
        raise Unreadable("the body is missing")
    return _done() if text_of(pull, "title") == f["title"] and _same(body, f["body"]) else _ABSENT


def _closed_look(what: str) -> Callable[[Any, dict], Found]:
    def look(tools, f: dict) -> Found:
        return _done() if text_of(object_at(tools, f"repos/{f['repo']}/{what}/{f['number']}"), "state") == "closed" else _ABSENT
    return look


def _said(f: dict) -> str:
    """Fixed words, since a finding can name a private document and the pull request is public."""
    return f"{f['gate']}: {f['findings']} findings\n\nreviewing host: {f['host']}\nmodel: {f['model']}"


def _review_look(tools, f: dict) -> Found:
    for r in rows(tools, f"repos/{f['repo']}/pulls/{f['number']}/reviews"):
        if isinstance(r, dict) and "commit_id" in r and r["commit_id"] is None:
            continue                     # its commit is gone, as after a forced push: no review of this head
        state, commit, body = text_of(r, "state"), text_of(r, "commit_id"), text_of(r, "body")
        if state == "COMMENTED" and commit == f["head"] and _same(body.rstrip(), _said(f)):
            return _done()
    return _ABSENT


def _marker_look(name: str, path: Callable[[dict], str]) -> Callable[[Any, dict], Found]:
    def look(tools, f: dict) -> Found:
        wanted = _marker(name, f)
        for r in rows(tools, path(f)):
            if "body" not in r:
                raise Unreadable("a body is missing")
            if isinstance(r["body"], str) and r["body"].rstrip().endswith(f"\n{wanted}"):      # a quote of it has "> " before it
                return _done(f"#{r['number']}" if "number" in r else "")
        return _ABSENT
    return look


def _kind(name: str, fields: tuple[str, ...], look, command) -> Kind:
    def safe_look(tools, f: dict) -> Found:
        try:
            checked(f)
            return look(tools, f)
        except (Unreadable, ValueError) as exc:
            return Found(UNKNOWN, str(exc))

    def safe_command(tools, f: dict) -> list[str]:
        checked(f)
        return command(tools, f)

    return Kind(name, fields, False, safe_look, safe_command)


GITHUB: dict[str, Kind] = {k.name: k for k in (
    _kind("push-branch", ("repo", "branch", "commit"), _push_look,
          lambda t, f: ["git", "-C", t.worktree(f["repo"]), "push", t.push_url(f["repo"]),
                        f"{f['commit']}:refs/heads/{f['branch']}"]),
    _kind("delete-branch", ("repo", "branch"), _delete_look,
          lambda t, f: _api("DELETE", f"repos/{branch_repo(t, f['repo'])}/git/refs/heads/{f['branch']}")),
    _kind("open-pull-request", ("repo", "owner", "branch", "base", "title", "body"), _open_look,
          lambda t, f: _api("POST", f"repos/{f['repo']}/pulls", f"head={f['owner']}:{f['branch']}", f"base={f['base']}",
                            f"title={f['title']}", f"body={f['body']}")),
    _kind("edit-pull-request", ("repo", "number", "title", "body"), _edit_look,
          lambda t, f: _api("PATCH", f"repos/{f['repo']}/pulls/{f['number']}", f"title={f['title']}", f"body={f['body']}")),
    _kind("close-pull-request", ("repo", "number"), _closed_look("pulls"),
          lambda t, f: _api("PATCH", f"repos/{f['repo']}/pulls/{f['number']}", "state=closed")),
    _kind("submit-review", ("repo", "number", "head", "host", "gate", "findings", "model"), _review_look,
          lambda t, f: _api("POST", f"repos/{f['repo']}/pulls/{f['number']}/reviews", "event=COMMENT",
                            f"commit_id={f['head']}", f"body={_said(f)}")),
    _kind("comment", ("repo", "number", "body"),
          _marker_look("comment", lambda f: f"repos/{f['repo']}/issues/{f['number']}/comments"),
          lambda t, f: _api("POST", f"repos/{f['repo']}/issues/{f['number']}/comments", f"body={_marked('comment', f)}")),
    _kind("issue", ("repo", "label", "title", "of", "assignee", "body"),
          _marker_look("issue", lambda f: f"repos/{f['repo']}/issues?labels={f['label']}&state=all"),
          lambda t, f: _api("POST", f"repos/{f['repo']}/issues", f"title={f['title']}", f"body={_marked('issue', f)}",
                            f"labels[]={f['label']}", *([f"assignees[]={f['assignee']}"] if f["assignee"] != NOBODY else []))),
    _kind("close-issue", ("repo", "number"), _closed_look("issues"),
          lambda t, f: _api("PATCH", f"repos/{f['repo']}/issues/{f['number']}", "state=closed")),
)}
