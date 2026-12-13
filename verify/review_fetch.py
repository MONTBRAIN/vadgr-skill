"""The fetch job of the review workflow: it finds the one pull request whose review is owed, and
writes what the model is to be given, with the reader app's token.

It reads the API's answers and the owner's files as `verify.fetch` does, and parses nothing that a
host or a pull request can write: the evidence of an item is what its open evidence pull request
changes, taken from two tree listings. Every answer is kept in a folder that ends with the job; the
store it leaves holds the files of one manifest and the manifest, each named by its sha256.

    python -B -m verify.review_fetch --store DIR   prints manifest=<sha256>, then skill=<commit>, or
                                                   nothing when no review is owed or the day's cap
                                                   is reached; exit 1 when a reading fails
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from oracle.answers import PAGE, PAGES
from verify import api, checks, pulls, review
from verify.closure import File
from verify.control import CEILING, LEVELS, ceiling_of
from verify.facts import Facts
from verify.fetch import CONTROL, EVIDENCE, Job
from verify.guard import first_attempt_at_tip, head
from verify.record import Recorder, Spent
from verify.review import Entry, Manifest, Side

INPUT = "review-input"        # the artifact one review's store is uploaded as
LEVEL = "L2"                  # the lowest ceiling at which anything is reviewed
HALT = "HALT"
MOST = 10                     # the listed files may be this many times the prompt's limit, and no more
UNITS_FOR_S = 420             # pull requests are read only in the first 7 of the job's 10 minutes
FOLDER = re.compile(r"e2e_evidence/[A-Za-z0-9_.-]+-([0-9]+\.[0-9]+\.[0-9]+)/")
_SUBMODULE = "160000"
_ENV = ("GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_RUN_ID")
_RUN_ID = re.compile(r"[0-9]{1,18}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z")


class NotOwed(Exception):
    """No review of this pull request now, and why."""


class Listed(NamedTuple):
    files: dict        # {path: File}, the manifest compute's digests are made of
    sizes: dict        # {path: size}; None for a submodule


class Found(NamedTuple):
    pull: pulls.Pull
    name: str                  # the repository's key in the constants
    base: Listed
    head: Listed
    evidence: tuple            # (documents' tip, evidence commit, its Listed, folder), or ()
    diff_digest: str
    evidence_digest: str


def used_today(ask: Callable, docs: str, branch: str, day: str) -> int:
    """How many inputs runs of the documents' own default branch uploaded since the day began.
    GitHub lists artifacts newest first; a first page in another order ends the reading, since the
    pages stop at the first with none of today, or at the last they may ask. One whose run is gone is
    counted."""
    count = 0
    for page in range(1, PAGES + 1):
        path = f"repos/{docs}/actions/artifacts?name={INPUT}&per_page={PAGE}&page={page}"
        body = ask(path).body
        rows = body.get("artifacts") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not all(
                isinstance(r, dict) and type(r.get("created_at")) is str and _TIME.fullmatch(r["created_at"])
                and (r.get("workflow_run") is None or isinstance(r["workflow_run"], dict)) for r in rows):
            raise ValueError("the list of artifacts cannot be read")
        if page == 1 and rows and rows[0]["created_at"] < rows[-1]["created_at"]:
            raise ValueError("the list of artifacts is not newest first")
        today = [r["workflow_run"] for r in rows if r.get("name") == INPUT and r["created_at"][:10] >= day]
        count += sum(1 for run in today if not run or (
            run.get("head_branch") == branch and run.get("head_repository_id") == run.get("repository_id")))
        if len(rows) < PAGE or not today:
            break
    return count


class ReviewJob(Job):
    def __init__(self, rec: Recorder, docs: str, day: str):
        super().__init__(rec, docs)
        self.day = day

    def stopped(self) -> str:
        """Why the owner's files allow no review now, or ""."""
        tree = self.commit_tree(self.docs, head(self.rec.ask, self.docs, CONTROL))
        if any(path == HALT for path, *_ in tree):
            return "HALT"
        text = self.owner_files.get(CEILING)
        try:
            level = ceiling_of(None if text is None else text.decode("utf-8")).level
        except UnicodeDecodeError:
            level = LEVELS[0]
        return f"the ceiling is {level}" if LEVELS.index(level) < LEVELS.index(LEVEL) else ""

    def listed(self, full: str, commit: str) -> Listed:
        entries = [e for e in self.commit_tree(full, commit) if e[2] != "tree"]
        return Listed({path: File(mode, None, sha) for path, mode, _, sha, _ in entries},
                      {path: size for path, _, _, _, size in entries})

    def runs(self, full: str, commit: str) -> list:
        """Every `review` check run of a commit. GitHub's default gives only the newest of a name."""
        path = f"repos/{full}/commits/{commit}/check-runs?check_name={checks.REVIEW}&filter=all&"
        out: list = []
        for page in range(1, PAGES + 1):
            body = self.rec.ask(f"{path}per_page={PAGE}&page={page}").body
            rows = body.get("check_runs") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise ValueError(f"{path} cannot be read")
            out += rows
            if len(rows) < PAGE:
                return out
        raise ValueError(f"{path} has more than {PAGES} pages")

    def holds_tip(self, full: str, number: int, commit: str, tip: str) -> list:
        """The commits of a pull request whose head holds the tip."""
        commits = self.rec.listed(f"repos/{full}/pulls/{number}/commits?")
        finding = checks.tip_held(commits, commit, tip)
        if finding is not None:
            raise NotOwed(f"#{number} of {full}: {finding.text}")
        return commits

    def evidence(self, pull: pulls.Pull, kind: str) -> tuple:
        if kind not in ("item", "patch", "evidence"):
            return ()
        tip = self.tip[self.docs]
        commit = pull.head
        if kind != "evidence":
            got = pulls.evidence_commit(pull, [p for p in self.pulls if p.repo == self.docs], tip)
            if isinstance(got, str) or got[1] is None:
                raise NotOwed(got if isinstance(got, str) else "no open evidence pull request")
            commit = got[0]
            self.holds_tip(self.docs, got[1], commit, tip)
        before, after = self.listed(self.docs, tip), self.listed(self.docs, commit)
        folders = {"/".join(path.split("/")[:2]) + "/" for path in _changed(before, after) if path.startswith(EVIDENCE)}
        if len(folders) != 1 or not FOLDER.fullmatch(next(iter(folders))):
            raise NotOwed(f"its evidence changes {len(folders)} folders, or one that names no version")
        return before, commit, after, folders.pop()

    def found(self, pull: pulls.Pull) -> Found:
        """The pull request with its digests when its review is owed; NotOwed when it is not."""
        full, tip = pull.repo, self.tip[pull.repo]
        role = "docs" if full == self.docs else "skill" if full == self.skill else "product"
        kind = pulls.kind(pull, role)
        name = self.names[full]
        app = checks.review_app(Facts(self.rec, self.constants["repositories"]).required(name, self.branch[full]))
        if app is None:
            raise NotOwed("the rules name no review app")
        refused = checks.branch(role, kind)
        if refused is not None:
            raise NotOwed(refused.text)
        commits = self.holds_tip(full, pull.number, pull.head, tip)
        evidence = self.evidence(pull, kind[0])
        base, at = self.listed(full, tip), self.listed(full, pull.head)
        # Neither digest holds these files, so compute would take a pass that never saw them.
        if kind[0] != "evidence" and any(path.startswith(EVIDENCE) for path in _changed(base, at)):
            raise NotOwed(f"it changes {EVIDENCE}, which only an evidence pull request may")
        diff = checks.diff_digest(base.files, at.files)
        seen = checks.evidence_digest(evidence[2].files, evidence[3]) if evidence else checks.evidence_digest({}, "")
        rows = {c["sha"]: self.runs(full, c["sha"]) for c in commits}
        why = review.owed(rows, app, pull.head, diff, seen, self.constants["review_error_retries"], self.day)
        if why:
            raise NotOwed(why)
        return Found(pull, name, base, at, evidence, diff, seen)

    # -- the files --------------------------------------------------------------------------------

    def entries(self, found: Found) -> list[tuple[str, str, str, Listed | None, Listed | None]]:
        """(section, path, repository, before, after) of each file the model is to be given."""
        full = found.pull.repo
        out = [("rules", path, full, None, found.base) for path in sorted(self.constants["policy_documents"].get(found.name, []))
               if path in found.base.files]
        if found.evidence:
            runbook = f"E2E/{FOLDER.fullmatch(found.evidence[3]).group(1)}/e2e.md"
            out += [("runbook", runbook, full, None, found.head)] if runbook in found.head.files else []
        out += [("diff", path, full, found.base, found.head) for path in _changed(found.base, found.head)
                if not path.startswith(EVIDENCE)]
        if found.evidence:
            before, _, after, _ = found.evidence
            out += [("evidence", path, self.docs, before, after) for path in _changed(before, after)
                    if path.startswith(EVIDENCE)]
        return out

    def side(self, full: str, path: str, at: Listed | None, kept: dict | None) -> Side | None:
        """One side of a file, its bytes in `kept` by their sha256; with no `kept`, its listing alone."""
        if at is None or path not in at.files:
            return None
        file = at.files[path]
        if file.mode == _SUBMODULE:
            data = f"the submodule commit {file.blob}\n".encode("ascii")
        elif kept is None:
            return Side(file.mode, file.blob, None, at.sizes[path])
        else:
            data = self.rec.blob(full, file.blob)
        digest = hashlib.sha256(data).hexdigest()
        if kept is not None:
            kept[digest] = data
        return Side(file.mode, file.blob, digest, len(data))

    def manifest(self, found: Found, run: int, kept: dict) -> Manifest:
        """The manifest of a pull request, with the bytes of its files in `kept`."""
        rows = self.entries(found)
        limit = self.constants["review_input_limit_bytes"]
        size = sum(at.sizes[path] or 0 for _, path, _, *both in rows for at in both if at is not None and path in at.files)
        stop = "input" if size > MOST * limit else None
        entries = tuple(Entry(section, path, *(self.side(full, path, at, None if stop else kept) for at in (before, after)))
                        for section, path, full, before, after in rows)
        return Manifest(run, self.tip[self.skill], self.constants["review_tool"], limit, self.constants["repositories"],
                        found.pull.repo, found.pull.number, found.pull.head, self.tip[found.pull.repo], found.diff_digest,
                        found.evidence_digest, stop, entries)


def _changed(before: Listed, after: Listed) -> list[str]:
    """The paths whose mode or blob differs between two commits, in one order."""
    return sorted(p for p in set(before.files) | set(after.files) if before.files.get(p) != after.files.get(p))


def fetch(env: Mapping[str, str], store: Path, asked: Path, now: str, get: Callable = api.get,
          clock: Callable[[], float] = time.monotonic, say: Callable[[str], Any] = lambda text: None) -> tuple[str, str] | None:
    """The manifest's sha256 and the skill commit of the first owed review, its files in the store;
    None when there is none."""
    until = clock() + UNITS_FOR_S
    rec = Recorder(asked, get, clock)
    if not first_attempt_at_tip(env, rec.ask):
        return None
    if not _RUN_ID.fullmatch(env.get("GITHUB_RUN_ID") or "") or int(env["GITHUB_RUN_ID"]) == 0:
        raise ValueError("GITHUB_RUN_ID is not a whole number above 0")
    job = ReviewJob(rec, env["GITHUB_REPOSITORY"], now[:10])
    job.control()
    why = job.stopped()
    if why:
        say(f"no review: {why}")
        return None
    used, cap = used_today(rec.ask, job.docs, job.branch[job.docs], job.day), job.constants["review_daily_cap"]
    if used >= cap:
        say(f"no review: {used} inputs today, and the cap is {cap}")
        return None
    job.repositories()
    job.considered()
    for pull in job.pulls:
        what = f"#{pull.number} of {pull.repo}"
        try:
            kept: dict[str, bytes] = {}
            with rec.unit(until):
                manifest = job.manifest(job.found(pull), int(env["GITHUB_RUN_ID"]), kept)
                data = review.write(manifest)
        except NotOwed as no:
            say(f"{what} is owed no review: {no}")
        except Spent as spent:
            say(f"{what} is not read whole: {spent.limit}")
        except ValueError as exc:
            say(f"{what} cannot be read: {exc}")
        else:
            digest = hashlib.sha256(data).hexdigest()
            store.mkdir(parents=True, exist_ok=True)
            for name, stored in {**kept, digest: data}.items():
                (store / name).write_bytes(stored)
            return digest, manifest.skill
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.review_fetch")
    parser.add_argument("--store", type=Path, required=True)
    args = parser.parse_args(argv)
    env = {name: os.environ.get(name, "") for name in _ENV}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with tempfile.TemporaryDirectory() as asked:
            got = fetch(env, args.store, Path(asked), now, say=lambda text: print(text, file=sys.stderr))
    except ValueError as exc:
        print(f"the fetch failed: {exc}", file=sys.stderr)
        return 1
    if got is not None:
        print(f"manifest={got[0]}")
        print(f"skill={got[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
