"""The review workflow's fetch job over a world of local clones: which pull request is owed a review,
what its manifest names, and that both digests are the ones compute derives. No socket opens."""

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.compute_world import APP, DOCS, FOLDER, LOG, OPEN, SKILL, VADGR, World, check_run, owner_files
from tests.github_from_git import GitHubFromGit
from tests.support import discard
from verify import compute, review, review_fetch as F
from verify.cells import ATTRIBUTES
from verify.verdict import Verdict, dump

MODEL = "claude-fable-5-2"
NOW = "2026-12-20T09:30:00Z"
_REVIEWS = re.compile(r"(repos/.+/commits/[0-9a-f]{40}/check-runs\?)check_name=review&filter=(all|latest)&(.+)")


class GitHub(GitHubFromGit):
    """The stand-in with the two filters of a check run list: by name, and all or the newest of a
    name. A path that holds `unread` gets a body of another shape."""

    unread = None

    def answer(self, path, accept="application/vnd.github+json"):
        if self.unread is not None and self.unread in path:
            return 200, {"check_runs": 3}
        m = _REVIEWS.fullmatch(path)
        if m is None:
            return super().answer(path, accept)
        rows = [r for r in self.checks.get(m[1], []) if r["name"] == "review"]
        page = int(re.search(r"page=([0-9]+)\Z", m[3])[1])
        rows = rows if m[2] == "all" else rows[-1:]
        self.asked.append(path)
        return 200, {"total_count": len(rows), "check_runs": rows[(page - 1) * 100:page * 100]}


class FetchCase(unittest.TestCase):
    """One world per class; each test starts with no `review` check on either open pull request, and
    every branch it moves is put back."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = World(cls.tmp / "world")

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    def setUp(self):
        self.gh = self.w.github(GitHub)
        self.passed = {}
        for full, commit in ((VADGR, self.w.head), (DOCS, self.w.evidence)):
            self.passed[full] = self.runs(full, commit).pop()
        self.said = []
        self.keep(self.w.docs, "control")

    def keep(self, clone, branch):
        self.addCleanup(self.w.put_back, clone, branch, self.w.ref(clone, branch))

    def runs(self, full, commit):
        return self.gh.checks.setdefault(f"repos/{full}/commits/{commit}/check-runs?", [])

    def control(self, **files):
        self.w.control(owner_files(**files))

    def fetched(self, env=None, now=NOW, **kw):
        store = Path(tempfile.mkdtemp(dir=self.tmp))
        asked = Path(tempfile.mkdtemp(dir=self.tmp))
        env = env or {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": self.w.docs.tip(), "GITHUB_RUN_ID": "7"}
        self.said = []
        got = F.fetch(env, store, asked, now, get=self.gh, say=self.said.append, **kw)
        if got is None:
            self.assertEqual(list(store.iterdir()), [])
            return None
        self.store = store
        manifest = review.read((store / got[0]).read_bytes(), got[0])
        self.assertEqual(got[1], manifest.skill)
        return manifest

    def only_product(self):
        """The documents' own pull request has its pass, so the product's is the first that is owed."""
        self.runs(DOCS, self.w.evidence).append(self.passed[DOCS])


class OwedTests(FetchCase):
    def test_the_first_owed_is_the_documents_then_the_products_then_none(self):
        self.assertEqual((self.fetched().repo, self.fetched().number), (DOCS, 9))
        self.only_product()
        m = self.fetched()
        self.assertEqual((m.repo, m.number, m.head, m.tip, m.run), (VADGR, 5, self.w.head, self.w.tip, 7))
        self.assertEqual(m.skill, self.w.skill_tip)
        self.runs(VADGR, self.w.head).append(self.passed[VADGR])
        self.assertIsNone(self.fetched())
        self.assertTrue(all("it has its pass" in line for line in self.said))

    def test_both_digests_are_the_ones_compute_accepts(self):
        for full, commit in ((DOCS, self.w.evidence), (VADGR, self.w.head)):
            with self.subTest(full=full):
                m = self.fetched()
                summary = dump(Verdict("pass", MODEL, m.diff, m.evidence, "9" * 64))
                self.runs(full, commit).append(check_run("review", APP, commit, "success", summary, id_=5))
        d = compute.decide(self.w.fetched(self.gh, self.tmp / "record"))
        self.assertEqual([(m["repo"], m["number"]) for m in d.merges], [(VADGR, 5), (DOCS, 9)])

    def test_a_run_that_may_review_nothing_gives_nothing(self):
        for name, files in (("HALT", {"HALT": "x"}), ("a folder", {"HALT/why": "x"}),
                            ("L1", {"authority/ceiling.json": json.dumps({"schema": 1, "ceiling": "L1", "frozen": False})}),
                            ("broken", {"authority/ceiling.json": "x"}), ("bytes", {"authority/ceiling.json": b"\xff"})):
            with self.subTest(name=name):
                self.control(**files)
                self.assertIsNone(self.fetched())
                self.assertEqual(len(self.said), 1)
        self.control(**{"authority/ceiling.json": json.dumps({"schema": 1, "ceiling": "L2", "frozen": True})})
        self.assertIsNotNone(self.fetched())
        good = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": self.w.docs.tip(), "GITHUB_RUN_ID": "7"}
        self.gh.asked.clear()
        self.assertIsNone(self.fetched({**good, "GITHUB_RUN_ATTEMPT": "2"}))
        self.assertEqual(self.gh.asked, [])
        self.assertIsNone(self.fetched({**good, "GITHUB_SHA": self.w.docs_start}))
        for bad in ("", "x", "0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.fetched({**good, "GITHUB_RUN_ID": bad})

    def test_rules_that_name_no_one_review_app_owe_nothing(self):
        self.gh.fixture[f"repos/{DOCS}/rules/branches/main"] = []
        self.assertEqual(self.fetched().repo, VADGR)
        self.assertIn("name no review app", self.said[0])

    def test_a_head_behind_the_tip_is_owed_nothing(self):
        self.only_product()
        self.gh.lists[f"repos/{VADGR}/pulls/5/commits?"] = [{"sha": self.w.head, "parents": [{"sha": self.w.c1}]}]
        self.assertIsNone(self.fetched())
        self.assertIn("behind the tip", self.said[1])

    def test_a_branch_compute_refuses_is_owed_nothing_in_a_product_and_is_reviewed_elsewhere(self):
        self.only_product()
        self.gh.lists[f"repos/{VADGR}/{OPEN}"][0]["head"]["ref"] = "vadgr-win-01/z"
        self.assertIsNone(self.fetched())
        self.assertIn("names no iteration branch", self.said[1])
        self.w.open(self.gh, SKILL, 3, self.w.skill_head, "vadgr-win-01/better", self.w.skill_tip)
        self.runs(SKILL, self.w.skill_head).pop()
        m = self.fetched()
        self.assertEqual((m.repo, m.number), (SKILL, 3))
        self.assertEqual([(e.section, e.path) for e in m.entries], [("diff", "SKILL.md")])

    def test_an_item_waits_for_its_one_open_evidence_pull_request_that_holds_the_tip(self):
        self.only_product()
        listed = self.gh.lists[f"repos/{DOCS}/{OPEN}"]
        row = listed.pop()
        self.assertIsNone(self.fetched())
        self.assertIn("no open evidence pull request", self.said[0])
        listed += [row, {**row, "number": 10}]
        self.gh.lists[f"repos/{DOCS}/pulls/10/commits?"] = self.gh.lists[f"repos/{DOCS}/pulls/9/commits?"]
        self.assertIsNone(self.fetched())
        self.assertIn("two open evidence pull requests", self.said[-1])
        listed.pop()
        self.gh.lists[f"repos/{DOCS}/pulls/9/commits?"] = [{"sha": self.w.evidence, "parents": [{"sha": self.w.docs_start}]}]
        self.assertIsNone(self.fetched())
        self.assertIn("behind the tip", self.said[-1])

    def evidence(self, changes):
        """The item's evidence pull request at a commit of those changes."""
        self.keep(self.w.docs, "vadgr/4.2/x")
        commit = self.w.on(self.w.docs, "vadgr/4.2/x", changes, [self.w.docs_tip])
        self.gh.lists[f"repos/{DOCS}/{OPEN}"][0]["head"]["sha"] = commit
        self.gh.lists[f"repos/{DOCS}/pulls/9/commits?"] = [{"sha": commit, "parents": [{"sha": self.w.docs_tip}]}]
        return commit

    def test_evidence_in_no_folder_two_folders_or_one_with_no_version_is_owed_nothing(self):
        for changes, owed in (({"README.md": "x\n"}, False), ({FOLDER + "a": "x", "e2e_evidence/vadgr-0.6.0/a": "x"}, False),
                              ({"e2e_evidence/vadgr-7/a": "x"}, False), ({"e2e_evidence/vadgr-0.7/a": "x"}, False),
                              ({"e2e_evidence/a": "x"}, False), ({"e2e_evidence/vadgr-0.7.0": "x"}, False),
                              ({FOLDER + "a": "x", "e2e_evidence/vadgr-0.4.1": "x"}, False), ({"e2e_evidence/vadgr-computer-use-0.7.9/a": "x"}, True)):
            with self.subTest(changes=changes):
                self.evidence(changes)
                self.assertEqual(self.fetched() is not None, owed)

    def test_a_change_of_the_evidence_folder_that_no_one_is_shown_is_owed_nothing(self):
        self.only_product()
        self.keep(self.w.product, "vadgr/4.2/x")
        head = self.w.on(self.w.product, "vadgr/4.2/x", {"src/a.rs": "2\n", "e2e_evidence/x/run.py": "x\n"}, [self.w.tip])
        self.gh.lists[f"repos/{VADGR}/{OPEN}"][0]["head"]["sha"] = head
        self.gh.lists[f"repos/{VADGR}/pulls/5/commits?"] = [{"sha": head, "parents": [{"sha": self.w.tip}]}]
        self.assertIsNone(self.fetched())
        self.assertIn("e2e_evidence/", self.said[1])

    def test_an_evidence_pull_request_that_changes_another_file_is_shown_it(self):
        self.evidence({FOLDER + "a": "x\n", "README.md": "another\n"})
        self.assertEqual([(e.section, e.path) for e in self.fetched().entries], [("diff", "README.md"), ("evidence", FOLDER + "a")])

    def test_an_earlier_fail_on_any_commit_of_the_pull_request_holds(self):
        self.only_product()
        m = self.fetched()
        old = "1" * 40
        self.gh.lists[f"repos/{VADGR}/pulls/5/commits?"].insert(0, {"sha": old, "parents": [{"sha": self.w.c1}]})
        for on, diff, owed in ((("diff",), m.diff, False), (("diff",), "5" * 64, True)):
            summary = dump(Verdict("fail", MODEL, diff, "6" * 64, "9" * 64, on))
            self.gh.checks[f"repos/{VADGR}/commits/{old}/check-runs?"] = [check_run("review", APP, old, "failure", summary)]
            with self.subTest(diff=diff[0]):
                self.assertEqual(self.fetched() is not None, owed)

    def test_three_errors_stop_it_though_githubs_default_shows_one(self):
        self.only_product()
        m = self.fetched()
        for n in range(3):
            self.assertIsNotNone(self.fetched())
            summary = dump(Verdict("error", "none", m.diff, m.evidence, "9" * 64))
            self.runs(VADGR, self.w.head).append(check_run("review", APP, self.w.head, "failure", summary, id_=10 + n))
            self.runs(VADGR, self.w.head)[-1]["completed_at"] = "2026-12-20T00:00:00Z"
        self.assertIsNone(self.fetched())
        self.assertIn("3 errors", self.said[1])
        self.assertIsNotNone(self.fetched(now="2026-12-21T00:00:00Z"))

    def test_one_that_cannot_be_read_does_not_stop_the_next(self):
        self.gh.unread = f"{self.w.evidence}/check-runs?check_name=review"
        self.assertEqual(self.fetched().repo, VADGR)
        self.assertEqual(len(self.said), 1)
        self.assertIn("#9 of ORG/docs cannot be read", self.said[0])

    def test_the_time_of_the_units_stops_the_reading(self):
        def at(seconds):
            ticks = iter([0.0])
            return self.fetched(clock=lambda: next(ticks, seconds))
        self.assertIsNotNone(at(419))
        self.assertIsNone(at(421))
        self.assertTrue(self.said and all("not read whole: time" in line for line in self.said))


class CapTests(FetchCase):
    def rows(self, n, **changes):
        run = {"head_branch": "main", "repository_id": 1, "head_repository_id": 1, **changes.pop("run", {})}
        return [{"name": "review-input", "created_at": "2026-12-20T00:00:00Z", "workflow_run": run, **changes} for _ in range(n)]

    def used(self, rows, day="2026-12-20"):
        def ask(path):
            page = int(path.rsplit("=", 1)[1])
            self.pages = max(self.pages, page)
            self.assertTrue(path.startswith(f"repos/{DOCS}/actions/artifacts?name=review-input&per_page=100&page="))
            return mock.Mock(body={"artifacts": rows[(page - 1) * 100:page * 100]})
        self.pages = 0
        return F.used_today(ask, DOCS, "main", day)

    def test_only_this_days_inputs_of_the_default_branchs_own_runs_count(self):
        self.assertEqual(self.used([]), 0)
        self.assertEqual(self.used(self.rows(3)), 3)
        for other in (self.rows(1, name="store"), self.rows(1, created_at="2026-12-19T23:59:59Z"),
                      self.rows(1, run={"head_branch": "x"}), self.rows(1, run={"head_repository_id": 2})):
            with self.subTest(other=other):
                self.assertEqual(self.used(self.rows(2) + other), 2)
        self.assertEqual(self.used(self.rows(2, workflow_run=None)), 2)

    def test_the_pages_stop_at_the_first_with_none_of_today(self):
        old = self.rows(250, created_at="2026-12-19T01:00:00Z")
        self.assertEqual((self.used(self.rows(120) + old), self.pages), (120, 3))
        self.assertEqual((self.used(old), self.pages), (0, 1))

    def test_a_list_in_another_order_or_shape_ends_the_reading(self):
        for rows in (self.rows(1, created_at="2026-12-19T01:00:00Z") + self.rows(1), self.rows(1, created_at=None),
                     self.rows(1, workflow_run=3), [3]):
            with self.subTest(rows=len(rows)), self.assertRaises(ValueError):
                self.used(rows)
        with self.assertRaises(ValueError):
            F.used_today(lambda path: mock.Mock(body=[]), DOCS, "main", "2026-12-20")

    def test_a_branch_that_uploads_without_end_stops_no_review(self):
        self.assertEqual((self.used(self.rows(3) + self.rows(2500, run={"head_branch": "x"})), self.pages), (3, 20))

    def test_at_the_cap_the_run_gives_nothing(self):
        path = f"repos/{DOCS}/actions/artifacts?name=review-input&per_page=100&page=1"
        self.gh.fixture[path] = {"artifacts": self.rows(39)}
        self.assertIsNotNone(self.fetched())
        self.gh.fixture[path] = {"artifacts": self.rows(40)}
        self.assertIsNone(self.fetched())
        self.assertEqual(self.said, ["no review: 40 inputs today, and the cap is 40"])
        self.assertIsNotNone(self.fetched(now="2026-12-21T00:00:00Z"))


class ManifestTests(FetchCase):
    def shown(self, m):
        return [(e.section, e.path) for e in m.entries]

    def bytes(self, side):
        return (self.store / side.sha256).read_bytes()

    def test_an_item_gives_the_rules_the_runbook_the_diff_and_its_evidence(self):
        self.only_product()
        constants = json.loads(owner_files()["constants.json"])
        constants["policy_documents"] = {"vadgr": ["README.md", "AGENTS.md"], "vadgr-docs": ["README.md"]}
        self.control(**{"constants.json": json.dumps(constants)})
        m = self.fetched()
        self.assertEqual(self.shown(m), [("rules", "README.md"), ("runbook", "E2E/0.7.0/e2e.md"), ("diff", "src/a.rs"),
                                         ("evidence", FOLDER + ".gitattributes"), ("evidence", FOLDER + "windows/run.log")])
        change, attributes, log = m.entries[2], m.entries[3], m.entries[4]
        self.assertEqual((self.bytes(change.before), self.bytes(change.after)), (b"1\n", b"2\n"))
        self.assertEqual((attributes.before, self.bytes(attributes.after)), (None, ATTRIBUTES))
        self.assertEqual((log.before, self.bytes(log.after)), (None, LOG.encode()))
        self.assertEqual((m.limit, m.tool, m.stop), (1_800_000, constants["review_tool"], None))
        self.assertEqual(m.repositories, constants["repositories"])
        self.assertEqual(len(list(self.store.iterdir())), 1 + len({s.sha256 for e in m.entries for s in e[2:] if s}))
        prompt = review.prompt(m, "0" * 64, lambda sha: (self.store / sha).read_bytes())
        self.assertIn(b"-1\n+2\n", prompt)

    def test_an_evidence_pull_request_gives_its_files_and_no_runbook(self):
        m = self.fetched()
        self.assertEqual(self.shown(m), [("evidence", FOLDER + ".gitattributes"), ("evidence", FOLDER + "windows/run.log")])
        self.assertEqual((m.repo, m.tip), (DOCS, self.w.docs_tip))

    def test_an_input_far_over_the_limit_is_listed_and_not_read(self):
        self.only_product()
        constants = json.loads(owner_files()["constants.json"])
        constants["review_input_limit_bytes"] = 10
        self.control(**{"constants.json": json.dumps(constants)})
        m = self.fetched()
        self.assertEqual(m.stop, "input")
        self.assertTrue(all(s.sha256 is None for e in m.entries for s in e[2:] if s))
        self.assertEqual(len(list(self.store.iterdir())), 1)

    def test_a_submodule_is_given_as_the_commit_it_names(self):
        self.only_product()
        self.keep(self.w.product, "vadgr/4.2/x")
        head = self.w.on(self.w.product, "vadgr/4.2/x", {"sub": ("160000", self.w.skill_tip)}, [self.w.tip])
        self.gh.lists[f"repos/{VADGR}/{OPEN}"][0]["head"]["sha"] = head
        self.gh.lists[f"repos/{VADGR}/pulls/5/commits?"] = [{"sha": head, "parents": [{"sha": self.w.tip}]}]
        m = self.fetched()
        entry = next(e for e in m.entries if e.path == "sub")
        self.assertEqual(self.bytes(entry.after), f"the submodule commit {self.w.skill_tip}\n".encode())


class MainTests(FetchCase):
    def main(self):
        out, err = io.StringIO(), io.StringIO()
        env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": self.w.docs.tip(), "GITHUB_RUN_ID": "7"}
        store = Path(tempfile.mkdtemp(dir=self.tmp)) / "store"
        real = F.fetch
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(F, "fetch", lambda *a, **kw: real(*a, get=self.gh, **kw)):
            code = F.main(["--store", str(store)])
        return code, out.getvalue().splitlines(), err.getvalue(), store

    def test_it_prints_the_manifest_and_the_skill_or_nothing(self):
        code, out, _, store = self.main()
        self.assertEqual(code, 0)
        self.assertEqual([line.split("=")[0] for line in out], ["manifest", "skill"])
        self.assertTrue((store / out[0].split("=")[1]).is_file())
        self.assertEqual(out[1], f"skill={self.w.skill_tip}")
        self.control(HALT="x")
        code, out, err, store = self.main()
        self.assertEqual((code, out, store.exists()), (0, [], False))
        self.assertIn("HALT", err)

    def test_a_reading_of_the_run_that_fails_exits_1(self):
        self.control(**{"constants.json": "x"})
        code, out, err, _ = self.main()
        self.assertEqual((code, out), (1, []))
        self.assertIn("the fetch failed", err)


if __name__ == "__main__":
    unittest.main()
