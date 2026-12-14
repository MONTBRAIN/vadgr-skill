"""A world for the compute job's tests: clones of the documents, the skill and one product, with the
control and ledger branches, and a stand-in for GitHub that answers the fetch job from them. In the
plain world every gate passes for one product pull request and its open evidence pull request, so a
test changes one input and reads what the decision does with it."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from tests.control_support import host, host_map
from tests.github_from_git import Clone, GitHubFromGit
from tests.set_one import full_constants
from verify import cells, checks, fetch as F
from verify.cells import ATTRIBUTES, blob
from verify.closure import File
from verify.parts import parse
from verify.record import Record, read
from verify.verdict import Verdict, dump as verdict

DOCS, SKILL, VADGR, STORE = "ORG/docs", "ORG/skill", "ORG/vadgr", "ORG/store"
BOT, OWNER, APP = "vadgr-bot", "the-owner", 77
REPOSITORIES = {"vadgr-docs": DOCS, "vadgr-skill": SKILL, "vadgr": VADGR}
RECORDED = ("bypass_actors", "collaborators", "members_cannot_create", "fork_workflows_read_only", "store_actions_off",
            "secretless_trusts", "tailnet_copy_rule", "tailnet_host_policy", "agent_login_connectors_off")
SETTINGS = {"schema": 1, "owner": OWNER, "docs": DOCS, "store": STORE, "skill": SKILL, "products": [VADGR],
            "recorded": {key: "2026-12-01" for key in RECORDED}}
HOSTS = host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099)), host("vadgr-linux-01", "m2", "linux", (20000, 20099))])
NOW = "2026-12-20T00:00:00Z"
PLAN = """# Plan

## Where each repo is now

| Status | `vadgr` |
|---|---|
| Released | `0.6.0` |

## Phase 4: Fourth

### The iterations in this phase

| # | `vadgr` | `vadgr-computer-use` | `vadgr-mobile` |
|---|---|---|---|
| 1 | `0.6.0` | - | - |
| 2 | `0.7.0` | - | - |

# Decisions

None yet.
"""
PATCHES = "| Patch | Repo | Phase | Found by | What it fixed |\n|---|---|---|---|---|\n"
RUNBOOK = """# 0.7.0 - x: e2e runbook

## Part A: the install

| # | Precondition | Goal | Expected | Status |
|---|---|---|---|---|
| A1 | fresh | install it | it is there | pass |

## Per-OS results

| Part | Windows | Linux | macOS | WSL |
|---|---|---|---|---|
| Part A | pass | not-needed: windows only | not-needed: windows only | not-needed: windows only |
"""
OWNERS = f"* @{OWNER}\n"
OPEN = "pulls?state=open&base=main&sort=created&direction=asc&"
ALL = "pulls?state=all&sort=created&direction=desc&"
FOLDER = "e2e_evidence/vadgr-0.7.0/"
LOG = "the windows run passed\n"
MODE_B = {"schema": 1, "mode": "B", "since": "2026-12-01T00:00:00Z"}


def owner_files(**changes) -> dict:
    files = {"constants.json": json.dumps(full_constants(repositories=REPOSITORIES)), "hosts.json": json.dumps(HOSTS),
             "authority/settings.json": json.dumps(SETTINGS), "authority/mode.json": json.dumps(MODE_B),
             "README.md": "the owner's branch\n"}
    for path, value in changes.items():
        if value is None:
            files.pop(path, None)
        else:
            files[path] = value
    return files


def line(host_id: str, kind: str, body: dict, n: int, at: str = "2026-12-10T00:00:00Z") -> str:
    return json.dumps({"schema": 1, "id": f"{host_id}-{kind}-{n}", "host": host_id, "kind": kind, "at": at, "body": body},
                      sort_keys=True, separators=(",", ":"))


def item_body(head: str, state: str = "ready", epoch: int = 1, name: str = "x", repo: str = VADGR, iteration: int = 2,
              minor: str = "0.7.0") -> dict:
    return {"item": name, "epoch": epoch, "state": state, "head": head, "from": "proving", "why": "", "phase": 4,
            "iteration": iteration, "repo": repo, "minor": minor}


def ledger_lines(head: str, qualified: str, name: str = "x", log: str = LOG) -> list[str]:
    """An item ready on that head with every cell, closing pass and evidence record its gates read."""
    definition = parse(RUNBOOK).cells[0].definition
    data = log.encode("utf-8")
    evidence = [{"sha256": hashlib.sha256(data).hexdigest(), "blob": blob(data)}]
    out = [line("vadgr-win-01", "item", item_body(head, name=name), 1),
           line("vadgr-win-01", "cell", {"item": name, "platform": "windows", "head": head, "qualified": qualified,
                                         "part": "A", "result": "pass", "definitions": {"A1": definition},
                                         "cells": {"A1": {"result": "pass", "evidence": evidence}}}, 2)]
    for n, platform in enumerate(("linux", "macos", "wsl")):
        out.append(line("vadgr-win-01", "judgement", {"what": "not-needed", "item": name, "part": "A", "platform": platform,
                                                      "why": "windows only"}, 10 + n))
    for n in range(3):
        out.append(line("vadgr-win-01", "closing", {"item": name, "qualified": qualified, "result": "pass", "run": f"r{n}", "ran": {"A1": "pass"}},
                        20 + n))
    return out


def ls_tree(clone: Clone, commit: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(clone.path), "ls-tree", "-r", "-z", commit], capture_output=True, check=True)
    return [r for r in out.stdout.decode("utf-8", "surrogateescape").split("\0") if r]


def files_of(clone: Clone, commit: str) -> dict:
    """The commit's files as the record gives them, by mode and blob id, no bytes."""
    out = {}
    for row in ls_tree(clone, commit):
        meta, _, path = row.partition("\t")
        mode, _, sha = meta.split()
        out[path] = File(mode, None, sha)
    return out


def check_run(name: str, app: int, head: str, conclusion: str = "success", summary: str | None = None, id_: int = 1,
              status: str = "completed") -> dict:
    return {"id": id_, "name": name, "status": status, "conclusion": conclusion if status == "completed" else None,
            "app": {"id": app}, "head_sha": head, "completed_at": "2026-12-19T00:00:00Z" if status == "completed" else None,
            "output": {"title": "", "summary": summary, "text": None}}


def open_pull(number: int, head: str, ref: str, login: str = BOT, created: str = "2026-12-15T00:00:00Z") -> dict:
    return {"number": number, "user": {"login": login}, "base": {"ref": "main"}, "title": "t", "body": "b",
            "head": {"ref": ref, "sha": head, "repo": {"full_name": "fork/x"}}, "created_at": created}


class World:
    """The clones and the stand-in. `docs`, `skill` and `product` are the clones; `head` is the
    product pull request's head on `vadgr/4.2/x` and `evidence` the documents' head on the same
    branch, with the item's evidence."""

    def __init__(self, root: Path, tip_files: dict | None = None):
        self.root = Path(root)
        self.docs = Clone(self.root / "docs")
        self.docs.files = {"PLANS.md": PLAN, "general/PATCHES.md": PATCHES, "README.md": "docs\n", "CODEOWNERS": OWNERS}
        self.docs_start = self.docs.commit(message="start", when="2026-12-09T00:00:00Z")
        self.docs_tip = self.docs.commit(message="docs", when="2026-12-10T00:00:00Z")
        self.skill = Clone(self.root / "skill")
        self.skill.files = {"SKILL.md": "skill\n", "CODEOWNERS": OWNERS, "verify/__init__.py": "", "oracle/__init__.py": ""}
        self.skill_tip = self.skill.commit(message="skill")
        self.skill_head = self.skill.commit({"SKILL.md": "skill, better\n"}, "better", branch="vadgr-win-01/better",
                                            parents=[self.skill_tip])
        self.product = Clone(self.root / "vadgr")
        self.c1 = self.product.commit({"README.md": "vadgr\n", "src/a.rs": "0\n", "CODEOWNERS": OWNERS,
                                       "E2E/0.7.0/e2e.md": RUNBOOK}, "first", "2026-12-01T00:00:00Z")
        self.product.tag("v0.6.0", self.c1)
        self.tip = self.product.commit({"src/a.rs": "1\n", **(tip_files or {})}, "second", "2026-12-06T00:00:00Z")
        self.head = self.product.commit({"src/a.rs": "2\n"}, "x", "2026-12-15T00:00:00Z", parents=[self.tip],
                                        branch="vadgr/4.2/x")
        self.product.files = dict(self.product.files)
        self.evidence = self.evidence_head("x")
        self.qualified = cells.qualified(ls_tree(self.product, self.head))
        self.control(owner_files())
        self.ledger(ledger_lines(self.head, self.qualified))

    # -- the branches -----------------------------------------------------------------------------

    def evidence_head(self, name: str, folder: str = FOLDER, log: str = LOG, branch: str | None = None) -> str:
        kept = dict(self.docs.files)
        try:
            return self.docs.commit({f"{folder}.gitattributes": ATTRIBUTES.decode(), f"{folder}windows/run.log": log},
                                    f"evidence {name}", "2026-12-16T00:00:00Z", parents=[self.docs_tip],
                                    branch=branch or f"vadgr/4.2/{name}")
        finally:
            self.docs.files = kept

    def product_head(self, name: str, changes: dict, parents: list | None = None) -> str:
        kept = dict(self.product.files)
        try:
            return self.product.commit(changes, name, "2026-12-15T00:00:00Z", parents=parents or [self.tip],
                                       branch=f"vadgr/4.2/{name}")
        finally:
            self.product.files = kept

    def control(self, files: dict) -> str:
        kept = dict(self.docs.files)
        try:
            self.docs.files = dict(files)
            return self.docs.commit(message="owner", parents=[], branch="control")
        finally:
            self.docs.files = kept

    def ledger(self, lines_: list[str], by_host: dict | None = None) -> str:
        kept = dict(self.docs.files)
        try:
            files = {"README.md": "the ledger\n"}
            for host_id, rows in (by_host or {"vadgr-win-01": lines_}).items():
                files[f"hosts/{host_id}/records.jsonl"] = "".join(r + "\n" for r in rows)
            self.docs.files = files
            return self.docs.commit(message="records", parents=[], branch="ledger")
        finally:
            self.docs.files = kept

    # -- what GitHub says -------------------------------------------------------------------------

    def digests(self, clone: Clone, tip: str, head: str, evidence_at: tuple | None) -> tuple[str, str]:
        diff = checks.diff_digest(files_of(clone, tip), files_of(clone, head))
        if evidence_at is None:
            return diff, checks.evidence_digest({}, "")
        commit, folder = evidence_at
        return diff, checks.evidence_digest(files_of(self.docs, commit), folder)

    def passed(self, clone: Clone, tip: str, head: str, evidence_at: tuple | None, verdict_: str = "pass") -> list:
        diff, evidence = self.digests(clone, tip, head, evidence_at)
        summary = verdict(Verdict(verdict_, "claude-fable-5-2", diff, evidence, "9" * 64,
                                  ("diff",) if verdict_ == "fail" else ()))
        return [check_run("test", 1, head), check_run("review", APP, head, "success" if verdict_ == "pass" else "failure",
                                                      summary, id_=2)]

    def github(self, kind: type = GitHubFromGit) -> GitHubFromGit:
        """The stand-in, of that kind: the product pull request #5 and its evidence pull request #9
        open, both green and reviewed, the release of 0.6.0, and every branch's rules naming the
        review app."""
        gh = kind({DOCS: (self.docs.path, "main"), SKILL: (self.skill.path, "main"), VADGR: (self.product.path, "main")})
        rules = [{"type": "required_status_checks",
                  "parameters": {"required_status_checks": [{"context": "review", "integration_id": APP}]}}]
        for full in (DOCS, SKILL, VADGR):
            gh.fixture[f"repos/{full}/rules/branches/main"] = rules
        gh.lists[f"repos/{VADGR}/releases?"] = [{"tag_name": "v0.6.0", "draft": False, "prerelease": False,
                                                "published_at": "2026-12-02T00:00:00Z", "body": "notes"}]
        self.open(gh, VADGR, 5, self.head, "vadgr/4.2/x", self.tip, evidence_at=(self.evidence, FOLDER))
        self.open(gh, DOCS, 9, self.evidence, "vadgr/4.2/x", self.docs_tip, evidence_at=(self.evidence, FOLDER))
        return gh

    def open(self, gh: GitHubFromGit, full: str, number: int, head: str, ref: str, tip: str, evidence_at: tuple | None = None,
             login: str = BOT, verdict_: str = "pass", parent: str | None = None) -> None:
        """One open pull request, green, reviewed over its digests, with its commits."""
        clone = {DOCS: self.docs, SKILL: self.skill, VADGR: self.product}[full]
        gh.lists.setdefault(f"repos/{full}/{OPEN}", []).append(open_pull(number, head, ref, login))
        gh.lists[f"repos/{full}/pulls/{number}/commits?"] = [{"sha": head, "parents": [{"sha": parent or tip}]}]
        gh.checks[f"repos/{full}/commits/{head}/check-runs?"] = self.passed(clone, tip, head, evidence_at, verdict_)

    def fetched(self, gh: GitHubFromGit, store: Path, sha: str | None = None) -> Record:
        env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": sha or self.docs.tip(), "GITHUB_RUN_ID": "7"}
        return read(store, F.fetch(env, store, NOW, get=gh))

    def on(self, clone: Clone, branch: str, changes: dict, parents: list | None = None) -> str:
        """A commit of those changes on a branch of the clone, its files put back at once."""
        kept = dict(clone.files)
        try:
            if parents == []:
                clone.files = {}
            return clone.commit(changes, f"on {branch}", "2026-12-16T00:00:00Z", parents=parents, branch=branch)
        finally:
            clone.files = kept

    def ref(self, clone: Clone, branch: str) -> str | None:
        out = subprocess.run(["git", "-C", str(clone.path), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                             capture_output=True, text=True)
        return out.stdout.strip() or None

    def put_back(self, clone: Clone, branch: str, sha: str | None) -> None:
        if sha is None:
            clone.run("update-ref", "-d", f"refs/heads/{branch}")
        else:
            clone.run("update-ref", f"refs/heads/{branch}", sha)
