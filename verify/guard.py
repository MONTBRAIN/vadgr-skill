"""The run-attempt and tip check that every job of the verifying workflow runs before it acts: the
fetch job before its first question, and the act job before each write. It needs only an `ask`
and the standard library, so a job that imports it imports neither the fetch job nor the oracle."""

from __future__ import annotations

from typing import Any, Callable, Mapping

from verify import api


def _field(obj: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(obj, dict) or key not in obj:
            raise ValueError(f"an answer has no {'.'.join(keys)}")
        obj = obj[key]
    return obj


def _ok(answer: Any, path: str) -> Any:
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    return answer.body


def default_branch(ask: Callable, full: str) -> str:
    """The repository's default branch, in the branch pattern."""
    path = f"repos/{full}"
    branch = _field(_ok(ask(path), path), "default_branch")
    if type(branch) is not str or not api.BRANCH.fullmatch(branch):
        raise ValueError(f"the default branch of {full} is outside the branch pattern")
    return branch


def head(ask: Callable, full: str, branch: str) -> str:
    """The commit a branch of the repository names."""
    path = f"repos/{full}/git/ref/heads/{branch}"
    obj = _field(_ok(ask(path), path), "object")
    if _field(obj, "type") != "commit":
        raise ValueError(f"{path} names no commit")
    sha = _field(obj, "sha")
    if type(sha) is not str or not api.COMMIT.fullmatch(sha):
        raise ValueError("an object id that is not 40 lower-case hexadecimal characters")
    return sha


def first_attempt(env: Mapping[str, str]) -> bool:
    """Whether this is the run's first attempt: the half of the check that asks GitHub nothing."""
    return env.get("GITHUB_RUN_ATTEMPT") == "1"


def first_attempt_at_tip(env: Mapping[str, str], ask: Callable[[str], Any]) -> bool:
    """Whether this is the run's first attempt and its commit is the documents' default-branch tip.
    The fetch job calls it first, and the act job's guard before each write. Not the first attempt
    asks nothing. The guard must give it an `ask` that asks GitHub each time, never a Recorder: a
    Recorder answers a path it has asked from memory, so a tip that moved after the fetch would
    still read as the tip."""
    if not first_attempt(env):
        return False
    docs, sha = env.get("GITHUB_REPOSITORY"), env.get("GITHUB_SHA")
    if type(docs) is not str or not api.REPOSITORY.fullmatch(docs):
        raise ValueError("a repository that is not owner/name")
    if type(sha) is not str or not api.COMMIT.fullmatch(sha):
        raise ValueError("an object id that is not 40 lower-case hexadecimal characters")
    return head(ask, docs, default_branch(ask, docs)) == sha
