"""The act job of the verifying workflow. It holds the release app's token as GH_TOKEN, loads the
decision once its sha256 is the one the compute job gave, reads again through the API what may
have changed since the fetch, and makes the writes the decision names: the merges into products,
then the CI re-runs, then one release step for each product in the constants' order, then the merge
into the documents. It parses no repository content: each check compares an API answer with a
value the decision carries.

    python -B -m verify.act --decision FILE --sha SHA256
        exit 0: every write made and proved, or skipped for a reason, or a release that waits
        exit 1: the hash, the file, the run, a reading that failed, a refusal, an unknown write, a
                release refused or unread, or a published release whose assets differ

A difference between the decision and GitHub skips a write, since the next run decides from fresh
reads. A write is proved by reading its object again, never by its own answer, but for a dispatch:
the run it starts is read by the next run. No write is tried twice in a run. A write whose outcome
cannot be proved stops the run. A release step on a repository this run merged into is skipped,
since its tip moved."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from verify.api import dispatch, get, limit, merge, publish, rerun, tag
from verify.candidates import ARCHITECTURES, WORKFLOW, first_keyed, key
from verify.decision import Decision, load
from verify.guard import first_attempt_at_tip, head
from verify.verdict import read

_FULL = r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
MERGE = re.compile(rf"{_FULL}/pulls/[1-9][0-9]*/merge")
DISPATCH = re.compile(rf"{_FULL}/actions/workflows/candidate\.yml/dispatches")
TAG = re.compile(rf"{_FULL}/git/refs")
PUBLISH = re.compile(rf"{_FULL}/releases/[1-9][0-9]{{0,17}}")
RERUN = re.compile(rf"{_FULL}/actions/runs/[1-9][0-9]{{0,17}}/rerun-failed-jobs")
# The closed list: what this job may write. None of them creates or deletes a release, changes an
# asset or cancels a run.
WRITES = (("PUT", MERGE), ("POST", DISPATCH), ("POST", TAG), ("PATCH", PUBLISH), ("POST", RERUN))
REFUSALS = (403, 404, 405, 409, 422)           # a write's answer that, with nothing moved, proves no write
WHATS = ("merged", "skipped", "refused", "unknown", "unread", "nothing", "dispatched", "tagged", "published",
         "released", "rerun", "waiting", "failed")
FAILED = ("refused", "unknown", "unread", "failed")   # a line of these ends the job with exit 1
# The line of a release with no step, by the start of its state.
_NO_STEP = (("not a candidate", "nothing"), ("no release", "skipped"), ("waiting", "waiting"),
            ("released", "released"), ("refused", "refused"), ("unread", "unread"))
_FAILED_RUN = ("failure", "timed_out")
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
    return _pages(ask, f"repos/{repo}/commits/{sha}/check-runs?", "check_runs")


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


# -- the re-reads of the release path and the re-runs ------------------------------------------------------

def _body(ask: Callable, path: str) -> dict:
    answer = ask(path)
    if answer.status != 200 or not isinstance(answer.body, dict):
        raise ValueError(f"{path} cannot be read: {answer.said}")
    return answer.body


def _pages(ask: Callable, path: str, field: str | None = None) -> list:
    """Every row of a list, as a list or as the `field` of an object whose count stays the same."""
    rows, total = [], None
    for page in range(1, PAGES + 1):
        answer = ask(f"{path}per_page={PAGE}&page={page}")
        body = answer.body if answer.status == 200 else None
        found = body.get(field) if field and isinstance(body, dict) else body
        if not isinstance(found, list):
            raise ValueError(f"{path} cannot be read: {answer.said}")
        if field and page == 1:
            total = body.get("total_count")
        elif field and body.get("total_count") != total:
            raise ValueError(f"{path} gives two counts")
        rows += found
        if len(found) < PAGE:
            return rows
    raise ValueError(f"{path} has more than {PAGES} pages")


def _tag_at(ask: Callable, repo: str, version: str) -> str | None:
    """The commit the tag names, or None when there is no such tag."""
    path = f"repos/{repo}/git/ref/tags/{version}"
    answer = ask(path)
    if answer.status == 404:
        return None
    sha = _at(answer.body, "object", "sha") if answer.status == 200 else None
    if type(sha) is not str:
        raise ValueError(f"{path} cannot be read: {answer.said}")
    if _at(answer.body, "object", "type") != "commit":
        # The job makes lightweight tags; an annotated one is another's, and names a tag object.
        raise ValueError(f"{version} of {repo} is an annotated tag: delete it, and the job tags the tip itself")
    return sha


def reread_unlisted(entry: dict, architecture: str, ask: Callable) -> str:
    """Empty while the candidate runs on the decided commit hold no keyed run for the architecture."""
    tip = entry["commit"]
    runs = _pages(ask, f"repos/{entry['repo']}/actions/workflows/candidate.yml/runs?head_sha={tip}&", "workflow_runs")
    if first_keyed(runs, tip, architecture) is not None:
        return f"a keyed run on {tip[:12]} for {architecture} exists"
    return ""


def reread_keyed(entry: dict, ask: Callable) -> str:
    """Empty while each first keyed run, read by its id, is still a first attempt of the candidate
    workflow on the decided commit, with its key, that passed."""
    tip = entry["commit"]
    for architecture in ARCHITECTURES:
        run = _body(ask, f"repos/{entry['repo']}/actions/runs/{entry['runs'][architecture]}")
        if (run.get("head_sha") != tip or run.get("display_title") != key(tip, architecture)
                or run.get("path") != WORKFLOW):
            return f"the {architecture} keyed run is not a run of the candidate on {tip[:12]}"
        if run.get("run_attempt") != 1 or run.get("conclusion") != "success":
            return f"the {architecture} keyed run is not a first attempt that passed"
    return ""


def reread_tag(entry: dict, ask: Callable) -> str:
    """Empty while no tag of the release's name exists."""
    return f"{entry['version']} exists" if _tag_at(ask, entry["repo"], entry["version"]) is not None else ""


def assets_equal(assets: list, pairs: list) -> str:
    """Empty when the release's assets are exactly the decided pairs, by name and digest, each
    uploaded; else each difference."""
    want = {name: f"sha256:{sha}" for name, sha in pairs}
    have: dict = {}
    out = []
    for asset in assets:
        name = asset.get("name") if isinstance(asset, dict) else None
        if type(name) is not str or name in have:
            out.append("an asset with no name, or a name twice")
            continue
        have[name] = asset
    for name in sorted(set(want) | set(have)):
        if name not in have:
            out.append(f"{name} is missing")
        elif name not in want:
            out.append(f"{name} is not in the decision")
        elif have[name].get("digest") != want[name]:
            out.append(f"{name} has the digest {have[name].get('digest')}")
        elif have[name].get("state") != "uploaded":
            out.append(f"{name} is not uploaded")
    return "; ".join(out)


def reread_draft(entry: dict, ask: Callable) -> tuple[str, int | None]:
    """The one draft of the release's tag and its id, with an empty reason while its assets are the
    decided pairs; else why not, and no id."""
    repo, version = entry["repo"], entry["version"]
    drafts = [r for r in _pages(ask, f"repos/{repo}/releases?")
              if isinstance(r, dict) and r.get("tag_name") == version and r.get("draft") is True]
    if len(drafts) != 1:
        return f"{len(drafts)} drafts of {version}", None
    release = drafts[0].get("id")
    if type(release) is not int or release <= 0:
        raise ValueError("a release whose id is not a whole number above 0")
    why = assets_equal(_pages(ask, f"repos/{repo}/releases/{release}/assets?"), entry["assets"])
    return (f"the draft's assets differ: {why}", None) if why else ("", release)


def reread_rerun(entry: dict, ask: Callable) -> str:
    """Empty while the run, read by its id, is still the decided attempt on the head, and failed."""
    run = _body(ask, f"repos/{entry['repo']}/actions/runs/{entry['run']}")
    if run.get("run_attempt") != entry["attempt"]:
        return "the run's attempt is not the decided one"
    if run.get("head_sha") != entry["head"]:
        return "the run is not on the decided head"
    if run.get("conclusion") not in _FAILED_RUN:
        return "the run did not fail"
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



def dispatched(post: Any) -> str:
    """"dispatched", "not dispatched" or "unknown", from the dispatch's answer alone: the run it
    starts is read by the next run."""
    if post.status == 204:
        return "dispatched"
    return "not dispatched" if post.status in REFUSALS else "unknown"


def tagged(post: Any, ref: Any, commit: str) -> str:
    """"tagged", "not tagged" or "unknown", from the tag's answer and the read of the tag after it."""
    if ref.status == 200 and _at(ref.body, "object", "sha") == commit:
        return "tagged"
    return "not tagged" if post.status in REFUSALS and ref.status == 404 else "unknown"


def published(patch: Any, release: Any, version: str) -> str:
    """"published", "not published" or "unknown", from the publish's answer and the read of the
    release after it."""
    body = release.body if release.status == 200 and isinstance(release.body, dict) else None
    if body is None:
        return "unknown"
    if body.get("draft") is False and body.get("tag_name") == version:
        return "published"
    return "not published" if patch.status in REFUSALS and body.get("draft") is True else "unknown"


def rerun_done(post: Any, run: Any, attempt: int) -> str:
    """"re-run", "not re-run" or "unknown", from the re-run's answer and the read of the run after it."""
    body = run.body if run.status == 200 and isinstance(run.body, dict) else None
    if body is None:
        return "unknown"
    if body.get("run_attempt") == attempt + 1:
        return "re-run"
    return "not re-run" if post.status in REFUSALS and body.get("run_attempt") == attempt else "unknown"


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


def _no_step(state: str) -> str:
    for start, what in _NO_STEP:
        if state == start or state.startswith(f"{start}:"):
            return what
    return "unread"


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
    return _Run(decision, env, get).run()


class _Run:
    """The writes of one run in their order, with what this run merged and what stops the rest."""

    def __init__(self, decision: Decision, env: Mapping[str, str], ask: Callable):
        self.d, self.env, self.ask = decision, env, ask
        self.lines: list[Line] = []
        self.done: set[int] = set()
        self.merged: set[str] = set()
        self.stop = ""
        self.repositories = {full: full for full in decision.bases}

    def run(self) -> list[Line]:
        d, docs = self.d, self.d.run["repository"]
        if not d.merges:
            if not d.pulls:
                self.lines.append(Line("nothing", docs, None, "the decision lists no pull request"))
            self.lines += [Line("skipped", p["repo"], p["number"], _findings(p)) for p in d.pulls]
        for n, entry in enumerate(d.merges):
            if entry["repo"] != docs:
                self.merge(n, entry)
        for entry in d.reruns:
            self.rerun(entry)
        for entry in d.releases:
            self.release(entry)
        for n, entry in enumerate(d.merges):
            if entry["repo"] == docs:
                self.merge(n, entry)
        return self.lines

    def _sayer(self, repo: str, number: int | None) -> Callable[[str, str], None]:
        return lambda what, text: self.lines.append(Line(what, repo, number, text))

    def write(self, say: Callable, reread: Callable[[], str], send: Callable) -> Any:
        """The write's own re-reads, the control ref, then the write through its guard: its answer,
        or None once a line says why no write went out."""
        if self.stop:
            say("skipped", self.stop)
            return None
        try:
            why = reread()
        except ValueError as exc:
            say("unread", str(exc))
            return None
        if why:
            say("skipped", why)
            return None
        try:
            moved = reread_run(self.d, self.ask)
        except ValueError as exc:
            say("unread", str(exc))
            self.stop = "the run stopped: the control branch cannot be read"
            return None
        if moved:
            self.stop = "the control branch moved in this run"
            say("skipped", self.stop)
            return None
        guard = _Guard(self.env, self.ask)
        try:
            return send(guard)
        except ValueError as exc:
            if isinstance(guard.found, ValueError):
                say("unread", str(guard.found))
                self.stop = "the run stopped: the documents' tip cannot be read"
                return None
            if guard.found is False:
                self.stop = "the documents' tip moved in this run"
                say("skipped", self.stop)
                return None
            return _Unanswered(None, None, f"no answer ({exc})")

    def unknown(self, say: Callable, text: str) -> None:
        say("unknown", text)
        self.stop = STOPPED

    # -- the merges ---------------------------------------------------------------------------------

    def merge(self, n: int, entry: dict) -> None:
        repo, number, sha = entry["repo"], entry["number"], entry["head"]
        say = self._sayer(repo, number)
        if not self.stop and entry["after"] is not None and entry["after"] not in self.done:
            say("skipped", "its product pull request did not merge in this run")
            return
        reread = lambda: (reread_pull(self.d, repo, number, sha, self.ask) or reread_tip(self.d, repo, self.ask)
                          or reread_review(entry, self.ask))
        put = self.write(say, reread, lambda guard: merge(guard, self.repositories, repo, number, sha))
        if put is None:
            return
        base = self.d.bases[repo]
        pull = _read(self.ask, f"repos/{repo}/pulls/{number}")
        ref = _read(self.ask, f"repos/{repo}/git/ref/heads/{base['branch']}")
        outcome = merged(put, pull, ref, sha, base["tip"])
        if outcome == "merged":
            self.done.add(n)
            self.merged.add(repo)
            say("merged", f"merge commit {pull.body['merge_commit_sha']}")
        elif outcome == "not merged":
            say("refused", f"GitHub refused the merge: {_gave(put)}")
        else:
            now = _at(ref.body, "object", "sha") if ref.status == 200 else None
            self.unknown(say, f"the merge gave {put.said}; the pull request read gave {_gave(pull)}, merged "
                              f"{_at(pull.body, 'merged')}; the tip read gave {_gave(ref)}, {str(now)[:12]}")

    # -- the re-runs ----------------------------------------------------------------------------------

    def rerun(self, entry: dict) -> None:
        repo, number, run, attempt = entry["repo"], entry["number"], entry["run"], entry["attempt"]
        say = self._sayer(repo, number)
        reread = lambda: reread_pull(self.d, repo, number, entry["head"], self.ask) or reread_rerun(entry, self.ask)
        post = self.write(say, reread, lambda guard: rerun(guard, self.repositories, repo, run))
        if post is None:
            return
        after = _read(self.ask, f"repos/{repo}/actions/runs/{run}")
        outcome = rerun_done(post, after, attempt)
        if outcome == "re-run":
            say("rerun", f"run {run}, attempt {attempt + 1}")
        elif outcome == "not re-run":
            say("refused", f"GitHub refused the re-run of run {run}: {_gave(post)}")
        else:
            self.unknown(say, f"the re-run of run {run} gave {post.said}; the run read gave {_gave(after)}, "
                              f"attempt {_at(after.body, 'run_attempt')}")

    # -- the release steps ------------------------------------------------------------------------------

    def release(self, entry: dict) -> None:
        repo, step = entry["repo"], entry["step"]
        say = self._sayer(repo, None)
        if step == "none":
            say(_no_step(entry["state"]), entry["state"])
        elif repo in self.merged and not self.stop:
            say("skipped", f"the tip of {repo} moved in this run")
        elif step == "dispatch":
            for architecture in ARCHITECTURES:
                if entry["runs"][architecture] is None:
                    self.dispatch(entry, architecture, say)
        elif step == "tag":
            self.tag(entry, say)
        else:
            self.publish(entry, say)

    def dispatch(self, entry: dict, architecture: str, say: Callable) -> None:
        repo, tip = entry["repo"], entry["commit"]
        branch = self.d.bases[repo]["branch"]

        def reread() -> str:
            if head(self.ask, repo, branch) != tip:
                return f"the tip of {repo} moved after the fetch"
            return reread_unlisted(entry, architecture, self.ask)

        post = self.write(say, reread, lambda guard: dispatch(guard, self.repositories, repo, branch, architecture))
        if post is None:
            return
        outcome = dispatched(post)
        if outcome == "dispatched":
            say("dispatched", f"the candidate for {architecture} on {tip[:12]}")
        elif outcome == "not dispatched":
            say("refused", f"GitHub refused the dispatch for {architecture}: {_gave(post)}")
        else:
            self.unknown(say, f"the dispatch for {architecture} gave {post.said}")

    def tag(self, entry: dict, say: Callable) -> None:
        repo, tip, version = entry["repo"], entry["commit"], entry["version"]

        def reread() -> str:
            if head(self.ask, repo, self.d.bases[repo]["branch"]) != tip:
                return f"the tip of {repo} moved after the fetch"
            return (entry["path"] == "candidate" and reread_keyed(entry, self.ask)) or reread_tag(entry, self.ask)

        post = self.write(say, reread, lambda guard: tag(guard, self.repositories, repo, version, tip))
        if post is None:
            return
        ref = _read(self.ask, f"repos/{repo}/git/ref/tags/{version}")
        outcome = tagged(post, ref, tip)
        if outcome == "tagged":
            say("tagged", f"{version} on {tip[:12]}")
        elif outcome == "not tagged":
            say("refused", f"GitHub refused the tag {version}: {_gave(post)}")
        else:
            now = _at(ref.body, "object", "sha") if ref.status == 200 else None
            self.unknown(say, f"the tag {version} gave {post.said}; the tag read gave {_gave(ref)}, {str(now)[:12]}")

    def publish(self, entry: dict, say: Callable) -> None:
        repo, tip, version = entry["repo"], entry["commit"], entry["version"]
        found: dict = {}

        def reread() -> str:
            if _tag_at(self.ask, repo, version) != tip:
                return f"{version} is not on {tip[:12]}"
            why, found["id"] = reread_draft(entry, self.ask)
            return why

        patch = self.write(say, reread, lambda guard: publish(guard, self.repositories, repo, found["id"]))
        if patch is None:
            return
        release = _read(self.ask, f"repos/{repo}/releases/{found['id']}")
        outcome = published(patch, release, version)
        if outcome == "not published":
            say("refused", f"GitHub refused the publish of {version}: {_gave(patch)}")
            return
        if outcome != "published":
            self.unknown(say, f"the publish of {version} gave {patch.said}; the release read gave {_gave(release)}, "
                              f"draft {_at(release.body, 'draft')}")
            return
        try:
            why = assets_equal(_pages(self.ask, f"repos/{repo}/releases/{found['id']}/assets?"), entry["assets"])
        except ValueError as exc:
            say("unread", f"{version} is published and its assets cannot be read: {exc}")
            return
        if why:
            say("failed", f"{version} is published and its assets differ: {why}")
        else:
            say("published", f"{version} with {len(entry['assets'])} assets")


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
