"""The fetch job over a transport stand-in that answers from clones the test builds: the check, the
owner's files, the ledger, the pull requests, the idle run, the choice of questions, and the oracle
and the mode over a replay of the record equal to the same rules over git and the fixture."""

import contextlib
import hashlib
import inspect
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import host, host_map
from tests.github_from_git import Clone, GitHubFromGit
from tests.oracle_record import LocalAnswers
from tests.set_one import full_constants
from tests.support import SKILL_ROOT, discard
from tests.test_verify_api import ApiTests
from tests.test_verify_record import Clock

from oracle.plans import iterations
from oracle.read import Inputs, compute
from oracle import signals as signals_module
from oracle.signals import Repo
from verify import api, fetch as F
from verify import record as record_module
from verify.cells import blob as git_blob
from verify import mode as mode_module
from verify.mode import read_facts
from verify.record import NotFetched, Record, read
from verify.replay import Replay

DOCS, SKILL, VADGR, STORE = "ORG/docs", "ORG/skill", "ORG/vadgr", "ORG/store"
BOT, OWNER = "vadgr-bot", "the-owner"
REPOSITORIES = {"vadgr-docs": DOCS, "vadgr-skill": SKILL, "vadgr": VADGR}
RECORDED = ("bypass_actors", "collaborators", "members_cannot_create", "fork_workflows_read_only", "store_actions_off",
            "secretless_trusts", "tailnet_copy_rule", "tailnet_host_policy", "agent_login_connectors_off")
SETTINGS = {"schema": 1, "owner": OWNER, "docs": DOCS, "store": STORE, "skill": SKILL, "products": [VADGR],
            "recorded": {key: "2026-12-01" for key in RECORDED}}
HOSTS = host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099)), host("vadgr-linux-01", "m2", "linux", (20000, 20099))])
NOW = "2026-12-20T00:00:00Z"
PLAN = """# Plan

## Phase 4: Fourth

### The iterations in this phase

| # | `vadgr` | `vadgr-computer-use` | `vadgr-mobile` |
|---|---|---|---|
| 1 | `0.7.0` | - | - |
| 2 | `0.8.0` | - | - |
"""
PATCHES = "| Patch | Repo | Phase | Found by | What it fixed |\n|---|---|---|---|---|\n"
OPEN = "pulls?state=open&base=main&sort=created&direction=asc&"
CLOSED = "pulls?state=closed&base=main&sort=updated&direction=desc&"
ALL = "pulls?state=all&sort=created&direction=desc&"
REPO = Repo("vadgr", VADGR, "refs/heads/main", "refs/tags/", "main")
HEX = re.compile(r"[0-9a-f]{40}")


def owner_files(**changes) -> dict:
    files = {"constants.json": json.dumps(full_constants(repositories=REPOSITORIES)),
             "hosts.json": json.dumps(HOSTS), "authority/settings.json": json.dumps(SETTINGS),
             "authority/ceiling.json": json.dumps({"schema": 1, "ceiling": "L2", "frozen": False}),
             "authority/mode.json": json.dumps({"schema": 1, "mode": "A", "since": "2026-12-04T00:00:00Z"}),
             "HALT": "", "README.md": "the owner's branch\n"}
    for path, value in changes.items():
        if value is None:
            files.pop(path, None)
        else:
            files[path] = value
    return files


LEDGER = {"hosts/vadgr-win-01/records.jsonl": '{"line": 1}\n', "hosts/old-host-01/records.jsonl": '{"line": 2}\n',
          "hosts/con/records.jsonl": "x\n", "hosts/a/b/records.jsonl": "x\n", "hosts/x/other.json": "x\n",
          "hosts/xy/records.jsonl": "x\n", "README.md": "the ledger\n"}


def build(root: Path, text: str = "") -> dict:
    """The documents with their control and ledger branches, the skill and one product, every file
    and message ending in `text`; the ids of what the tests name."""
    out = {}
    docs = Clone(root / "docs")
    docs.files = {"PLANS.md": PLAN + text, "general/PATCHES.md": PATCHES + text, "README.md": "docs\n" + text,
                  "e2e_evidence/vadgr-0.7.0/.gitattributes": "* -text\n", "e2e_evidence/vadgr-0.7.0/run.log": "ok\n" + text}
    out["docs_tip"] = docs.commit(message="docs" + text)
    docs.files = owner_files()
    out["control"] = docs.commit(message="owner" + text, parents=[], branch="control")
    docs.files = {k: v + text for k, v in LEDGER.items()}
    out["ledger"] = docs.commit(message="records" + text, parents=[], branch="ledger")
    skill = Clone(root / "skill")
    skill.files = {"SKILL.md": "skill\n" + text}
    out["skill"] = skill.commit(message="skill" + text)
    v = Clone(root / "vadgr")
    out["c1"] = v.commit({"README.md": "vadgr\n" + text, "src/a.rs": "0\n" + text}, "first" + text, "2026-11-01T00:00:00Z")
    v.tag("v0.1.0", out["c1"])
    out["c2"] = v.commit({"src/a.rs": "1\n" + text}, "a (#3)" + text, "2026-12-06T01:00:00Z")
    out["c3"] = v.commit({"src/a.rs": "2\n" + text}, "quiet" + text, "2026-12-06T03:00:00Z")
    v.tag("v0.6.1", out["c3"])
    out["c4"] = v.commit({"src/a.rs": "1\n" + text}, f"Revert\n\nThis reverts commit {out['c3']}." + text,
                         "2026-12-07T00:00:00Z")
    out["c5"] = v.commit({".github/workflows/candidate.yml": "on: push\n" + text, "sub": ("160000", out["skill"]),
                          "e2e_evidence/vadgr-0.7.0/run.log": "evidence\n" + text}, "candidate" + text, "2026-12-07T05:00:00Z")
    v.tag("v0.7.0", out["c5"], annotated=True)
    v.tag("x-1", out["c1"])
    v.tag("v1.2.3-rc1", out["c2"])
    out["head"] = v.commit({"src/a.rs": "3\n" + text}, "x" + text, "2026-12-08T00:00:00Z", parents=[out["c5"]],
                           branch="vadgr/4.2/x")
    out["clones"] = {DOCS: docs, SKILL: skill, VADGR: v}
    return out


def github(w: dict) -> GitHubFromGit:
    """The stand-in over a world, with the product's history on GitHub: one merged implementation
    pull request, a release, a failed candidate run retried, and a design pull request."""
    gh = GitHubFromGit({full: (clone.path, "main") for full, clone in w["clones"].items()})
    for full in (DOCS, SKILL, VADGR):
        gh.fixture[f"repos/{full}/rules/branches/main"] = []
    gh.fixture[f"repos/{VADGR}/codeowners/errors?ref={w['c5']}"] = (404, {"message": "Not Found"})
    merged = {"number": 3, "merged_at": "2026-12-06T02:00:00Z", "updated_at": "2026-12-06T02:00:00Z",
              "created_at": "2026-12-05T10:00:00Z", "base": {"ref": "main"}, "user": {"login": BOT},
              "head": {"ref": "vadgr/4.1/a", "sha": w["c2"]}, "merge_commit_sha": w["c2"], "title": "a", "body": "the change"}
    gh.lists[f"repos/{VADGR}/{CLOSED}"] = [merged]
    gh.lists[f"repos/{VADGR}/pulls/3/commits?"] = [{"sha": w["c2"], "commit": {"message": "a"}}]
    gh.lists[f"repos/{VADGR}/pulls/3/files?"] = [{"filename": "src/a.rs"}]
    gh.fixture[f"repos/{VADGR}/commits/{w['c2']}/pulls"] = [merged]
    gh.lists[f"repos/{VADGR}/releases?"] = [{"tag_name": "v0.7.0", "draft": False, "prerelease": False,
                                            "published_at": "2026-12-07T06:00:00Z", "body": "notes"}]
    run = {"id": 41, "run_number": 1, "run_attempt": 2, "head_sha": w["c5"], "status": "completed",
           "conclusion": "success", "created_at": "2026-12-07T05:30:00Z", "path": ".github/workflows/candidate.yml",
           "event": "push"}
    gh.runs[f"repos/{VADGR}/actions/workflows/candidate.yml/runs?created=%3E%3D2026-12-05&"] = [run]
    gh.fixture[f"repos/{VADGR}/actions/runs/41/attempts/1"] = {**run, "run_attempt": 1, "conclusion": "failure"}
    design = {"number": 2, "created_at": "2026-12-05T01:00:00Z", "merged_at": "2026-12-05T09:00:00Z",
              "head": {"ref": "vadgr/4.1/design", "sha": w["docs_tip"]}, "title": "design", "body": "b"}
    gh.lists[f"repos/{DOCS}/{ALL}"] = [design]
    gh.lists[f"repos/{DOCS}/pulls/2/reviews?"] = [{"user": {"login": OWNER}, "state": "APPROVED",
                                                  "commit_id": w["docs_tip"], "submitted_at": "2026-12-05T08:00:00Z",
                                                  "body": "fine"}]
    gh.lists[f"repos/{VADGR}/{ALL}"] = [merged]
    gh.lists[f"repos/{VADGR}/pulls/3/reviews?"] = [{"user": {"login": OWNER}, "state": "APPROVED", "commit_id": w["c2"],
                                                   "submitted_at": "2026-12-06T01:30:00Z", "body": "ok"}]
    return gh


def open_pull(w: dict, number: int = 5, login: str = BOT, head: str | None = None, ref: str = "vadgr/4.2/x",
              base: str = "main") -> dict:
    return {"number": number, "user": {"login": login}, "base": {"ref": base}, "title": "x", "body": "y",
            "head": {"ref": ref, "sha": head or w["head"], "repo": {"full_name": "fork/vadgr"}}}


class FetchCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = build(cls.tmp / "world")

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    setUp_api = ApiTests.setUp

    def setUp(self):
        self.setUp_api()
        self.gh = github(self.w)
        seam = mock.patch.object(api, "transport", lambda: self.gh)
        seam.start()
        self.addCleanup(seam.stop)
        self.store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.store)
        self.env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": self.w["docs_tip"],
                    "GITHUB_RUN_ID": "7"}

    def consider(self, full: str = VADGR, **pull) -> None:
        self.gh.lists.setdefault(f"repos/{full}/{OPEN}", []).append(open_pull(self.w, **pull))

    def fetched(self, store: Path | None = None) -> Record:
        store = store or self.store
        return read(store, F.fetch(self.env, store, NOW))

    def asked(self) -> set[str]:
        return set(self.gh.asked)

    def blobs(self, full: str = DOCS) -> set[str]:
        return {p.rpartition("/")[2] for p in self.gh.asked if p.startswith(f"repos/{full}/git/blobs/")}

    def on_branch(self, branch: str, files: dict) -> None:
        """The docs' branch at a new commit of those files, put back after the test."""
        clone = self.w["clones"][DOCS]
        old = clone.tip(branch)
        clone.files = files
        clone.commit(message="changed", parents=[], branch=branch)
        self.addCleanup(clone.run, "update-ref", f"refs/heads/{branch}", old)

    def blob_of(self, text: str) -> str:
        return git_blob(text.encode("utf-8"))

    def head_with(self, changes: dict, name: str) -> str:
        """A commit on the product's tip with those changes, on a branch of its own; the clone's files
        are put back at once."""
        clone = self.w["clones"][VADGR]
        kept = dict(clone.files)
        try:
            return clone.commit(changes, f"head {name}", parents=[self.w["c5"]], branch=f"vadgr/4.2/{name}")
        finally:
            clone.files = kept

    def tree_of(self, commit: str) -> str:
        return self.w["clones"][VADGR].run("rev-parse", commit + "^{tree}")

    def quiet(self, store: Path | None = None, **options) -> tuple[Record, str]:
        """The record of one fetch, and what it printed to its log."""
        store = store or self.store
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            digest = F.fetch(self.env, store, NOW, **options)
        return read(store, digest), err.getvalue()


class CheckTests(FetchCase):
    def run_main(self, env: dict) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = F.main(["--store", str(self.store)])
        return code, out.getvalue()

    def test_attempt_2_ends_the_run_with_no_request(self):
        with self.assertRaises(F.Ended):
            F.fetch({**self.env, "GITHUB_RUN_ATTEMPT": "2"}, self.store, NOW)
        self.assertEqual(self.gh.asked, [])
        self.assertEqual(self.run_main({**self.env, "GITHUB_RUN_ATTEMPT": "2"}), (0, ""))
        self.assertEqual(self.gh.asked, [])

    def test_a_sha_that_is_not_the_tip_ends_the_run_after_row_2_with_exit_0_and_no_record(self):
        code, out = self.run_main({**self.env, "GITHUB_SHA": self.w["c1"]})
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(self.gh.asked, [f"repos/{DOCS}", f"repos/{DOCS}/git/ref/heads/main"])
        for stored in self.store.iterdir():
            self.assertNotIn(b'"schema"', stored.read_bytes())

    def test_a_run_prints_its_record_and_a_failed_reading_exits_1(self):
        code, out = self.run_main(self.env)
        self.assertEqual(code, 0)
        digest = out.splitlines()[0].removeprefix("record=")
        self.assertEqual(out.splitlines()[0], f"record={digest}")
        self.assertEqual(read(self.store, digest).run["sha"], self.w["docs_tip"])
        self.gh.faults[f"repos/{DOCS}"] = [(404, {}), (404, {})]
        self.assertEqual(self.run_main(self.env), (1, ""))

    def test_a_tip_that_names_a_tag_fails(self):
        self.gh.faults[f"repos/{DOCS}/git/ref/heads/main"] = [(200, {"object": {"type": "tag", "sha": self.w["docs_tip"]}})]
        with self.assertRaises(ValueError):
            F.fetch(self.env, self.store, NOW)

    def test_a_404_of_row_1_fails(self):
        self.gh.faults[f"repos/{DOCS}"] = [(404, {"message": "Not Found"})]
        with self.assertRaises(ValueError):
            F.fetch(self.env, self.store, NOW)
        self.assertEqual(self.gh.asked, [f"repos/{DOCS}"])

    def test_a_default_branch_outside_the_pattern_fails(self):
        for branch in ("-x", "a/b", "", 7, None, "a b"):
            with self.subTest(branch=branch):
                self.gh.faults[f"repos/{DOCS}"] = [(200, {"default_branch": branch})]
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                with self.assertRaises(ValueError):
                    F.fetch(self.env, store, NOW)

    def test_a_repository_sha_or_run_id_of_another_shape_fails_before_any_request(self):
        for changes in ({"GITHUB_REPOSITORY": "ORG"}, {"GITHUB_SHA": self.w["docs_tip"][:39]},
                        {"GITHUB_SHA": self.w["docs_tip"].upper()}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                F.fetch({**self.env, **changes}, self.store, NOW)
        self.assertEqual(self.gh.asked, [])
        with self.assertRaises(ValueError):
            F.fetch({**self.env, "GITHUB_RUN_ID": "x"}, self.store, NOW)

    def test_the_check_is_the_one_function_the_act_guard_calls(self):
        self.assertEqual(list(inspect.signature(F.first_attempt_at_tip).parameters), ["env", "ask"])
        self.assertTrue(F.first_attempt_at_tip(self.env, api.get))
        self.assertFalse(F.first_attempt_at_tip({**self.env, "GITHUB_SHA": self.w["c1"]}, api.get))
        self.gh.faults[f"repos/{DOCS}"] = [(404, {})]
        with self.assertRaises(ValueError):
            F.first_attempt_at_tip(self.env, api.get)


class ControlTests(FetchCase):
    def test_the_five_files_are_read_by_blob_id_and_no_other_blob_of_the_control_tree(self):
        self.fetched()
        files = owner_files()
        wanted = {self.blob_of(files[p]) for p in F.OWNER_FILES}
        others = {self.blob_of(files[p]) for p in ("HALT", "README.md")}
        self.assertLessEqual(wanted, self.blobs())
        self.assertEqual(self.blobs() & others, set())

    def test_an_absent_ceiling_and_mode_are_not_asked(self):
        files = owner_files(**{"authority/ceiling.json": None, "authority/mode.json": None})
        self.on_branch("control", files)
        self.fetched()
        self.assertEqual({self.blob_of(owner_files()[p]) for p in ("authority/ceiling.json", "authority/mode.json")}
                         & self.blobs(), set())

    def test_files_the_validators_refuse_end_the_run(self):
        constants = full_constants(repositories=REPOSITORIES)
        bad = (
            {"constants.json": json.dumps({**constants, "python": "three"})},
            {"constants.json": "not json"},
            {"constants.json": None},
            {"hosts.json": json.dumps({**HOSTS, "machine_account": ""})},
            {"hosts.json": None},
            {"authority/settings.json": json.dumps({**SETTINGS, "recorded": {}})},
            {"authority/settings.json": None},
            {"authority/settings.json": json.dumps({**SETTINGS, "products": ["ORG/unnamed"]})},
            {"authority/settings.json": json.dumps({**SETTINGS, "docs": SKILL, "skill": DOCS})},
        )
        for changes in bad:
            with self.subTest(changes=changes):
                self.on_branch("control", owner_files(**changes))
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                with self.assertRaises(ValueError):
                    F.fetch(self.env, store, NOW)

    def test_a_truncated_control_tree_fails(self):
        clone = self.w["clones"][DOCS]
        self.gh.truncated.add(clone.run("rev-parse", "refs/heads/control^{tree}"))
        with self.assertRaises(ValueError):
            F.fetch(self.env, self.store, NOW)


class LedgerTests(FetchCase):
    def test_every_hosts_records_file_is_read_and_no_other(self):
        self.fetched()
        read_ = {self.blob_of(LEDGER[p]) for p in ("hosts/vadgr-win-01/records.jsonl", "hosts/old-host-01/records.jsonl")}
        self.assertLessEqual(read_, self.blobs())
        self.assertEqual({self.blob_of(LEDGER[p]) for p in ("hosts/con/records.jsonl", "hosts/a/b/records.jsonl",
                                                            "hosts/x/other.json", "hosts/xy/records.jsonl", "README.md")}
                         & self.blobs(), set())

    def test_a_blob_of_20_mb_is_read_and_one_of_101_mb_refused(self):
        big = "x" * (20 * 2**20)
        self.on_branch("ledger", {"hosts/vadgr-win-01/records.jsonl": big})
        record = self.fetched()
        self.assertEqual(record.answer(f"repos/{DOCS}/git/blobs/{self.blob_of(big)}", "raw").body, big.encode())
        small = "y\n"
        self.on_branch("ledger", {"hosts/vadgr-win-01/records.jsonl": small})
        self.gh.raw[f"repos/{DOCS}/git/blobs/{self.blob_of(small)}"] = b"y" * (101 * 2**20)
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        with self.assertRaises(ValueError):
            F.fetch(self.env, store, NOW)


class IdleTests(FetchCase):
    UNITS = ("/pulls/5/", "codeowners", "state=all", "/rules/", "/check-runs", "/reviews?", "head_sha=")

    def test_an_idle_run_asks_the_documents_and_the_oracle_and_no_mode_row_and_no_unit(self):
        record = self.fetched()
        self.assertEqual([p for p in self.gh.asked if any(k in p for k in self.UNITS)], [])
        for path in (f"repos/{DOCS}/git/commits/{self.w['docs_tip']}", f"repos/{DOCS}/git/blobs/{self.blob_of(PLAN)}",
                     f"repos/{DOCS}/git/blobs/{self.blob_of(PATCHES)}"):
            self.assertIn(path, self.asked())
        self.assertEqual(record.skill, self.w["skill"])
        self.assertEqual({p for p in self.gh.asked if OPEN in p},
                         {f"repos/{full}/{OPEN}per_page=100&page=1" for full in (DOCS, SKILL, VADGR)})

    def test_one_considered_pull_request_in_any_repository_asks_them_all(self):
        heads = {DOCS: self.w["docs_tip"], SKILL: self.w["skill"], VADGR: self.w["head"]}
        for full in (DOCS, SKILL, VADGR):
            with self.subTest(full=full):
                self.gh = github(self.w)
                self.consider(full, head=heads[full])
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                self.fetched(store)
                asked = self.asked()
                for path in (f"repos/{full}/pulls/5/commits?per_page=100&page=1",
                             f"repos/{full}/codeowners/errors?ref={heads[full] if full != VADGR else self.w['c5']}",
                             f"repos/{VADGR}/commits?sha={self.w['c5']}&per_page=100&page=1",
                             f"repos/{VADGR}/tags?per_page=100&page=1", f"repos/{VADGR}/releases?per_page=100&page=1",
                             f"repos/{VADGR}/{CLOSED}per_page=100&page=1", f"repos/{DOCS}/{ALL}per_page=100&page=1",
                             f"repos/{VADGR}/{ALL}per_page=100&page=1"):
                    self.assertIn(path, asked)


class PullTests(FetchCase):
    def test_only_the_machine_accounts_pull_requests_to_the_default_branch_are_considered_case_ignored(self):
        self.consider(login="Vadgr-BOT")
        self.consider(number=6, login="someone", head=self.w["c4"])
        self.consider(number=7, base="other", head=self.w["c3"])
        self.fetched()
        self.assertIn(f"repos/{VADGR}/pulls/5/commits?per_page=100&page=1", self.asked())
        for number, sha in ((6, self.w["c4"]), (7, self.w["c3"])):
            self.assertNotIn(f"repos/{VADGR}/pulls/{number}/commits?per_page=100&page=1", self.asked())
            self.assertNotIn(f"repos/{VADGR}/git/commits/{sha}", self.asked())

    def test_a_strangers_pull_request_asks_what_an_idle_run_asks(self):
        self.fetched()
        idle = list(self.gh.asked)
        self.gh = github(self.w)
        self.consider(login="someone")
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        self.fetched(store)
        self.assertEqual(self.gh.asked, idle)

    def test_a_number_or_head_of_another_shape_ends_the_run(self):
        for row in ({"number": "5"}, {"number": 0}, {"number": True}, {"number": -1}):
            with self.subTest(row=row):
                self.gh = github(self.w)
                pull = open_pull(self.w)
                pull.update(row)
                self.gh.lists[f"repos/{VADGR}/{OPEN}"] = [pull]
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                with self.assertRaises(ValueError):
                    F.fetch(self.env, store, NOW)
        self.gh = github(self.w)
        self.consider(head=self.w["head"][:39])
        with self.assertRaises(ValueError):
            F.fetch(self.env, self.store, NOW)

    def test_the_head_repository_changes_no_question(self):
        self.consider()
        self.fetched()
        first = self.asked()
        self.gh = github(self.w)
        pull = open_pull(self.w)
        pull["head"]["repo"] = {"full_name": "ORG/skill"}
        self.gh.lists[f"repos/{VADGR}/{OPEN}"] = [pull]
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        self.fetched(store)
        self.assertEqual(self.asked(), first)
        self.assertFalse(any(p.startswith("repos/fork/") for p in first))

    def test_chosen_blobs_are_read_once_each_and_every_other_blob_is_listed_not_read(self):
        self.consider()
        record = self.fetched()
        blobs = [p for p in self.gh.asked if p.startswith(f"repos/{VADGR}/git/blobs/")]
        self.assertEqual(len(blobs), len(set(blobs)))
        constants = full_constants(repositories=REPOSITORIES)
        for commit in (self.w["head"], self.w["c5"]):
            listed = record.answer(f"repos/{VADGR}/git/trees/{self.tree_of(commit)}?recursive=1").body["tree"]
            for entry in listed:
                if entry["type"] != "blob":
                    continue
                with self.subTest(commit=commit, path=entry["path"]):
                    if F.chosen("vadgr", entry["path"], entry["mode"], constants):
                        self.assertIn(entry["sha"], self.blobs(VADGR))
                    else:
                        self.assertNotIn(entry["sha"], self.blobs(VADGR))
        self.assertIn(self.blob_of("on: push\n"), self.blobs(VADGR))
        for text in ("vadgr\n", "3\n", "evidence\n"):
            self.assertNotIn(self.blob_of(text), self.blobs(VADGR))

    def test_the_patch_log_is_chosen_in_the_documents_alone(self):
        constants = full_constants(repositories=REPOSITORIES)
        self.assertEqual([F.chosen(name, "general/PATCHES.md", "100644", constants) for name in ("vadgr-docs", "vadgr")], [True, False])

    def test_every_path_of_wanted_is_asked_and_a_codeowners_404_is_recorded(self):
        self.consider()
        record = self.fetched()
        self.assertIn(f"repos/{VADGR}/rules/branches/main", self.asked())
        self.assertIn(f"repos/{VADGR}/commits/{self.w['head']}/check-runs?per_page=100&page=1", self.asked())
        self.assertEqual(record.answer(f"repos/{VADGR}/codeowners/errors?ref={self.w['c5']}").status, 404)
        self.consider(DOCS, number=8, head=self.w["docs_tip"])
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        self.fetched(store)
        for full in REPOSITORIES.values():
            self.assertIn(f"repos/{full}/releases?per_page=100&page=1", self.asked())

    def test_the_head_ref_is_stored_as_github_reports_it(self):
        self.consider(ref="vadgr-win-01/odd name")
        record = self.fetched()
        rows = record.answer(f"repos/{VADGR}/{OPEN}per_page=100&page=1").body
        self.assertEqual(rows[0]["head"]["ref"], "vadgr-win-01/odd name")

    def test_a_check_run_list_full_at_page_20_cuts_the_pull_request_as_unreadable(self):
        self.consider()
        self.gh.checks[f"repos/{VADGR}/commits/{self.w['head']}/check-runs?"] = [{"name": "x", "app": None}] * 2000
        record, log = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "unreadable")})
        self.assertIn("more than 20 pages", log)


class BlobTests(FetchCase):
    def test_a_body_whose_git_blob_id_differs_fails_the_reading(self):
        files = owner_files()
        self.gh.raw[f"repos/{DOCS}/git/blobs/{self.blob_of(files['hosts.json'])}"] = b"{}"
        with self.assertRaises(ValueError):
            F.fetch(self.env, self.store, NOW)


def canonical(paths: list[str]) -> list[str]:
    """The asked paths with each object id named by its order of first appearance."""
    names: dict[str, str] = {}
    return [HEX.sub(lambda m: names.setdefault(m.group(0), f"<{len(names)}>"), p) for p in paths]


PLANTED = f" Fixes #77, reverts {('0123456789abcdef' * 3)[:40]}, v9.9.9, ORG/other, hosts/abc-01/records.jsonl"


def rewritten(path: str, body):
    """Every text a person writes replaced, with planted numbers, ids, tags, repositories and paths;
    each branch name another of the same pattern class."""
    def walk(value, key=None):
        if isinstance(value, dict):
            return {k: walk(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, key) for v in value]
        if key in ("title", "body", "message", "summary", "text", "description") and isinstance(value, str):
            return "other words" + PLANTED
        if key == "ref" and isinstance(value, str):
            m = re.fullmatch(r"vadgr/[0-9]+\.[0-9]+/(.+)", value)
            if m:
                return f"vadgr/9.9/{'design' if m.group(1) == 'design' else 'other-item'}"
            return value if value == "main" else "another-branch"
        if key == "name" and isinstance(value, str) and "/tags?" in path and not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", value):
            return "another-tag"
        return value
    return walk(body)


class ChoiceTests(FetchCase):
    def run_once(self, gh: GitHubFromGit) -> list[str]:
        self.gh = gh
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        F.fetch(self.env, store, NOW)
        return list(gh.asked)

    def test_no_text_a_person_writes_changes_the_set_of_asked_paths(self):
        plain = github(self.w)
        plain.lists[f"repos/{VADGR}/{OPEN}"] = [open_pull(self.w)]
        first = self.run_once(plain)
        changed = github(self.w)
        changed.lists[f"repos/{VADGR}/{OPEN}"] = [open_pull(self.w)]
        changed.rewrite = rewritten
        second = self.run_once(changed)
        self.assertEqual(sorted(p.encode() for p in set(first)), sorted(p.encode() for p in set(second)))
        self.assertGreater(len(set(first)), 50)

    def test_no_file_content_record_line_or_commit_message_changes_the_questions_but_their_ids(self):
        other = build(self.tmp / "other", text=PLANTED)
        plain = github(self.w)
        plain.lists[f"repos/{VADGR}/{OPEN}"] = [open_pull(self.w)]
        first = self.run_once(plain)
        changed = github(other)
        changed.lists[f"repos/{VADGR}/{OPEN}"] = [open_pull(other)]
        self.env["GITHUB_SHA"] = other["docs_tip"]
        second = self.run_once(changed)
        self.assertEqual(canonical(first), canonical(second))
        self.assertNotEqual(first, second)

    def asked_with(self, change) -> set[str]:
        gh = github(self.w)
        gh.lists[f"repos/{VADGR}/{OPEN}"] = [open_pull(self.w)]
        change(gh)
        return set(self.run_once(gh))

    def test_a_branch_across_the_item_pattern_adds_exactly_the_files_and_reviews_of_that_number(self):
        def merged(ref):
            def change(gh):
                row = {"number": 9, "merged_at": "2026-12-06T05:00:00Z", "updated_at": "2026-12-06T05:00:00Z",
                       "created_at": "2026-12-06T04:00:00Z", "base": {"ref": "main"}, "head": {"ref": ref, "sha": self.w["c3"]},
                       "merge_commit_sha": self.w["c3"]}
                gh.lists[f"repos/{VADGR}/{CLOSED}"] = gh.lists[f"repos/{VADGR}/{CLOSED}"] + [row]
                gh.lists[f"repos/{VADGR}/{ALL}"] = gh.lists[f"repos/{VADGR}/{ALL}"] + [row]
            return change
        plain, item, host_style = (self.asked_with(merged(r)) for r in ("feature", "vadgr/1.2/x", "vadgr-win-01/x"))
        self.assertEqual(item - plain, {f"repos/{VADGR}/pulls/9/files?per_page=100&page=1",
                                        f"repos/{VADGR}/pulls/9/reviews?per_page=100&page=1"})
        self.assertEqual(plain - item, set())
        self.assertEqual(host_style, plain)

    def test_a_tag_outside_the_release_pattern_is_asked_about_by_no_question(self):
        asked = self.asked_with(lambda gh: None)
        self.assertFalse(any("v1.2.3-rc1" in p or "x-1" in p for p in asked))
        self.assertIn(f"repos/{VADGR}/actions/runs?branch=v0.7.0&per_page=100&page=1", asked)

    def test_a_records_path_with_a_valid_host_id_adds_that_one_blob(self):
        before = self.asked_with(lambda gh: None)
        self.on_branch("ledger", {**LEDGER, "hosts/abc-01/records.jsonl": "new\n"})
        after = self.asked_with(lambda gh: None)
        blobs = lambda s: {p for p in s if "/git/blobs/" in p}
        self.assertEqual(blobs(after) - blobs(before), {f"repos/{DOCS}/git/blobs/{self.blob_of('new' + chr(10))}"})
        self.assertEqual(blobs(before) - blobs(after), set())

    def test_moving_a_path_across_a_row_of_the_rule_changes_exactly_that_blobs_question(self):
        def asked_for(path: str, name: str) -> set[str]:
            head = self.head_with({path: "same\n"}, name)
            tree = self.tree_of(head)
            asked = self.asked_with(lambda gh: gh.lists.__setitem__(f"repos/{VADGR}/{OPEN}", [open_pull(self.w, head=head)]))
            return {p.replace(head, "<head>").replace(tree, "<tree>") for p in asked}
        plain, runnable = asked_for("tools/x.txt", "moved-a"), asked_for("tools/x.py", "moved-b")
        self.assertEqual(runnable - plain, {f"repos/{VADGR}/git/blobs/{self.blob_of('same' + chr(10))}"})
        self.assertEqual(plain - runnable, set())

    def test_an_owners_value_that_names_a_path_adds_exactly_that_blobs_question(self):
        control = self.w["clones"][DOCS]
        before = self.asked_with(lambda gh: None)
        noise = {control.tip("control"), control.run("rev-parse", "control^{tree}"),
                 self.blob_of(owner_files()["constants.json"])}
        constants = full_constants(repositories=REPOSITORIES, set_one_code={"vadgr-skill": ["verify/"], "vadgr": ["README.md"]})
        changed = owner_files(**{"constants.json": json.dumps(constants)})
        self.on_branch("control", changed)
        after = self.asked_with(lambda gh: None)
        noise |= {control.tip("control"), control.run("rev-parse", "control^{tree}"), self.blob_of(changed["constants.json"])}
        quiet = lambda paths: {p for p in paths if not any(n in p for n in noise)}
        self.assertEqual(quiet(after) - quiet(before), {f"repos/{VADGR}/git/blobs/{self.blob_of('vadgr' + chr(10))}"})
        self.assertEqual(quiet(before) - quiet(after), set())


class UnitTests(FetchCase):
    """Each base and each pull request read as a unit with its own budget; a unit that stops is
    recorded and the run goes on."""

    def test_a_head_of_1001_new_chosen_blobs_asks_no_blob_and_the_next_unit_starts_at_once(self):
        big = self.head_with({f"tools/n{n}.py": f"{n}\n" for n in range(1001)}, "big")
        self.consider(number=5, head=big)
        self.consider(number=6)
        record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "requests")})
        tree = self.tree_of(big)
        mine = [p for p in self.gh.asked if big in p or tree in p or "/pulls/5/" in p]
        self.assertEqual(mine, [f"repos/{VADGR}/git/commits/{big}", f"repos/{VADGR}/git/trees/{tree}?recursive=1"])
        at = self.gh.asked.index(mine[1])
        self.assertEqual(self.gh.asked[at + 1], f"repos/{VADGR}/git/commits/{self.w['head']}")
        self.assertEqual({self.blob_of(f"{n}\n") for n in range(1001)} & self.blobs(VADGR), set())
        self.assertIn(f"repos/{VADGR}/pulls/6/commits?per_page=100&page=1", self.asked())

    def test_chosen_blobs_whose_listed_sizes_pass_the_bytes_left_are_none_of_them_asked(self):
        texts = [f"# {n}\n" + "x" * 20000 for n in range(3)]
        head = self.head_with({f"tools/b{n}.py": t for n, t in enumerate(texts)}, "bytes")
        self.consider(head=head)
        with mock.patch.object(record_module, "UNIT_BYTES", 30000):
            record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "bytes")})
        self.assertEqual({self.blob_of(t) for t in texts} & self.blobs(VADGR), set())
        self.assertNotIn(f"repos/{VADGR}/pulls/5/commits?per_page=100&page=1", self.asked())
        self.assertIn(self.blob_of("on: push\n"), self.blobs(VADGR))

    def test_a_json_body_past_the_bytes_left_is_not_stored(self):
        head = self.head_with({f"notes/n{n}.txt": f"{n}\n" for n in range(60)}, "listing")
        self.consider(head=head)
        path = f"repos/{VADGR}/git/trees/{self.tree_of(head)}?recursive=1"
        with mock.patch.object(record_module, "UNIT_BYTES", 4000):
            record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "bytes")})
        self.assertIn(path, self.asked())
        self.assertNotIn(path, [r.path for r in record.rows])
        for stored in self.store.iterdir():
            self.assertFalse(stored.read_bytes().startswith(b'{"sha":"' + self.tree_of(head).encode()), stored.name)

    def test_a_retry_that_passes_the_requests_left_stops_the_unit_with_requests(self):
        self.consider()
        with mock.patch.object(record_module, "UNIT_REQUESTS", 7):     # the pull unit's requests exactly
            self.assertEqual(self.quiet()[0].unfetched, {})
            self.gh = github(self.w)
            self.consider()
            last = f"repos/{VADGR}/actions/runs?head_sha={self.w['head']}&per_page=100&page=1"     # the unit's last request
            self.gh.faults[last] = [(502, {"message": "x"})]
            store = Path(tempfile.mkdtemp())
            self.addCleanup(discard, store)
            record, _ = self.quiet(store)
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "requests")})
        self.assertEqual(self.gh.asked.count(last), 1)

    def test_the_clock_at_the_end_cuts_the_next_unit_with_time_and_no_request(self):
        self.consider()
        clock = Clock()

        def later(path, body):
            if "/codeowners/" in path:
                clock.now = float(F.UNITS_FOR_S)
            return body
        self.gh.rewrite = later
        record, _ = self.quiet(clock=clock)
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "time")})
        self.assertIn(f"repos/{VADGR}/codeowners/errors?ref={self.w['c5']}", self.asked())
        self.assertNotIn(f"repos/{VADGR}/git/commits/{self.w['head']}", self.asked())
        self.assertEqual(F.UNITS_FOR_S, 1200)

    def test_a_window_of_0_cuts_every_unit_with_time_and_the_record_is_written(self):
        self.consider()
        self.consider(DOCS, number=8, head=self.w["docs_tip"])
        with mock.patch.object(F, "UNITS_FOR_S", 0):
            record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(DOCS, 8): ("base", "time"), (VADGR, 5): ("base", "time")})
        for path in (f"repos/{DOCS}/codeowners/errors?ref={self.w['docs_tip']}", f"repos/{VADGR}/git/commits/{self.w['c5']}",
                     f"repos/{VADGR}/pulls/5/commits?per_page=100&page=1"):
            self.assertNotIn(path, self.asked())

    def test_a_run_allowance_smaller_than_a_unit_is_run_and_no_over(self):
        self.consider()
        self.consider(DOCS, number=8, head=self.w["docs_tip"])
        self.fetched()
        first = self.gh.asked.index(f"repos/{DOCS}/codeowners/errors?ref={self.w['docs_tip']}")
        self.gh = github(self.w)
        self.consider()
        self.consider(DOCS, number=8, head=self.w["docs_tip"])
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        with mock.patch.object(record_module, "REQUESTS", first):
            record, _ = self.quiet(store)
        self.assertEqual(record.unfetched, {(DOCS, 8): ("base", "run"), (VADGR, 5): ("base", "run")})
        self.assertEqual(len(self.gh.asked), first)

    def test_a_reading_error_cuts_the_unit_as_unreadable_and_the_run_goes_on(self):
        text = "print(1)\n"
        for fault in ("truncated", "404", "other bytes"):
            with self.subTest(fault=fault):
                self.gh = github(self.w)
                head = self.head_with({"tools/u.py": text}, f"unreadable-{fault.replace(' ', '-')}")
                if fault == "truncated":
                    self.gh.truncated.add(self.tree_of(head))
                elif fault == "404":
                    self.gh.faults[f"repos/{VADGR}/git/commits/{head}"] = [(404, {"message": "Not Found"})]
                else:
                    self.gh.raw[f"repos/{VADGR}/git/blobs/{self.blob_of(text)}"] = b"other"
                self.consider(number=5, head=head)
                self.consider(number=6)
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                record, log = self.quiet(store)
                self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "unreadable")})
                self.assertIn(f"repos/{VADGR}/pulls/6/commits?per_page=100&page=1", self.asked())
                self.assertEqual(len(log.splitlines()), 1)
                self.assertIn("not fetched whole", log)

    def test_a_listed_size_other_than_the_bytes_of_its_blob_cuts_the_unit_and_the_next_is_read(self):
        text = "print(2)\n" + "y" * 5000
        for case in ("under", "over", "two sizes"):
            with self.subTest(case=case):
                self.gh = github(self.w)
                head = self.head_with({"tools/s.py": text, "tools/t.py": text}, f"size-{case.replace(' ', '-')}")
                self.consider(number=5, head=head)
                self.consider(number=6)
                tree = self.tree_of(head)
                sha = self.blob_of(text)

                def lying(path, body, tree=tree, sha=sha, case=case):
                    if path == f"repos/{VADGR}/git/trees/{tree}?recursive=1":
                        hits = [e for e in body["tree"] if e.get("sha") == sha]
                        if case == "under":
                            for e in hits:
                                e["size"] = 1
                        elif case == "over":
                            for e in hits:
                                e["size"] += 1
                        else:
                            hits[1]["size"] = 1
                    return body
                self.gh.rewrite = lying
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                record, log = self.quiet(store)
                self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "unreadable")})
                self.assertNotIn(f"repos/{VADGR}/pulls/5/commits?per_page=100&page=1", self.asked())
                self.assertIn(f"repos/{VADGR}/pulls/6/commits?per_page=100&page=1", self.asked())
                self.assertEqual(len(log.splitlines()), 1)
                self.assertIn("not fetched whole", log)

    def test_a_base_cut_names_each_pull_request_of_that_repository_and_asks_no_pull_unit(self):
        self.consider(SKILL, number=7, head=self.w["skill"])
        self.consider(number=5)
        self.consider(number=6, head=self.w["c4"])
        self.gh.faults[f"repos/{VADGR}/git/commits/{self.w['c5']}"] = [(404, {"message": "Not Found"})]
        record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("base", "unreadable"), (VADGR, 6): ("base", "unreadable")})
        for path in (f"repos/{VADGR}/pulls/5/commits?per_page=100&page=1", f"repos/{VADGR}/pulls/6/commits?per_page=100&page=1",
                     f"repos/{VADGR}/git/commits/{self.w['head']}", f"repos/{VADGR}/git/commits/{self.w['c4']}"):
            self.assertNotIn(path, self.asked())
        self.assertIn(f"repos/{SKILL}/pulls/7/commits?per_page=100&page=1", self.asked())

    def test_a_blob_read_by_a_cut_unit_is_taken_by_the_next_one_at_no_request(self):
        shared, bad = "import os\n", "import sys\n"
        first = self.head_with({"a/new.py": shared, "z/bad.py": bad}, "first")
        second = self.head_with({"a/new.py": shared}, "second")
        self.gh.raw[f"repos/{VADGR}/git/blobs/{self.blob_of(bad)}"] = b"other"
        self.consider(number=5, head=first)
        self.consider(number=6, head=second)
        record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "unreadable")})
        self.assertEqual(self.gh.asked.count(f"repos/{VADGR}/git/blobs/{self.blob_of(shared)}"), 1)
        self.assertIn(f"repos/{VADGR}/pulls/6/commits?per_page=100&page=1", self.asked())


class OracleCoverageTests(FetchCase):
    def inputs(self) -> Inputs:
        return Inputs((REPO,), PLAN, PATCHES, NOW, None)

    def test_the_oracle_over_a_replay_equals_the_oracle_over_git_and_github(self):
        self.consider()
        record = self.fetched()
        local = compute(LocalAnswers({"vadgr": self.w["clones"][VADGR].path}, github(self.w)), self.inputs())
        replayed = compute(Replay(record, [REPO]), self.inputs())
        self.assertEqual(replayed, local)
        self.assertEqual(replayed.untimed, local.untimed)
        kinds = {s.split(":")[0] for d in local.defects for s in d.sources}
        self.assertLessEqual({"revert", "quiet-fix", "failed-gate", "patch"}, kinds)

    def test_each_row_removed_fails_the_reading_or_leaves_it_equal(self):
        self.consider()
        record = self.fetched()
        whole = compute(Replay(record, [REPO]), self.inputs())
        failed = 0
        for n in range(len(record.rows)):
            with self.subTest(row=record.rows[n].path):
                less = Record(record.store, record.run, record.skill, record.rows[:n] + record.rows[n + 1:])
                try:
                    got = compute(Replay(less, [REPO]), self.inputs())
                except NotFetched:
                    failed += 1
                    continue
                self.assertEqual(got, whole)
        self.assertGreater(failed, 10)


class ModeCoverageTests(FetchCase):
    def test_the_mode_facts_over_a_replay_equal_those_over_github_with_a_version_unreleased(self):
        self.consider()
        record = self.fetched()
        order = iterations(PLAN)
        replayed = read_facts(Replay(record, [REPO]), OWNER, DOCS, [VADGR], order)
        self.assertEqual(replayed, read_facts(github(self.w), OWNER, DOCS, [VADGR], order))
        self.assertIn(("vadgr", "0.7.0"), replayed.releases)
        self.assertNotIn(("vadgr", "0.8.0"), replayed.releases)
        self.assertEqual({(p.repo, p.number) for p in replayed.pulls}, {("docs", 2), ("vadgr", 3)})


class OrderTests(FetchCase):
    def rank(self, path: str) -> float | None:
        """The row of the table a question belongs to, in the order the job asks the rows; None for a
        commit, tree or blob, which several rows ask. Rows 7 and 8, and 25 and 26, are asked in pairs
        for each repository, so each pair has one rank. The rows of a unit come after the run-wide
        part: the base's code owners errors, then the pull request's commits, the answers of
        `wanted`, its reviews and, last, the runs on its head."""
        tip = self.w["docs_tip"]
        exact = {f"repos/{DOCS}": 1, f"repos/{DOCS}/git/ref/heads/main": 2, f"repos/{DOCS}/git/ref/heads/control": 3,
                 f"repos/{SKILL}": 7, f"repos/{VADGR}": 7, f"repos/{SKILL}/git/ref/heads/main": 7,
                 f"repos/{VADGR}/git/ref/heads/main": 7, f"repos/{DOCS}/git/ref/heads/ledger": 9,
                 f"repos/{DOCS}/git/blobs/{self.blob_of(PLAN)}": 13.5, f"repos/{DOCS}/git/blobs/{self.blob_of(PATCHES)}": 13.5}
        if path in exact:
            return exact[path]
        ordered = ((OPEN, 10), ("/pulls/5/commits?", 31), ("/codeowners/", 30), ("/rules/", 32), ("/check-runs?", 32),
                   ("/commits?sha=", 14), ("/tags?", 15), ("/releases?", 16), ("/pulls", 17), (CLOSED, 18),
                   ("/pulls/3/commits?", 19), ("/pulls/3/files?", 20), ("/actions/runs?branch=", 21),
                   ("/candidate.yml/runs?", 22), ("/attempts/1", 23), (ALL, 24), ("/reviews?", 24),
                   ("/pulls/5/reviews?", 33), ("/actions/runs?head_sha=", 34))
        found = [r for key, r in ordered if (path.endswith(key) if key == "/pulls" else key in path)]
        return found[-1] if found and not path.startswith(f"repos/{DOCS}/git/commits/{tip}") else None

    def test_the_questions_follow_the_table_in_order_and_the_units_come_last(self):
        self.consider()
        self.fetched()
        ranks = [(r, p) for p in self.gh.asked if (r := self.rank(p)) is not None]
        self.assertEqual([r for r, _ in ranks], sorted(r for r, _ in ranks), [p for _, p in ranks])
        self.assertEqual({r for r, _ in ranks}, {1, 2, 3, 7, 9, 10, 13.5, *range(14, 25), 30, 31, 32, 33, 34})
        for full in (SKILL, VADGR):
            pair = [p for p in self.gh.asked if p in (f"repos/{full}", f"repos/{full}/git/ref/heads/main")]
            self.assertEqual(pair, [f"repos/{full}", f"repos/{full}/git/ref/heads/main"])
        for full in (DOCS, VADGR):
            mode = [ALL in p for p in self.gh.asked if p.startswith(f"repos/{full}/")
                    and (ALL in p or ("/reviews?" in p and "/pulls/5/" not in p))]
            self.assertEqual(mode, [True, False], full)

    def test_the_documents_tip_the_oracle_and_the_mode_come_before_the_first_unit(self):
        self.consider()
        self.fetched()
        asked = self.gh.asked
        first = asked.index(f"repos/{VADGR}/git/commits/{self.w['c5']}")
        tip = (f"repos/{DOCS}/git/commits/{self.w['docs_tip']}", f"repos/{DOCS}/git/blobs/{self.blob_of(PLAN)}",
               f"repos/{DOCS}/git/blobs/{self.blob_of(PATCHES)}")
        wide = [n for n, p in enumerate(asked)
                if p in tip or any(k in p for k in ("/commits?sha=", "/tags?", "/releases?", CLOSED, ALL))
                or ("/actions/" in p and "head_sha=" not in p)
                or ("/reviews?" in p and "/pulls/5/" not in p)]
        self.assertGreater(len(wide), 10)
        self.assertLess(max(wide), first)
        self.assertLess(asked.index(f"repos/{DOCS}/git/commits/{self.w['docs_tip']}"),
                        min(n for n, p in enumerate(asked) if "/commits?sha=" in p))

    def test_over_in_the_run_wide_part_still_ends_the_run_with_exit_1_and_no_record(self):
        self.consider()
        self.fetched()
        at = next(n for n, p in enumerate(self.gh.asked) if "/commits?sha=" in p)
        self.gh = github(self.w)
        self.consider()
        store = Path(tempfile.mkdtemp())
        self.addCleanup(discard, store)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(record_module, "REQUESTS", at + 1), mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = F.main(["--store", str(store)])
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn(f"more than {at + 1} requests", err.getvalue())
        self.assertEqual(len(self.gh.asked), at + 1)
        for stored in store.iterdir():
            self.assertNotIn(b'"unfetched":', stored.read_bytes(), stored.name)


class FetchOutputTests(FetchCase):
    """What main prints is what the workflow's job outputs read: the record, then the record's skill."""

    def run_main(self, env: dict) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = F.main(["--store", str(self.store)])
        return code, out.getvalue()

    def test_a_run_prints_the_record_then_the_skill_the_record_names_and_nothing_else(self):
        code, out = self.run_main(self.env)
        self.assertEqual(code, 0)
        first, _, rest = out.partition("\n")
        digest = first.removeprefix("record=")
        self.assertRegex(digest, r"\A[0-9a-f]{64}\Z")
        skill = read(self.store, digest).skill
        self.assertRegex(skill, r"\A[0-9a-f]{40}\Z")
        self.assertNotEqual(skill, self.env["GITHUB_SHA"])
        self.assertEqual(out, f"record={digest}\nskill={skill}\n")
        self.assertEqual(skill, self.w["clones"][SKILL].tip("main"))

    def test_a_run_ended_at_the_check_prints_nothing(self):
        self.assertEqual(self.run_main({**self.env, "GITHUB_RUN_ATTEMPT": "2"}), (0, ""))
        self.assertEqual(self.run_main({**self.env, "GITHUB_SHA": self.w["c1"]}), (0, ""))

    def test_a_failed_run_prints_nothing_on_standard_output(self):
        self.gh.faults[f"repos/{DOCS}"] = [(404, {}), (404, {})]
        self.assertEqual(self.run_main(self.env), (1, ""))


class FetchRowTests(FetchCase):
    """Row 27: the reviews of each considered pull request, asked in its pull unit."""

    def reviews(self, number: int) -> str:
        return f"repos/{VADGR}/pulls/{number}/reviews?per_page=100&page=1"

    def test_row_27_is_asked_once_for_each_considered_pull_request(self):
        self.consider()
        self.consider(number=6, head=self.w["c4"], ref="vadgr/4.2/y")
        record = self.fetched()
        for number in (5, 6):
            with self.subTest(number=number):
                self.assertEqual(self.gh.asked.count(self.reviews(number)), 1)
                self.assertIn(self.reviews(number), {r[0] for r in record.rows})

    def test_a_strangers_pull_request_and_an_idle_run_ask_no_row_27(self):
        self.consider(login="someone")
        self.fetched()
        self.assertEqual([p for p in self.gh.asked if "/reviews?" in p], [])

    def test_a_merged_row_of_row_26_is_not_asked_twice(self):
        self.consider()
        self.fetched()
        for path in set(p for p in self.gh.asked if "/reviews?" in p):
            with self.subTest(path=path):
                self.assertEqual(self.gh.asked.count(path), 1)

    def test_the_job_calls_the_one_considered_of_verify_pulls(self):
        from verify import pulls
        self.consider()
        with mock.patch.object(pulls, "considered", wraps=pulls.considered) as spy:
            self.fetched()
        self.assertEqual(spy.call_count, 3)
        self.assertEqual({c.args[1] for c in spy.call_args_list}, {BOT})


class FetchReleaseRowTests(FetchCase):
    """The rows of the release path: the tip's one pull request, the commit of its head, the runs on
    the head of each considered pull request, and the artifacts of the first keyed candidate run of
    each architecture. The documents and the oracle are read in every run; the mode, the units and
    the runs on a head only for a considered pull request."""

    CANDIDATES = f"repos/{VADGR}/actions/workflows/candidate.yml/runs?created=%3E%3D2026-12-05&"

    def tip_pulls(self, rows: list) -> None:
        """Row 20's answer for the tip, and row 29's for each of its pull requests."""
        self.gh.fixture[f"repos/{VADGR}/commits/{self.w['c5']}/pulls"] = rows
        for row in rows:
            self.gh.fixture[f"repos/{VADGR}/pulls/{row['number']}"] = row

    def merged(self, number: int = 9, head: str | None = None) -> dict:
        return {"number": number, "merged_by": {"login": "release[bot]", "type": "Bot"}, "merge_commit_sha": self.w["c5"],
                "base": {"ref": "main"}, "head": {"ref": "vadgr/4.2/x", "sha": head or self.w["head"]}}

    def keyed(self, run: int, number: int, architecture: str = "x64", **changes) -> dict:
        tip = self.w["c5"]
        return {"id": run, "run_number": number, "run_attempt": 1, "head_sha": tip, "status": "completed",
                "conclusion": "success", "created_at": "2026-12-08T00:00:00Z", "path": ".github/workflows/candidate.yml",
                "event": "workflow_dispatch", "display_title": f"candidate {tip} {architecture}", **changes}

    def with_runs(self, *runs: dict) -> None:
        self.gh.runs[self.CANDIDATES] = list(self.gh.runs[self.CANDIDATES]) + list(runs)

    def artifacts(self, run: int, page: int = 1) -> str:
        return f"repos/{VADGR}/actions/runs/{run}/artifacts?per_page=100&page={page}"

    def asked_artifacts(self) -> set[int]:
        return {int(p.split("/runs/")[1].split("/")[0]) for p in self.gh.asked if "/artifacts?" in p}

    def test_with_no_pull_considered_the_documents_and_the_oracle_are_read_and_no_mode_row_or_head_runs(self):
        self.fetched()
        asked = self.asked()
        tip = self.w["c5"]
        for path in (f"repos/{DOCS}/git/blobs/{self.blob_of(PLAN)}", f"repos/{DOCS}/git/blobs/{self.blob_of(PATCHES)}",
                     f"repos/{VADGR}/commits?sha={tip}&per_page=100&page=1", f"repos/{VADGR}/tags?per_page=100&page=1",
                     f"repos/{VADGR}/releases?per_page=100&page=1", f"repos/{VADGR}/{CLOSED}per_page=100&page=1",
                     f"repos/{VADGR}/pulls/3/commits?per_page=100&page=1", f"repos/{VADGR}/pulls/3/files?per_page=100&page=1",
                     f"repos/{VADGR}/commits/{tip}/pulls", f"repos/{VADGR}/actions/runs?branch=v0.7.0&per_page=100&page=1",
                     f"{self.CANDIDATES}per_page=100&page=1", f"repos/{VADGR}/actions/runs/41/attempts/1"):
            self.assertIn(path, asked)
        self.assertEqual([p for p in self.gh.asked if ALL in p or "/reviews?" in p or "head_sha=" in p], [])

    def test_row_29_is_asked_for_the_one_pull_request_of_the_tip_and_row_32_for_its_head(self):
        self.tip_pulls([self.merged()])
        record = self.fetched()
        for path in (f"repos/{VADGR}/pulls/9", f"repos/{VADGR}/git/commits/{self.w['head']}"):
            with self.subTest(path=path):
                self.assertEqual(self.gh.asked.count(path), 1)
                self.assertIn(path, {r.path for r in record.rows})
        self.assertLess(self.gh.asked.index(f"repos/{VADGR}/pulls/9"),
                        self.gh.asked.index(f"repos/{VADGR}/git/commits/{self.w['head']}"))

    def test_no_row_29_or_32_unless_row_20_gives_exactly_one_pull_request_for_the_tip(self):
        for rows in ([], [self.merged(9), self.merged(10)]):
            with self.subTest(count=len(rows)):
                self.gh = github(self.w)
                self.tip_pulls(rows)
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                self.fetched(store)
                self.assertEqual([p for p in self.gh.asked if re.fullmatch(rf"repos/{VADGR}/pulls/[0-9]+", p)], [])
                self.assertNotIn(f"repos/{VADGR}/git/commits/{self.w['head']}", self.asked())

    def test_a_number_or_a_head_of_another_shape_fails_the_reading(self):
        bad = {"a number in text": {**self.merged(), "number": "9"}, "a number of 0": {**self.merged(), "number": 0}}
        for name, row in bad.items():
            with self.subTest(name=name):
                self.gh = github(self.w)
                self.tip_pulls([row])
                with self.assertRaises(ValueError):
                    self.fetched()
        self.gh = github(self.w)
        self.tip_pulls([self.merged()])
        self.gh.fixture[f"repos/{VADGR}/pulls/9"] = self.merged(head="abc")
        with self.assertRaises(ValueError):
            self.fetched()

    def test_row_31_is_asked_for_the_first_keyed_run_of_each_architecture_by_run_number(self):
        self.with_runs(self.keyed(53, 9, "x64"), self.keyed(50, 3, "x64"), self.keyed(51, 4, "arm64"),
                       self.keyed(52, 5, "x64"), self.keyed(54, 6, "arm64"))
        record = self.fetched()
        self.assertEqual(self.asked_artifacts(), {50, 51})
        for run in (50, 51):
            self.assertIn(self.artifacts(run), {r.path for r in record.rows})

    def test_a_run_that_is_not_keyed_is_not_asked_and_the_next_keyed_one_is(self):
        tip, other = self.w["c5"], self.w["c4"]
        cases = {"another head": {"head_sha": other}, "another title": {"display_title": f"candidate {other} x64"},
                 "another architecture's title": {"display_title": f"candidate {tip} arm"},
                 "another workflow": {"path": ".github/workflows/other.yml"}, "a push": {"event": "push"},
                 "cancelled": {"conclusion": "cancelled"}, "skipped": {"conclusion": "skipped"}}
        for name, change in cases.items():
            with self.subTest(name=name):
                self.gh = github(self.w)
                self.with_runs(self.keyed(60, 3, "x64", **change), self.keyed(61, 4, "x64"))
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                self.fetched(store)
                self.assertEqual(self.asked_artifacts(), {61})

    def test_a_first_keyed_run_still_running_is_asked(self):
        self.with_runs(self.keyed(62, 3, "x64", status="in_progress", conclusion=None), self.keyed(63, 4, "x64"))
        self.fetched()
        self.assertEqual(self.asked_artifacts(), {62})

    def test_the_artifacts_are_paged_to_a_short_page(self):
        self.with_runs(self.keyed(50, 3, "x64"))
        row = {"id": 1, "name": "release.x", "archive_download_url": "u"}
        self.gh.fixture[self.artifacts(50, 1)] = {"total_count": 101, "artifacts": [row] * 100}
        self.gh.fixture[self.artifacts(50, 2)] = {"total_count": 101, "artifacts": [row]}
        self.fetched()
        self.assertEqual([p for p in self.gh.asked if "/artifacts?" in p], [self.artifacts(50, 1), self.artifacts(50, 2)])

    def test_no_row_31_when_the_tip_holds_no_candidate_workflow(self):
        self.with_runs(self.keyed(50, 3, "x64"), self.keyed(51, 4, "arm64"))
        with mock.patch.object(F, "_CANDIDATE", ".github/workflows/none.yml"):
            self.fetched()
        self.assertEqual(self.asked_artifacts(), set())
        self.assertNotIn(f"{self.CANDIDATES}per_page=100&page=1", self.asked())

    def test_row_30_is_asked_last_in_each_considered_pull_requests_unit(self):
        self.consider()
        self.consider(number=6, head=self.w["c4"], ref="vadgr/4.2/y")
        record = self.fetched()
        for number, head in ((5, self.w["head"]), (6, self.w["c4"])):
            with self.subTest(number=number):
                path = f"repos/{VADGR}/actions/runs?head_sha={head}&per_page=100&page=1"
                self.assertEqual(self.gh.asked.count(path), 1)
                self.assertIn(path, {r.path for r in record.rows})
                self.assertEqual(self.gh.asked.index(path),
                                 self.gh.asked.index(f"repos/{VADGR}/pulls/{number}/reviews?per_page=100&page=1") + 1)

    def test_runs_on_a_head_whose_count_differs_cut_its_unit_as_unreadable(self):
        self.consider()
        self.consider(number=6, head=self.w["c4"], ref="vadgr/4.2/y")
        self.gh.fixture[f"repos/{VADGR}/actions/runs?head_sha={self.w['head']}&per_page=100&page=1"] = {
            "total_count": 2, "workflow_runs": [self.keyed(70, 1)]}
        record, _ = self.quiet()
        self.assertEqual(record.unfetched, {(VADGR, 5): ("head", "unreadable")})


class BranchPatternTests(unittest.TestCase):
    """The oracle, the mode and the fetch job read an iteration branch with one pattern, whose
    digits are the ASCII digits alone."""

    def setUp(self):
        self.patterns = {"oracle": signals_module._BRANCH, "mode": mode_module._BRANCH, "fetch": F.ITEM}

    def test_the_three_patterns_are_one(self):
        self.assertEqual({name: p.pattern for name, p in self.patterns.items()},
                         {name: F.ITEM.pattern for name in self.patterns})

    def test_a_digit_outside_ascii_is_no_iteration_branch(self):
        for digit in (chr(0x0663), chr(0xFF13), chr(0x09E9)):
            for ref in (f"vadgr/{digit}.2/x", f"vadgr/1.{digit}/design", f"vadgr/1{digit}.2/x"):
                for name, pattern in self.patterns.items():
                    with self.subTest(name=name, ref=ascii(ref)):
                        self.assertIsNone(pattern.match(ref))
        for name, pattern in self.patterns.items():
            self.assertEqual(pattern.match("vadgr/10.2/a-b").groups(), ("10", "2", "a-b"), name)


class GuardTests(FetchCase):
    def test_a_recorder_answers_a_moved_tip_from_memory_so_the_guard_asks_github_each_time(self):
        from verify.record import Recorder
        rec = Recorder(self.store, api.get)
        self.assertTrue(F.first_attempt_at_tip(self.env, rec.ask))
        self.gh.faults[f"repos/{DOCS}/git/ref/heads/main"] = [(200, {"object": {"type": "commit", "sha": self.w["c1"]}})] * 2
        self.assertTrue(F.first_attempt_at_tip(self.env, rec.ask))
        self.assertFalse(F.first_attempt_at_tip(self.env, api.get))
        doc = " ".join(inspect.getdoc(F.first_attempt_at_tip).split())
        self.assertIn("asks GitHub each time, never a Recorder", doc)


class BoundTests(unittest.TestCase):
    """The recorder alone calls the API module's get, counts the cap and writes the store."""

    def test_only_the_fetch_names_the_api_get_and_only_to_give_it_to_the_recorder(self):
        source = (SKILL_ROOT / "verify" / "fetch.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("api.get"), 1)
        self.assertIn("get: Callable = api.get", source)
        self.assertIs(inspect.signature(F.fetch).parameters["get"].default, api.get)
        for name in ("record.py", "replay.py"):
            self.assertNotIn("api.get", (SKILL_ROOT / "verify" / name).read_text(encoding="utf-8"))

    def test_the_fetch_reads_no_private_name_of_another_module(self):
        source = (SKILL_ROOT / "verify" / "fetch.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\b[a-z]+\._[A-Za-z]\w*", source), [])

    def test_the_fetch_writes_no_file_and_counts_no_cap_of_its_own(self):
        source = (SKILL_ROOT / "verify" / "fetch.py").read_text(encoding="utf-8")
        for word in ("open(", "write_bytes", "write_text", "mkdir", "REQUESTS", "BYTES", ".requests", ".read +"):
            self.assertNotIn(word, source, word)

    def test_a_stored_file_is_named_by_its_hash_alone(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, tmp)
        from tests.test_verify_record import FakeGet, Given
        from verify.record import Recorder
        rec = Recorder(tmp, FakeGet({"repos/o/r/contents/../../x": Given(200, {"a": 1})}))
        rec.ask("repos/o/r/contents/../../x")
        self.assertEqual([p.name for p in tmp.iterdir()], [hashlib.sha256(b'{"a":1}').hexdigest()])


if __name__ == "__main__":
    unittest.main()
