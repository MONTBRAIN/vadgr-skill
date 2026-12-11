"""The live release driver's offline run, over the compute world and a write stand-in that refuses
every write: the three GET-only cells, what each judges, and that nothing but GET goes out."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import e2e_release as E
from tests.compute_world import DOCS, VADGR, World
from tests.github_writes import GitHubWrites
from tests.support import discard
from tests import test_verify_api
from verify import api

HEX = "c" * 64


class ReleaseDriverTests(unittest.TestCase):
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

    def run_main(self) -> tuple[int, dict]:
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        with contextlib.redirect_stdout(io.StringIO()):
            code = E.main(evidence, {"docs": DOCS, "files": {}})
        (folder,) = list(evidence.iterdir())
        return code, json.loads((folder / "results.json").read_text(encoding="utf-8"))

    def cell(self, results: dict, prefix: str) -> dict:
        (found,) = [c for c in results["cells"] if c["cell"].startswith(prefix)]
        return found

    def release(self, digest: str = f"sha256:{HEX}") -> None:
        self.gh.lists[f"repos/{VADGR}/releases?"] = [
            {"id": 9, "tag_name": "v0.6.0", "draft": False, "assets": [{"name": "vadgr.zip", "digest": digest, "state": "uploaded"}]}]

    def test_the_tip_that_is_no_candidate_passes_r1_with_act_saying_nothing_and_no_write(self):
        code, results = self.run_main()
        r1 = self.cell(results, "E2E-R1")
        self.assertEqual(r1["result"], "pass", r1)
        self.assertEqual([e["repo"] for e in r1["observed"]["entries"]], ["vadgr"])
        self.assertTrue(r1["observed"]["entries"][0]["state"].startswith("not a candidate: "))
        self.assertEqual([line[:3] for line in r1["observed"]["lines"]], [["nothing", "vadgr", None]])
        self.assertEqual(r1["observed"]["methods"], ["GET"])
        self.assertEqual(self.gh.writes(), [])
        self.assertTrue(results["removed"])

    def test_with_no_published_release_r2_is_not_run_and_the_run_still_passes(self):
        code, results = self.run_main()
        self.assertEqual(self.cell(results, "E2E-R2")["result"], "not run")
        self.assertEqual(code, 0)

    def test_a_published_release_with_sha256_digests_passes_r2_and_another_digest_fails_it(self):
        for digest, want in ((f"sha256:{HEX}", "pass"), ("md5:abc", "fail"), (None, "fail")):
            with self.subTest(digest=digest):
                self.gh = self.w.github(GitHubWrites)
                self.gh.refuse = True
                self.release(digest)
                code, results = self.run_main()
                r2 = self.cell(results, "E2E-R2")
                self.assertEqual(r2["result"], want, r2)
                self.assertEqual(r2["observed"]["assets"], 1)
                self.assertEqual(code, 0 if want == "pass" else 1)

    def test_r3_reads_the_count_from_the_attempts_of_a_heads_runs(self):
        tip = self.w.docs.tip("main")
        self.gh.runs[f"repos/{DOCS}/actions/runs?head_sha={tip}&"] = [{"id": 1, "run_attempt": 1}, {"id": 2, "run_attempt": 2}]
        code, results = self.run_main()
        r3 = self.cell(results, "E2E-R3")
        self.assertEqual(r3["result"], "pass", r3)
        self.assertEqual((r3["observed"]["attempts"], r3["observed"]["count"]), ([1, 2], 1))

    def test_judges_fail_on_a_step_a_keyed_run_an_unread_candidate_list_or_a_write(self):
        from verify.act import Line
        entry = {"repo": VADGR, "path": "candidate", "step": "none", "state": "not a candidate: an owner merge",
                 "runs": {"x64": None, "arm64": None}}
        d = mock.Mock(releases=[entry])
        asked = [f"repos/{VADGR}/actions/workflows/candidate.yml/runs?created=x&per_page=100&page=1"]
        lines = [Line("nothing", VADGR, None, entry["state"])]
        self.assertTrue(E.judge_r1(d, asked, lines, [("GET", "x")], "")[1])
        for changed in ({"step": "tag"}, {"runs": {"x64": 5, "arm64": None}}, {"state": "waiting: x"}):
            with self.subTest(changed=changed):
                self.assertFalse(E.judge_r1(mock.Mock(releases=[{**entry, **changed}]), asked, lines, [("GET", "x")], "")[1])
        self.assertFalse(E.judge_r1(d, [], lines, [("GET", "x")], "")[1])
        self.assertFalse(E.judge_r1(d, asked, lines, [("GET", "x"), ("POST", "y")], "")[1])
        self.assertFalse(E.judge_r1(d, asked, [Line("skipped", VADGR, None, "x")], [("GET", "x")], "")[1])
        self.assertIsNone(E.judge_r3(None)[1])
        self.assertFalse(E.judge_r3({"repo": DOCS, "runs": [{"run_attempt": 0}]})[1])


if __name__ == "__main__":
    unittest.main()
