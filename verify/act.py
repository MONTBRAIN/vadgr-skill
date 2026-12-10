"""The act job of the verifying workflow. It holds the release app's token as GH_TOKEN, loads the
decision once its sha256 is the one the compute job gave, reads again through the API what may
have changed since the fetch, and makes the merges the decision names, in their order. It parses no
repository content: each check compares an API answer with a value the decision carries.

    python -B -m verify.act --decision FILE --sha SHA256
        exit 0: every write made and proved, or skipped for a reason
        exit 1: the hash, the file, the run, a reading that failed, a refusal or an unknown write

A difference between the decision and GitHub skips a write, since the next run decides from fresh
reads. A write is proved by reading the pull request and the tip again, never by its own answer,
and no write is tried twice in a run. A write whose outcome cannot be proved stops the run."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from verify.api import get, limit, merge
from verify.decision import Decision, load
from verify.guard import first_attempt_at_tip, head
from verify.verdict import read

MERGE = re.compile(r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls/[1-9][0-9]*/merge")
WRITES = (("PUT", MERGE),)                     # the closed list: what this job may write
REFUSALS = (403, 404, 405, 409, 422)           # a merge answer that, with nothing moved, proves no merge
WHATS = ("merged", "skipped", "refused", "unknown", "unread", "nothing")
FAILED = ("refused", "unknown", "unread")      # a line of these ends the job with exit 1
CONTROL = "control"
REVIEW = "review"
PAGE, PAGES = 100, 20                          # a list of check runs, as the compute job pages it
_COMMIT = re.compile(r"[0-9a-f]{40}")
_ENV = ("GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_RUN_ID")
STOPPED = "the run stopped on an unknown write"


@dataclass(frozen=True)
class Line:
    what: str            # one of WHATS
    repo: str
    number: int | None   # None for a line of the whole run
    text: str


class _Unanswered(NamedTuple):
    status: None
    body: None
    said: str


def _at(obj: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


# -- the reads -----------------------------------------------------------------------------------------

def same_run(decision: Decision, env: Mapping[str, str]) -> str:
    """Empty when the decision was made by this run of this workflow; else why it was not."""
    run = decision.run
    for name, value in (("GITHUB_REPOSITORY", run["repository"]), ("GITHUB_RUN_ID", str(run["id"])),
                        ("GITHUB_SHA", run["sha"])):
        if env.get(name) != value:
            return f"{name} is not the run the decision was made in"
    return ""


def reread_run(decision: Decision, ask: Callable) -> str:
    """Empty while the control branch is the commit the fetch read: HALT, the ceiling and the freeze
    are files of its tree, so an equal commit holds them unchanged. ValueError when it cannot be
    read."""
    if head(ask, decision.run["repository"], CONTROL) != decision.control:
        return "the control branch moved after the fetch"
    return ""


def reread_pull(decision: Decision, repo: str, number: int, sha: str, ask: Callable) -> str:
    """Empty while the pull request is open, by the machine account, to the default branch, on the
    decided head; else the field that differs. ValueError when no usable answer came."""
    path = f"repos/{repo}/pulls/{number}"
    answer = ask(path)
    if answer.status == 404:
        return "the pull request's status is 404"
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    body = answer.body
    if not isinstance(body, dict):
        raise ValueError(f"{path} cannot be read")
    login = _at(body, "user", "login")
    if body.get("state") != "open":
        return "the pull request's state is not open"
    if type(login) is not str or login.casefold() != decision.machine.casefold():
        return "the pull request's author is not the machine account"
    if _at(body, "base", "ref") != decision.bases[repo]["branch"]:
        return "the pull request's base is not the default branch"
    if _at(body, "head", "sha") != sha:
        return "the pull request's head moved after the fetch"
    return ""


def reread_tip(decision: Decision, repo: str, ask: Callable) -> str:
    """Empty while the default branch's tip is the tip the head was judged against. ValueError when it
    cannot be read."""
    base = decision.bases[repo]
    if head(ask, repo, base["branch"]) != base["tip"]:
        return f"the tip of {repo} moved after the fetch"
    return ""


def _check_runs(ask: Callable, repo: str, sha: str) -> list:
    path = f"repos/{repo}/commits/{sha}/check-runs?"
    runs, total = [], None
    for page in range(1, PAGES + 1):
        answer = ask(f"{path}per_page={PAGE}&page={page}")
        body = answer.body if answer.status == 200 else None
        found = body.get("check_runs") if isinstance(body, dict) else None
        if not isinstance(found, list):
            raise ValueError(f"{path} cannot be read: {answer.said}")
        if page == 1:
            total = body.get("total_count")
        elif body.get("total_count") != total:
            raise ValueError(f"{path} gives two counts")
        runs += found
        if len(found) < PAGE:
            return runs
    raise ValueError(f"{path} has more than {PAGES} pages")


def reread_review(entry: dict, ask: Callable) -> str:
    """Empty while the review check compute judged is still the review app's newest on the head, done,
    a success and a pass; else what changed. ValueError when the list cannot be read."""
    mine = [r for r in _check_runs(ask, entry["repo"], entry["head"])
            if isinstance(r, dict) and r.get("name") == REVIEW and _at(r, "app", "id") == entry["review_app"]
            and type(_at(r, "app", "id")) is int and r.get("head_sha") == entry["head"]]
    if not mine:
        return "the review check is gone"
    if not all(r.get("status") == "completed" and type(r.get("completed_at")) is str and type(r.get("id")) is int
               for r in mine):
        return "a review check of the head is not done"
    newest = max(mine, key=lambda r: (r["completed_at"], r["id"]))
    if newest["id"] != entry["check"]:
        return "the newest review check is not the one compute judged"
    if newest.get("conclusion") != "success":
        return "the review check is no longer a success"
    try:
        verdict = read(_at(newest, "output", "summary"))
    except ValueError:
        return "the review check's summary does not read"
    if verdict.verdict != "pass":
        return "the review check's verdict is not pass"
    return ""


# -- the proof of a write --------------------------------------------------------------------------------

def merged(put: Any, pull: Any, ref: Any, sha: str, tip: str) -> str:
    """"merged", "not merged" or "unknown", from the merge's answer and the two reads after it."""
    body = pull.body if pull.status == 200 and isinstance(pull.body, dict) else None
    now = _at(ref.body, "object", "sha") if ref.status == 200 else None
    if body is None or now is None:
        return "unknown"
    commit = body.get("merge_commit_sha")
    if (body.get("merged") is True and _at(body, "head", "sha") == sha and type(commit) is str
            and _COMMIT.fullmatch(commit) and now == commit and (put.status != 200 or _at(put.body, "sha") == commit)):
        return "merged"
    if put.status in REFUSALS and body.get("merged") is False and now == tip:
        return "not merged"
    return "unknown"


def _read(ask: Callable, path: str) -> Any:
    try:
        return ask(path)
    except ValueError as exc:
        return _Unanswered(None, None, f"no answer ({exc})")


def _gave(answer: Any) -> str:
    return "no answer" if answer.status is None else str(answer.status)


class _Guard:
    """The run-attempt and tip check, keeping what it found: True, False or the error."""

    def __init__(self, env: Mapping[str, str], ask: Callable):
        self.env, self.ask, self.found = env, ask, None

    def __call__(self) -> bool:
        try:
            self.found = first_attempt_at_tip(self.env, self.ask)
        except ValueError as exc:
            self.found = exc
            raise
        return self.found


# -- the job -----------------------------------------------------------------------------------------------

def _findings(pull: dict) -> str:
    return "; ".join(f"{gate} {kind}: {text}" for gate, kind, text in pull["findings"]) or "no finding"


def act(decision: Decision, env: Mapping[str, str], get: Callable = get) -> list[Line]:
    """The lines of one run. ValueError, with no request, when the decision is of another run."""
    why = same_run(decision, env)
    if why:
        raise ValueError(why)
    limit(WRITES)
    docs = decision.run["repository"]
    try:
        if not first_attempt_at_tip(env, get):
            return [Line("nothing", docs, None, "not the first attempt at the documents' tip")]
        moved = reread_run(decision, get)
    except ValueError as exc:
        return [Line("unread", docs, None, str(exc))]
    if moved:
        return [Line("nothing", docs, None, moved)]
    if not decision.merges:
        if not decision.pulls:
            return [Line("nothing", docs, None, "the decision lists no pull request")]
        return [Line("skipped", p["repo"], p["number"], _findings(p)) for p in decision.pulls]
    return _merges(decision, env, get)


def _merges(decision: Decision, env: Mapping[str, str], ask: Callable) -> list[Line]:
    lines: list[Line] = []
    done: set[int] = set()
    stop = ""
    repositories = {full: full for full in decision.bases}
    for n, entry in enumerate(decision.merges):
        repo, number, sha = entry["repo"], entry["number"], entry["head"]

        def say(what: str, text: str) -> None:
            lines.append(Line(what, repo, number, text))

        if stop:
            say("skipped", stop)
            continue
        if entry["after"] is not None and entry["after"] not in done:
            say("skipped", "its product pull request did not merge in this run")
            continue
        try:
            why = (reread_pull(decision, repo, number, sha, ask) or reread_tip(decision, repo, ask)
                   or reread_review(entry, ask))
        except ValueError as exc:
            say("unread", str(exc))
            continue
        if why:
            say("skipped", why)
            continue
        try:
            moved = reread_run(decision, ask)
        except ValueError as exc:
            say("unread", str(exc))
            stop = "the run stopped: the control branch cannot be read"
            continue
        if moved:
            stop = "the control branch moved in this run"
            say("skipped", stop)
            continue
        guard = _Guard(env, ask)
        try:
            put = merge(guard, repositories, repo, number, sha)
        except ValueError as exc:
            if isinstance(guard.found, ValueError):
                say("unread", str(guard.found))
                stop = "the run stopped: the documents' tip cannot be read"
                continue
            if guard.found is False:
                stop = "the documents' tip moved in this run"
                say("skipped", stop)
                continue
            put = _Unanswered(None, None, f"no answer ({exc})")
        base = decision.bases[repo]
        pull = _read(ask, f"repos/{repo}/pulls/{number}")
        ref = _read(ask, f"repos/{repo}/git/ref/heads/{base['branch']}")
        outcome = merged(put, pull, ref, sha, base["tip"])
        if outcome == "merged":
            done.add(n)
            say("merged", f"merge commit {pull.body['merge_commit_sha']}")
        elif outcome == "not merged":
            say("refused", f"GitHub refused the merge: {_gave(put)}")
        else:
            now = _at(ref.body, "object", "sha") if ref.status == 200 else None
            say("unknown", f"the merge gave {put.said}; the pull request read gave {_gave(pull)}, merged "
                           f"{_at(pull.body, 'merged')}; the tip read gave {_gave(ref)}, {str(now)[:12]}")
            stop = STOPPED
    return lines


def _printed(line: Line) -> str:
    where = line.repo if line.number is None else f"{line.repo}#{line.number}"
    return f"{line.what} {where}: {line.text}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.act")
    parser.add_argument("--decision", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    env = {name: os.environ.get(name, "") for name in _ENV}
    try:
        data = args.decision.read_bytes()
        if hashlib.sha256(data).hexdigest() != args.sha:
            raise ValueError("the decision file's sha256 is not the one the compute job gave")
        lines = act(load(data), env)
    except (OSError, ValueError) as exc:
        print(f"the act job failed: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(_printed(line))
    return 1 if any(line.what in FAILED for line in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
