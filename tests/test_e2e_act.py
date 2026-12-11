"""The live act driver's offline run, over the compute world and a write stand-in that refuses every
write: the three GET-only cells and the results they keep. Then the logic of the later merge cells
over a stand-in that applies merges, so their code is proved before any real merge can run."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests import e2e_act as E
from tests.compute_world import BOT, DOCS, OWNER, SKILL, VADGR, World
from tests.github_writes import GitHubWrites
from tests.support import discard
from tests import test_verify_api
from verify import act as A
from verify import api
from verify.compute import decide


class DriverCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = World(cls.tmp / "repos")

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    def setUp(self):
        test_verify_api.ApiTests.setUp(self)
        state = mock.patch.object(api, "_allowed", None)
        state.start()
        self.addCleanup(state.stop)
        for clone, branch in ((self.w.docs, "main"), (self.w.product, "main"), (self.w.skill, "main")):
            self.addCleanup(self.w.put_back, clone, branch, self.w.ref(clone, branch))
        self.gh = self.w.github(GitHubWrites)
        self.gh.refuse = True
        seam = mock.patch.object(api, "transport", lambda: self.gh)
        seam.start()
        self.addCleanup(seam.stop)

    def no_review_app(self) -> None:
        for full in (DOCS, SKILL, VADGR):
            self.gh.fixture[f"repos/{full}/rules/branches/main"] = []

    def run_main(self) -> tuple[int, dict, str]:
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        with contextlib.redirect_stdout(io.StringIO()):
            code = E.main(evidence, {"docs": DOCS, "files": {}})
        (folder,) = list(evidence.iterdir())
        text = (folder / "results.json").read_text(encoding="utf-8")
        return code, json.loads(text), text

    @staticmethod
    def cell(results: dict, prefix: str) -> dict:
        return next(c for c in results["cells"] if c["cell"].startswith(prefix))


class CellTests(DriverCase):
    def test_with_no_review_app_the_three_cells_pass_and_nothing_is_written(self):
        self.no_review_app()
        code, results, text = self.run_main()
        a1, a2, a3 = (self.cell(results, f"E2E-A{n}") for n in (1, 2, 3))
        self.assertEqual((a1["result"], a2["result"], a3["result"]), ("pass", "pass", "pass"), text)
        self.assertEqual(code, 0)
        self.assertEqual([line[:3] for line in a1["observed"]["lines"]],
                         [["skipped", "docs", 9], ["skipped", "vadgr", 5], ["nothing", "vadgr", None]])
        self.assertIn("review owner: the rules name no review app", a1["observed"]["lines"][0][3])
        self.assertEqual(a1["observed"]["asked"], 3)
        self.assertEqual(a3["observed"]["asked"], 2)
        self.assertEqual(a2["observed"]["pulls"], 2)
        self.assertEqual({method for _, method, _ in results["act_requests"]}, {"GET"})
        self.assertEqual(self.gh.writes(), [])
        self.assertTrue(results["removed"])
        for login in (OWNER, BOT):
            self.assertNotIn(login, text)

    def test_a_decision_with_merges_fails_a1_and_still_writes_nothing(self):
        code, results, text = self.run_main()
        a1 = self.cell(results, "E2E-A1")
        self.assertEqual(a1["result"], "fail")
        self.assertEqual(a1["observed"]["merges"], 2)
        self.assertEqual(a1["observed"]["raised"], "")
        lines = a1["observed"]["lines"]
        self.assertEqual([line[:3] for line in lines], [["unknown", "vadgr", 5], ["nothing", "vadgr", None], ["skipped", "docs", 9]])
        self.assertIn("a write outside the list this job allows", lines[0][3])
        self.assertEqual(code, 1)
        self.assertEqual([m for m, _ in self.gh.log if m != "GET"], [])

    def test_a_reread_that_differs_fails_a2(self):
        self.no_review_app()
        real = self.gh.pull

        def moved(full, number):
            row = real(full, number)
            return {**row, "head": {**row["head"], "sha": "f" * 40}} if (full, number) == (VADGR, 5) and row else row

        with mock.patch.object(self.gh, "pull", moved):
            _, results, _ = self.run_main()
        a2 = self.cell(results, "E2E-A2")
        self.assertEqual(a2["result"], "fail")
        self.assertEqual([d["number"] for d in a2["observed"]["differ"]], [5])

    def test_the_machine_account_named_in_a_line_is_removed_from_the_results(self):
        self.no_review_app()
        with mock.patch.object(A, "_findings", lambda pull: f"waits for {BOT}"):
            _, _, text = self.run_main()
        self.assertNotIn(BOT, text)
        self.assertIn("waits for <login>", text)

    def test_a_failed_fetch_still_writes_a1_with_no_login(self):
        self.gh.faults[f"repos/{DOCS}/git/ref/heads/control"] = [(404, {}), (404, {})]
        code, results, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(self.cell(results, "E2E-A1")["result"], "fail")
        self.assertIn("reason", self.cell(results, "E2E-A1")["observed"])
        self.assertTrue(results["removed"])


class PartTests(unittest.TestCase):
    def test_the_named_pull_requests_own_get_takes_the_machine_account_as_author(self):
        answers = {"repos/o/r/pulls/5": api.Answer(200, {"number": 5, "user": {"login": "a-person"}}, "ok"),
                   "repos/o/r/pulls/6": api.Answer(200, {"number": 6, "user": {"login": "a-person"}}, "ok")}
        get = E.Authored(lambda path, *args: answers[path], {"repo": "o/r", "number": 5}, "the-machine")
        self.assertEqual(get("repos/o/r/pulls/6").body["user"]["login"], "a-person")
        self.assertFalse(get.authored)
        self.assertEqual(get("repos/o/r/pulls/5").body["user"]["login"], "the-machine")
        self.assertTrue(get.authored)
        self.assertEqual(answers["repos/o/r/pulls/5"].body["user"]["login"], "a-person")

    def test_the_transport_refuses_every_method_but_get_before_the_inner_one(self):
        seen = []

        class Inner(urllib.request.HTTPSHandler):
            def https_open(self, req):
                seen.append(req.get_method())
                raise OSError("stop here")

        methods = []
        handler = E.GetOnly(Inner(), False, methods)
        for method in ("PUT", "POST", "DELETE", "PATCH"):
            with self.subTest(method=method), self.assertRaises(PermissionError):
                handler.https_open(urllib.request.Request("https://api.github.com/repos/o/r", method=method))
        with self.assertRaises(OSError):
            handler.https_open(urllib.request.Request("https://api.github.com/repos/o/r", method="GET"))
        self.assertEqual(seen, ["GET"])
        self.assertEqual([m for m, _ in methods], ["PUT", "POST", "DELETE", "PATCH", "GET"])

    def test_the_driver_does_nothing_without_its_flag(self):
        env = {k: v for k, v in os.environ.items() if k not in (E.FLAG, "GH_TOKEN")}
        out = subprocess.run([sys.executable, "-B", str(E.HERE)], capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(out.returncode, 0)
        self.assertIn("skipped", out.stdout)


class JudgeTests(unittest.TestCase):
    """E2E-A1 from values: what act asked, what it said and what the wire saw."""

    def decision(self, merges=()):
        from verify.act import Line
        pulls = [{"repo": VADGR, "number": 5, "head": "a" * 40, "findings": [["review", "owner", "no app"]]}]
        d = mock.Mock(run={"repository": DOCS}, pulls=pulls, merges=list(merges), releases=[{"repo": VADGR}])
        return d, [Line("skipped", VADGR, 5, "review owner: no app"), Line("nothing", VADGR, None, "not a candidate: x")]

    def want(self) -> list:
        return [f"repos/{DOCS}", f"repos/{DOCS}/git/ref/heads/main", f"repos/{DOCS}/git/ref/heads/control"]

    def test_a1_passes_on_the_guard_and_the_control_ref_alone(self):
        d, lines = self.decision()
        self.assertTrue(E.judge_a1(d, lines, self.want(), [("GET", "x")], "", "main")[1])

    def test_a1_fails_on_one_more_request_a_merge_a_write_or_a_raise(self):
        d, lines = self.decision()
        self.assertFalse(E.judge_a1(d, lines, self.want() + [f"repos/{VADGR}/pulls/5"], [("GET", "x")], "", "main")[1])
        self.assertFalse(E.judge_a1(d, lines, self.want(), [("GET", "x"), ("PUT", "y")], "", "main")[1])
        self.assertFalse(E.judge_a1(d, lines, self.want(), [("GET", "x")], "ValueError: x", "main")[1])
        merging, lines = self.decision(merges=[{"repo": VADGR, "number": 5}])
        self.assertFalse(E.judge_a1(merging, lines, self.want(), [("GET", "x")], "", "main")[1])


class MergeCellTests(DriverCase):
    """The logic of the cells that need a real merge, over a stand-in that applies one."""

    def setUp(self):
        super().setUp()
        self.gh.refuse = False

    def store(self) -> Path:
        path = Path(tempfile.mkdtemp())
        self.addCleanup(discard, path)
        return path

    def decided(self):
        """The decision without the compute job's release entries: these cells judge the merges."""
        d = decide(self.w.fetched(self.gh, self.store()))
        self.gh.log.clear()
        return replace(d, releases=[])

    def env(self) -> dict:
        return {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": self.w.docs.tip(), "GITHUB_RUN_ID": "7"}

    def acted(self, d) -> list:
        lines, _, _, raised = E.run_act(d, self.env(), api.get, A.WRITES)
        self.assertEqual(raised, "")
        return [(line.what, line.repo, line.number) for line in lines]

    def test_a4_a_merge_is_proved_by_its_reads(self):
        d = self.decided()
        self.assertEqual(self.acted(d), [("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.assertEqual(self.w.product.tip(), self.gh.pull(VADGR, 5)["merge_commit_sha"])

    def test_a5_a_moved_head_is_skipped_and_with_the_reread_bypassed_github_refuses_it(self):
        d = self.decided()
        row = self.gh.pull(VADGR, 5)
        self.gh.pulls[(VADGR, 5)] = {**row, "head": {**row["head"], "sha": "f" * 40}}
        self.assertEqual(self.acted(d)[0], ("skipped", VADGR, 5))
        self.assertEqual(self.gh.writes(), [])
        with mock.patch.object(A, "reread_pull", lambda *args: ""):
            self.assertEqual(self.acted(d), [("refused", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertEqual(self.w.product.tip(), self.w.tip)

    def test_a6_a_lost_answer_is_proved_and_a_lost_request_stops_the_run(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose after"
        self.assertEqual(self.acted(d), [("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.w.put_back(self.w.product, "main", self.w.tip)
        self.w.put_back(self.w.docs, "main", self.w.docs_tip)
        self.gh = self.w.github(GitHubWrites)
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose before"
        self.assertEqual(self.acted(d), [("unknown", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertEqual([p for m, p in self.gh.writes()], [f"repos/{VADGR}/pulls/5/merge"])
        self.assertEqual([(m["repo"], m["number"]) for m in self.decided().merges], [(VADGR, 5), (DOCS, 9)])

    def test_a7_the_second_merge_into_one_repository_is_skipped_as_its_tip_moved(self):
        self.addCleanup(self.w.put_back, self.w.skill, "vadgr-win-01/other", self.w.ref(self.w.skill, "vadgr-win-01/other"))
        other = self.w.on(self.w.skill, "vadgr-win-01/other", {"SKILL.md": "skill, other\n"}, parents=[self.w.skill_tip])
        self.w.open(self.gh, SKILL, 3, self.w.skill_head, "vadgr-win-01/better", self.w.skill_tip)
        self.w.open(self.gh, SKILL, 4, other, "vadgr-win-01/other", self.w.skill_tip)
        d = self.decided()
        self.assertEqual(self.acted(d)[:2], [("merged", SKILL, 3), ("skipped", SKILL, 4)])


if __name__ == "__main__":
    unittest.main()
