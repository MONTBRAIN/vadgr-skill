"""One reading of the oracle: on real clones under the home and a fake GitHub through the host's
answers, and computed over any answers."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import json

from tests.oracle_record import LocalAnswers, NotFetched, Recording, Replay
from tests.support import discard, git
from tests.test_effects_kinds import FakeApi

from oracle.read import Inputs, compute
from oracle.signals import Repo, Signal
from supervisor.oracle_reading import HostAnswers, read

FULL = "MONTBRAIN/vadgr"
DOCS = "MONTBRAIN/vadgr-docs"
NOW = "2026-12-20T00:00:00Z"
NO_RUNS = {"total_count": 0, "workflow_runs": []}
PRIVATE = "refs/vadgr-work/oracle/vadgr/tags/"
PLAN = """# Plan

## Phase 4: Fourth

### The iterations in this phase

| # | `vadgr` | `vadgr-computer-use` | `vadgr-mobile` |
|---|---|---|---|
| 1 | `0.7.0` | - | - |
| 2 | `0.8.0` | - | - |
"""
PATCHES = "| Patch | Repo | Phase | Found by | What it fixed |\n|---|---|---|---|---|\n"


def commit(repo: Path, files: dict, when: str = "2026-12-06T00:00:00Z") -> str:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}):
        git(repo, "commit", "-q", "-m", "change")
    return git(repo, "rev-parse", "HEAD").stdout.strip()


class ReadCase(unittest.TestCase):
    """The documents and one product, each an upstream the home's clone fetches from; the product's
    clone is of a fork, with the upstream as a second remote."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.tmp)
        self.home = self.tmp / "home"
        docs = self.tmp / "docs"
        git(self.tmp, "init", "-q", "-b", "master", str(docs))
        commit(docs, {"PLANS.md": PLAN, "general/PATCHES.md": PATCHES})
        git(self.tmp, "clone", "-q", str(docs), str(self.home / "repos" / "vadgr-docs"))
        self.up = self.tmp / "vadgr"
        git(self.tmp, "init", "-q", "-b", "master", str(self.up))
        self.first = commit(self.up, {"src/a.rs": "0"})
        self.tagged = commit(self.up, {"src/a.rs": "1"})
        git(self.up, "tag", "v0.9.0")
        fork = self.tmp / "fork"
        git(self.tmp, "clone", "-q", str(self.up), str(fork))
        git(fork, "tag", "v9.9.9")
        self.clone = self.home / "repos" / "vadgr"
        git(self.tmp, "clone", "-q", str(fork), str(self.clone))
        git(self.clone, "remote", "add", "upstream", str(self.up))
        git(self.clone, "tag", "v8.8.8")
        self.api = FakeApi()
        self.api.answers[f"repos/{FULL}"] = {"default_branch": "master"}
        self.api.answers[f"repos/{FULL}/pulls?state=closed&base=master&sort=updated&direction=desc&per_page=100&page=1"] = []
        self.untimed("v0.9.0", self.tagged)
        self.api.answers[f"repos/{FULL}/commits/{self.first}/pulls"] = []

    def untimed(self, tag: str, sha: str) -> None:
        """A tag with no release and no push run, whose commit a merged pull request brought."""
        self.api.answers[f"repos/{FULL}/actions/runs?branch={tag}&per_page=100&page=1"] = NO_RUNS
        self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = [{"merged_at": "2026-12-06T00:00:00Z", "base": {"ref": "master"}}]

    def read(self, records=None, first_seen=None):
        return read(self.home, {"docs": DOCS, "products": [FULL]}, HostAnswers(self.home, self.api), records, NOW,
                    first_seen)

    def private(self) -> set[str]:
        out = git(self.clone, "for-each-ref", "--format=%(refname)", PRIVATE).stdout.split()
        return {ref[len(PRIVATE):] for ref in out}


class UntimedTests(ReadCase):
    def test_an_untimed_tag_counts_now_and_at_its_first_seen_time_when_given(self):
        reading = self.read()
        self.assertEqual((reading.untimed, reading.now), ((("vadgr", "v0.9.0"),), NOW))
        self.assertEqual([(d.key, d.at) for d in reading.defects], [("patch:v0.9.0", NOW)])
        seen = self.read(first_seen={("vadgr", "v0.9.0"): "2026-12-07T00:00:00Z", ("vadgr", "v0.1.0"): "2026-12-06T00:00:00Z"})
        self.assertEqual([(d.key, d.at) for d in seen.defects], [("patch:v0.9.0", "2026-12-07T00:00:00Z")])

    def test_a_first_seen_time_is_never_earlier_than_the_tags_commit(self):
        seen = self.read(first_seen={("vadgr", "v0.9.0"): "2026-12-05T01:00:00Z"})
        self.assertEqual([(d.key, d.at) for d in seen.defects], [("patch:v0.9.0", "2026-12-06T00:00:00Z")])


RUNS = f"repos/{FULL}/actions/workflows/candidate.yml/runs?created=%3E%3D2026-12-05&per_page=100&page=1"


class CandidateTests(ReadCase):
    def test_the_candidate_runs_are_read_only_when_the_tip_has_the_workflow(self):
        self.read()
        self.assertNotIn(RUNS, self.api.asked)
        tip = commit(self.up, {".github/workflows/candidate.yml": "on: push\n"})
        self.api.answers[f"repos/{FULL}/commits/{tip}/pulls"] = []
        self.api.answers[RUNS] = {"total_count": 1, "workflow_runs": [
            {"id": 7, "run_number": 1, "run_attempt": 1, "head_sha": tip, "status": "completed", "conclusion": "failure",
             "created_at": "2026-12-08T00:00:00Z", "path": ".github/workflows/candidate.yml"}]}
        reading = self.read()
        self.assertIn(RUNS, self.api.asked)
        self.assertIn("failed-gate:7", [s for d in reading.defects for s in d.sources])


class ComputeTests(ReadCase):
    """The same rules over answers the test gives, with no home: the upstream's own clone and refs."""

    def computed(self, extra=()):
        repo = Repo("vadgr", FULL, "refs/heads/master", "refs/tags/", "master")
        inputs = Inputs((repo,), PLAN, PATCHES, NOW, None)
        return compute(LocalAnswers({"vadgr": self.up}, self.api), inputs, extra)

    def test_the_rules_over_any_answers_give_what_the_host_reads(self):
        computed = self.computed()
        self.assertEqual(computed, self.read())
        self.assertEqual(computed.untimed, (("vadgr", "v0.9.0"),))

    def test_extra_signals_join_the_defects(self):
        extra = Signal("regression", "vadgr", "0.9.0", "2026-12-15T00:00:00Z", frozenset({"c" * 40}), 1, "regression:x:linux:A1")
        self.assertIn("regression:x:linux:A1", [k for d in self.computed((extra,)).defects for k in d.sources])


class TwoProductsTests(ReadCase):
    def test_each_product_is_read(self):
        mobile = self.tmp / "mobile"
        git(self.tmp, "init", "-q", "-b", "main", str(mobile))
        commit(mobile, {"lib/a.dart": "0"})
        sha = commit(mobile, {"lib/a.dart": "1"})          # a commit with a parent, which a merge can be
        git(mobile, "tag", "v1.0.0")
        other = "MONTBRAIN/vadgr-mobile"
        # A merged pull request of the second product, whose commits only its own pull requests give.
        self.api.answers[f"repos/{other}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100&page=1"] = [
            {"number": 1, "merge_commit_sha": sha, "head": {"ref": "x"}, "title": "x", "body": "",
             "merged_at": "2026-12-06T00:00:00Z", "updated_at": "2026-12-06T00:00:00Z", "base": {"ref": "main"}}]
        self.api.answers[f"repos/{other}/pulls/1/commits?per_page=100&page=1"] = [{"sha": sha, "commit": {"message": "x"}}]
        self.api.answers[f"repos/{other}/actions/runs?branch=v1.0.0&per_page=100&page=1"] = NO_RUNS
        self.api.answers[f"repos/{other}/commits/{sha}/pulls"] = []
        products = (Repo("vadgr", FULL, "refs/heads/master", "refs/tags/", "master"),
                    Repo("vadgr-mobile", other, "refs/heads/main", "refs/tags/", "main"))
        reading = compute(LocalAnswers({"vadgr": self.up, "vadgr-mobile": mobile}, self.api),
                          Inputs(products, PLAN, PATCHES, NOW, None))
        self.assertEqual({d.repo for d in reading.defects}, {"vadgr", "vadgr-mobile"})
        self.assertIn(f"repos/{other}/pulls/1/commits?per_page=100&page=1", self.api.asked)


class MergedReplayTests(ReadCase):
    """A reading with a merged pull request of an iteration, its fix before release and a failed gate."""

    def setUp(self):
        super().setUp()
        merge = commit(self.up, {"src/b.rs": "1"})
        fix = commit(self.up, {"src/b.rs": "2"})
        tip = commit(self.up, {".github/workflows/candidate.yml": "on: push\n"})
        merged = {"merged_at": "2026-12-07T00:00:00Z", "base": {"ref": "master"}}
        self.api.answers[f"repos/{FULL}/pulls?state=closed&base=master&sort=updated&direction=desc&per_page=100&page=1"] = [
            {"number": 5, "merge_commit_sha": merge, "head": {"ref": "vadgr/4.1/one"}, "title": "one", "body": "",
             "updated_at": "2026-12-07T00:00:00Z", **merged}]
        self.api.answers[f"repos/{FULL}/pulls/5/files?per_page=100&page=1"] = [{"filename": "src/b.rs"}]
        self.api.answers[f"repos/{FULL}/pulls/5/commits?per_page=100&page=1"] = [{"sha": merge, "commit": {"message": "one"}}]
        self.api.answers[f"repos/{FULL}/commits/{merge}/pulls"] = [merged]
        for sha in (fix, tip):
            self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = []
        self.api.answers[RUNS] = {"total_count": 1, "workflow_runs": [
            {"id": 9, "run_number": 1, "run_attempt": 1, "head_sha": fix, "status": "completed", "conclusion": "failure",
             "created_at": "2026-12-08T00:00:00Z", "path": ".github/workflows/candidate.yml"}]}
        repo = Repo("vadgr", FULL, "refs/heads/master", "refs/tags/", "master")
        self.inputs = Inputs((repo,), PLAN, PATCHES, NOW, None)

    def test_a_replay_of_merged_pull_requests_gives_the_same_reading(self):
        recording = Recording(LocalAnswers({"vadgr": self.up}, self.api))
        direct = compute(recording, self.inputs)
        self.assertTrue({"quiet-fix", "failed-gate"} <= {k for d in direct.defects for k in d.kinds})
        text = recording.record(self.inputs)
        asked = {row[0] for row in json.loads(text)["get"]}
        self.assertTrue({f"repos/{FULL}/pulls/5/files?per_page=100&page=1", f"repos/{FULL}/pulls/5/commits?per_page=100&page=1", RUNS} <= asked)
        answers, inputs = Replay(text)
        self.assertEqual(compute(answers, inputs), direct)


class ReplayTests(ReadCase):
    """The reading computed again from a record of the answers it used, with no git and no GitHub."""

    def setUp(self):
        super().setUp()
        later = commit(self.up, {"src/a.rs": "2"})
        self.api.answers[f"repos/{FULL}/commits/{later}/pulls"] = []
        git(self.up, "revert", "--no-edit", later)
        tip = git(self.up, "rev-parse", "HEAD").stdout.strip()
        self.api.answers[f"repos/{FULL}/commits/{tip}/pulls"] = []
        repo = Repo("vadgr", FULL, "refs/heads/master", "refs/tags/", "master")
        self.inputs = Inputs((repo,), PLAN, PATCHES, NOW, {("vadgr", "v0.9.0"): "2026-12-07T00:00:00Z"})

    def test_a_replay_of_the_record_gives_the_same_reading(self):
        direct = compute(LocalAnswers({"vadgr": self.up}, self.api), self.inputs)
        self.assertEqual({k for d in direct.defects for k in d.kinds}, {"patch", "revert"})
        recording = Recording(LocalAnswers({"vadgr": self.up}, self.api))
        self.assertEqual(compute(recording, self.inputs), direct)
        answers, inputs = Replay(recording.record(self.inputs))
        self.assertEqual(inputs, self.inputs)
        replayed = compute(answers, inputs)
        self.assertEqual((replayed.defects, replayed.untimed, replayed.now), (direct.defects, direct.untimed, direct.now))

    def test_a_record_with_one_answer_removed_fails_the_reading(self):
        recording = Recording(LocalAnswers({"vadgr": self.up}, self.api))
        compute(recording, self.inputs)
        doc = json.loads(recording.record(self.inputs))
        for kind in ("git", "get"):
            with self.subTest(kind=kind):
                fewer = dict(doc, **{kind: doc[kind][1:]})
                answers, inputs = Replay(json.dumps(fewer))
                with self.assertRaises(NotFetched):
                    compute(answers, inputs)


if __name__ == "__main__":
    unittest.main()
