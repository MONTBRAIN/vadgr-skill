"""The fetch job of the verifying workflow: it asks GitHub every question the compute job and the
oracle need, with the reader app's token, and writes one record of the questions and answers.

It parses no file an agent can write. It reads the API's answers, and three files of the control
branch that only the owner writes, each with the validator its hosts use. A question is built only
from a whole number, an object id, a repository the constants name, a release tag, a default
branch GitHub gives in the branch pattern, or a fixed literal; whether to ask also depends on a
login equal to the machine account, a path or branch of a fixed full pattern, a time against the
oracle's start, and, for a candidate run, a field equal to an object id the run read and a title of
a fixed literal joined with that id and an architecture. Every other file it reads it stores
without reading. It asks a superset of the
oracle's and the mode's questions instead of running them, and pages each list with the oracle's
own helpers, so the compute job's replay fails closed on any question the record lacks.

The questions of the whole run come first: the documents' tip and the oracle with the rows of the
release path in every run, then the mode when a pull request is considered. Then each repository's
base and each considered pull request is read as a unit with a budget of its own. A
unit that passes it, or meets a reading error, stops; the record names its pull requests as not
fetched whole, and the run goes on. Of each tree a unit reads only the blobs `chosen` names; the
rest stay in the manifest by path, mode and blob id.

    python -B -m verify.fetch --store DIR      prints record=<sha256>, then skill=<the record's skill>;
                                               exit 1 when a reading fails
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from oracle import signals
from oracle.answers import PAGE, PAGES
from oracle.plans import RULING
from oracle.read import PATCH_LOG
from oracle.signals import START, Line, Repo
from verify import api, closure, pulls, registries, runbooks
from verify.candidates import ARCHITECTURES, WORKFLOW, first_keyed
from verify.control import settings, validate_constants, validate_hosts
from verify.facts import wanted
from verify.guard import default_branch, first_attempt_at_tip, head
from verify.record import Recorder, Spent, read
from verify.records import is_host_id
from verify.replay import Replay, history, listing

CONSTANTS, HOSTS, SETTINGS = "constants.json", "hosts.json", "authority/settings.json"
OWNER_FILES = (CONSTANTS, HOSTS, SETTINGS, "authority/ceiling.json", "authority/mode.json")
CONTROL, LEDGER = "control", "ledger"
EVIDENCE = "e2e_evidence/"
_CANDIDATE = WORKFLOW
_ENV = ("GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_RUN_ID")
ITEM = re.compile(r"\Avadgr/([0-9]+)\.([0-9]+)/(.+)\Z")     # the oracle's and the mode's iteration branch
_RUN_ID = re.compile(r"[0-9]{1,18}")
_OWNERS_FILES = ("CODEOWNERS", "docs/CODEOWNERS")
_LINK = "120000"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
UNITS_FOR_S = 1200          # units are read only in the first 20 minutes from the check


class Ended(Exception):
    """The run ends with no record, and that is no failure."""


def chosen(name: str, path: str, mode: str, constants: dict) -> bool:
    """Whether the fetch job reads a blob of a considered tree: a path a reader names, or a file the
    closure could run. `name` is the repository's key in the constants. Only the listing's fields and
    the owner's values decide; no file is parsed."""
    if path.startswith(EVIDENCE):
        return False
    register, plan = constants["decision_register"], constants["plan"]
    named = (path.startswith(".github/") or path in _OWNERS_FILES or runbooks.PATH.fullmatch(path) is not None
             or path in constants["policy_documents"].get(name, [])
             or (name == register["repo"] and path == register["path"])
             or (name == plan["repo"] and path in (plan["plans"], plan["progress"], PATCH_LOG))
             or (name == constants["gate_repository"] and path in registries.TABLE)
             or any(path == entry or (entry.endswith("/") and path.startswith(entry))
                    for entry in constants["set_one_code"].get(name, [])))
    if named:
        return True
    if mode == _LINK:             # the closure refuses a link unread, so only a path above reads one
        return False
    return path.translate(_ASCII_LOWER).endswith(closure.RUNNABLE) or mode == closure.EXECUTABLE


def _field(obj: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(obj, dict) or key not in obj:
            raise ValueError(f"an answer has no {'.'.join(keys)}")
        obj = obj[key]
    return obj


def _object(value: Any) -> str:
    if type(value) is not str or not api.COMMIT.fullmatch(value):
        raise ValueError("an object id that is not 40 lower-case hexadecimal characters")
    return value


def _number(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("a number that is not a whole number above 0")
    return value


def _ok(answer: Any, path: str) -> Any:
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    return answer.body


class Job:
    def __init__(self, rec: Recorder, docs: str):
        self.rec, self.docs = rec, docs
        self.branch: dict[str, str] = {docs: default_branch(rec.ask, docs)}
        self.tip: dict[str, str] = {docs: head(rec.ask, docs, self.branch[docs])}
        self.got: set[tuple[str, str]] = set()        # (repository, blob id) of every blob read
        self.pulls: list[pulls.Pull] = []

    # -- trees ----------------------------------------------------------------------------------

    def commit_tree(self, full: str, commit: str) -> list:
        path = f"repos/{full}/git/commits/{_object(commit)}"
        return self.listing(full, _object(_field(_ok(self.rec.ask(path), path), "tree", "sha")))

    def listing(self, full: str, tree: str) -> list:
        path = f"repos/{full}/git/trees/{_object(tree)}?recursive=1"
        return listing(self.rec.ask(path).body, f"the tree {tree[:12]} of {full}")

    def blob(self, full: str, sha: str) -> bytes:
        data = self.rec.blob(full, sha)
        self.got.add((full, sha))
        return data

    def read_chosen(self, full: str, commit: str) -> None:
        """A commit's tree, then the blobs `chosen` names that no unit read yet: reserved first by
        their count and listed sizes, so a unit that cannot hold them asks none. The id fixes a
        blob's size, so a size the listing gives wrong fails the unit."""
        name = self.names[full]
        todo: dict[str, int] = {}
        for path, mode, kind, sha, size in self.commit_tree(full, commit):
            if kind == "blob" and (full, sha) not in self.got and chosen(name, path, mode, self.constants):
                if todo.setdefault(sha, size) != size:
                    raise ValueError(f"the blob {sha[:12]} of {full} is listed with two sizes")
        self.rec.reserve(len(todo), sum(todo.values()))
        for sha, size in todo.items():
            if len(self.blob(full, sha)) != size:
                raise ValueError(f"the blob {sha[:12]} of {full} is not the size its listing gives")

    def by_path(self, full: str, commit: str, paths: tuple) -> dict[str, bytes]:
        """The blobs at those fixed paths of a commit's tree; a path absent from it is not asked."""
        return {path: self.blob(full, sha) for path, _, kind, sha, _ in self.commit_tree(full, commit)
                if kind == "blob" and path in paths}

    # -- the owner's files, the repositories, the ledger ----------------------------------------

    def control(self) -> None:
        commit = head(self.rec.ask, self.docs, CONTROL)
        files = self.by_path(self.docs, commit, OWNER_FILES)
        if CONSTANTS not in files or HOSTS not in files:
            raise ValueError("the control branch lacks constants.json or hosts.json")
        try:
            constants = json.loads(files[CONSTANTS].decode("utf-8"))
            hosts = json.loads(files[HOSTS].decode("utf-8"))
            text = files[SETTINGS].decode("utf-8") if SETTINGS in files else None
        except (ValueError, RecursionError):
            raise ValueError("an owner's file of the control branch is not JSON") from None
        problems = validate_constants(constants) + validate_hosts(hosts)
        found, reasons = settings(text)
        if problems or found is None or reasons:
            raise ValueError("the owner's files refuse: " + "; ".join(problems + reasons))
        self.constants, self.settings, self.machine = constants, found, hosts["machine_account"]
        self.owner_files = files
        self.names = {full: name for name, full in constants["repositories"].items()}

    def repositories(self) -> None:
        named = set(self.constants["repositories"].values())
        self.skill, self.products = self.settings["skill"], list(self.settings["products"])
        if self.settings["docs"] != self.docs or any(r not in named for r in (self.docs, self.skill, *self.products)):
            raise ValueError("the settings name a repository the constants do not, or other documents")
        for full in (self.skill, *self.products):
            self.branch[full] = default_branch(self.rec.ask, full)
            self.tip[full] = head(self.rec.ask, full, self.branch[full])

    def ledger(self) -> None:
        for path, _, kind, sha, _ in self.commit_tree(self.docs, head(self.rec.ask, self.docs, LEDGER)):
            parts = path.split("/")
            if kind == "blob" and len(parts) == 3 and parts[0] == "hosts" and is_host_id(parts[1]) \
                    and parts[2] == "records.jsonl":
                self.blob(self.docs, sha)

    # -- the pull requests ----------------------------------------------------------------------

    def considered(self) -> list[tuple[str, int, str]]:
        self.pulls = []
        for full in (self.docs, self.skill, *self.products):
            base = self.branch[full]
            rows = self.rec.listed(f"repos/{full}/pulls?state=open&base={base}&sort=created&direction=asc&")
            self.pulls += [pulls.Pull(full, number, head, ref, len(self.pulls) + n)
                           for n, (number, head, ref) in enumerate(pulls.considered(rows, self.machine, base))]
        return [(p.repo, p.number, p.head) for p in self.pulls]

    def cut(self, path: str, field: str | None = None) -> None:
        """Pages of a list to a short page; past page 20 a list read by a field, of check runs or of
        artifacts, fails, and any other is cut."""
        for page in range(1, PAGES + 1):
            body = self.rec.ask(f"{path}per_page={PAGE}&page={page}").body
            rows = body.get(field) if field and isinstance(body, dict) else body
            if not isinstance(rows, list):
                raise ValueError(f"{path} cannot be read")
            if len(rows) < PAGE:
                return
        if field is not None:
            raise ValueError(f"{path} has more than {PAGES} pages")

    def documents(self) -> None:
        self.by_path(self.docs, self.tip[self.docs], (self.constants["plan"]["plans"], PATCH_LOG))

    # -- the units ------------------------------------------------------------------------------

    def read_unit(self, part: str, full: str, numbers: list[int], body: Callable[[], None]) -> bool:
        """One unit inside its budget; when it stops, each pull request it serves is recorded as not
        fetched whole, and False."""
        try:
            with self.rec.unit(self.until):
                body()
            return True
        except Spent as stop:
            limit = stop.limit
        except ValueError as exc:
            print(f"the {part} of {full} {', '.join(f'#{n}' for n in numbers)} is not fetched whole: {exc}",
                  file=sys.stderr)
            limit = "unreadable"
        for number in numbers:
            self.rec.unfetched(full, number, part, limit)
        return False

    def base(self, full: str) -> None:
        self.read_chosen(full, self.tip[full])
        self.rec.ask(f"repos/{full}/codeowners/errors?ref={self.tip[full]}", statuses=(200, 404))

    def pull(self, full: str, number: int, head: str) -> None:
        self.read_chosen(full, head)
        self.rec.listed(f"repos/{full}/pulls/{number}/commits?")
        for path, how in wanted(self.constants["repositories"], self.names[full], self.branch[full], head, full == self.docs):
            if how is None:
                self.rec.ask(path)
            else:
                self.cut(path, None if how == "cut" else how)
        self.rec.listed(f"repos/{full}/pulls/{number}/reviews?")
        signals.runs(self.rec, full, head_sha=head)

    def units(self, considered: list[tuple[str, int, str]], until: float) -> None:
        """In the order of row 10: each repository's base, then each of its pull requests."""
        self.until = until
        for full in dict.fromkeys(f for f, _, _ in considered):
            pulls = [(number, head) for f, number, head in considered if f == full]
            if self.read_unit("base", full, [n for n, _ in pulls], functools.partial(self.base, full)):
                for number, head in pulls:
                    self.read_unit("head", full, [number], functools.partial(self.pull, full, number, head))

    # -- the oracle and the mode ----------------------------------------------------------------

    def oracle(self, full: str) -> None:
        base, tip = self.branch[full], self.tip[full]
        listed = {_object(_field(c, "sha")) for c in self.rec.listed(f"repos/{full}/commits?sha={tip}&")}
        tags = [(t.get("name"), t.get("commit")) for t in self.rec.listed(f"repos/{full}/tags?")]
        released = [(name, _object(_field(commit, "sha"))) for name, commit in tags
                    if type(name) is str and api.TAG.fullmatch(name)]
        self.rec.listed(f"repos/{full}/releases?")
        for _, commit in released:
            if commit not in listed:
                listed |= {_object(_field(c, "sha")) for c in self.rec.listed(f"repos/{full}/commits?sha={commit}&")}
        repo = Repo(full.rpartition("/")[2], full, f"refs/heads/{base}", "refs/tags/", base)
        known = history(self.rec.held(), full)

        def of(commit: str):
            if commit not in known:
                raise ValueError(f"the commit {commit[:12]} of {full} is in no commit list read")
            return known[commit]

        line = Line(repo, Replay(self.rec.held(), [repo])).since(START)
        tip_tree = self.listing(full, of(tip).tree)
        pulled = dict.fromkeys(line + [c for _, c in released])
        for commit in pulled:
            self.rec.ask(f"repos/{full}/commits/{commit}/pulls")
            self.listing(full, of(commit).tree)
            if of(commit).parents:
                self.listing(full, of(of(commit).parents[0]).tree)
        merged = self.rec.listed(f"repos/{full}/pulls?state=closed&base={base}&sort=updated&direction=desc&",
                                 until=START, by="updated_at")
        for row in merged:
            if type(row.get("merged_at")) is str and row["merged_at"] >= START and _field(row, "base", "ref") == base:
                number = _number(row.get("number"))
                self.rec.listed(f"repos/{full}/pulls/{number}/commits?")
                item = ITEM.fullmatch(str(_field(row, "head", "ref")))
                if item is not None and item.group(3) != "design":
                    self.rec.listed(f"repos/{full}/pulls/{number}/files?")
        for name, _ in released:
            signals.runs(self.rec, full, branch=name)
        candidates = []
        if any(path == _CANDIDATE for path, *_ in tip_tree):
            candidates = signals.runs(self.rec, full, workflow="candidate.yml")
            for run in candidates:
                if run.get("status") == "completed" and _number(run.get("run_attempt")) > 1:
                    self.rec.ask(f"repos/{full}/actions/runs/{_number(run.get('id'))}/attempts/1")
        if tip in pulled:
            self.tip_pull(full, tip)
        for architecture in ARCHITECTURES:
            run = first_keyed(candidates, tip, architecture)
            if run is not None:
                self.cut(f"repos/{full}/actions/runs/{_number(run.get('id'))}/artifacts?", "artifacts")

    def tip_pull(self, full: str, tip: str) -> None:
        """The one pull request of the tip, by its number, and the commit of its head; nothing when
        the tip has no pull request or more than one."""
        path = f"repos/{full}/commits/{tip}/pulls"
        rows = self.rec.ask(path).body
        if not isinstance(rows, list):
            raise ValueError(f"{path} cannot be read")
        if len(rows) == 1:
            number = _number(_field(rows[0], "number"))
            path = f"repos/{full}/pulls/{number}"
            head = _object(_field(_ok(self.rec.ask(path), path), "head", "sha"))
            self.rec.ask(f"repos/{full}/git/commits/{head}")

    def mode(self) -> None:
        for full in (self.docs, *self.products):
            for row in self.rec.listed(f"repos/{full}/pulls?state=all&sort=created&direction=desc&", until=RULING):
                ref = row.get("head", {}).get("ref") if isinstance(row.get("head"), dict) else None
                item = ITEM.fullmatch(ref) if type(ref) is str else None
                if (item is not None and (full != self.docs or item.group(3) == "design")
                        and type(row.get("merged_at")) is str and type(row.get("created_at")) is str
                        and row["created_at"] >= RULING):
                    self.rec.listed(f"repos/{full}/pulls/{_number(row.get('number'))}/reviews?")


def fetch(env: Mapping[str, str], store: Path, now: str, get: Callable = api.get,
          clock: Callable[[], float] = time.monotonic) -> str:
    """Every question, in order, into the store; the record's sha256. Ended when the run is not
    the first attempt at the documents' tip."""
    rec = Recorder(store, get, clock)
    start = clock()
    if not first_attempt_at_tip(env, rec.ask):
        raise Ended("not the first attempt at the documents' tip")
    if not _RUN_ID.fullmatch(env.get("GITHUB_RUN_ID") or ""):
        raise ValueError("GITHUB_RUN_ID is not a whole number")
    docs = env["GITHUB_REPOSITORY"]
    job = Job(rec, docs)
    job.control()
    job.repositories()
    job.ledger()
    considered = job.considered()
    job.documents()
    for full in job.products:
        job.oracle(full)
    if considered:
        job.mode()
        job.units(considered, start + UNITS_FOR_S)
    run = {"repository": docs, "id": int(env["GITHUB_RUN_ID"]), "attempt": 1, "sha": env["GITHUB_SHA"], "started": now}
    return rec.close(run, job.tip[job.skill])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.fetch")
    parser.add_argument("--store", type=Path, required=True)
    args = parser.parse_args(argv)
    env = {name: os.environ.get(name, "") for name in _ENV}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        digest = fetch(env, args.store, now)
        skill = read(args.store, digest).skill     # the commit the later jobs check out
    except Ended:
        return 0
    except ValueError as exc:
        print(f"the fetch failed: {exc}", file=sys.stderr)
        return 1
    print(f"record={digest}")
    print(f"skill={skill}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
