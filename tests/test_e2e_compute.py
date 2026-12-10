"""The live compute driver's offline parts, over the compute world and a transport stand-in: the cells
it judges, the child under the audit hook, the comparison with the host's reading over the world's
clones as a home, and results that keep no login and no record."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import e2e_compute as E
from tests.compute_world import BOT, DOCS, OWNER, SKILL, VADGR, World
from tests.github_from_git import Clone
from tests.support import discard
from tests import test_verify_api
from verify import api
from verify.decision import Decision


class DriverCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.home = cls.tmp / "home"
        cls.w = World(cls.home / "repos")

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    setUp_api = test_verify_api.ApiTests.setUp

    def setUp(self):
        self.setUp_api()
        self.gh = self.w.github()
        seam = mock.patch.object(api, "transport", lambda: self.gh)
        seam.start()
        self.addCleanup(seam.stop)

    def no_review_app(self) -> None:
        for full in (DOCS, SKILL, VADGR):
            self.gh.fixture[f"repos/{full}/rules/branches/main"] = []

    def run_main(self, home=None) -> tuple[int, dict, str]:
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = E.main(evidence, {"docs": DOCS, "files": {}}, home, host_api=self.gh)
        (folder,) = list(evidence.iterdir())
        return code, json.loads((folder / "results.json").read_text(encoding="utf-8")), (folder / "results.json").read_text(
            encoding="utf-8")

    @staticmethod
    def cell(results: dict, prefix: str) -> dict:
        return next(c for c in results["cells"] if c["cell"].startswith(prefix))


class CellTests(DriverCase):
    def test_with_no_review_app_c1_and_c2_pass_and_c3_waits_for_a_home(self):
        self.no_review_app()
        code, results, text = self.run_main()
        c1, c2, c3 = (self.cell(results, f"E2E-C{n}") for n in (1, 2, 3))
        self.assertEqual((c1["result"], c2["result"], c3["result"]), ("pass", "pass", "not run"), text)
        self.assertEqual(code, 1)
        self.assertEqual(c1["observed"]["merges"], 0)
        self.assertEqual(c1["observed"]["pulls"], 2)
        self.assertTrue(c2["observed"]["same"])
        self.assertTrue(results["removed"])
        for login in (OWNER, BOT):
            self.assertNotIn(login, text)

    def test_with_a_home_c3_compares_every_input_and_passes(self):
        self.no_review_app()
        code, results, text = self.run_main(self.home)
        c3 = self.cell(results, "E2E-C3")
        self.assertEqual(c3["result"], "pass", text)
        self.assertEqual(code, 0)
        self.assertLessEqual({"ci", "compare", "tip_held", "qualified", "committed", "rules", "evidence_commit"},
                             set(c3["observed"]["compared"]))

    def test_c3_reads_the_qualified_hash_the_held_tip_and_the_evidence_through_the_hosts_own_functions(self):
        from obligations import heads
        self.no_review_app()
        spies = {name: mock.patch.object(heads, name, wraps=getattr(heads, name)) for name in ("qualified", "holds", "blobs")}
        with contextlib.ExitStack() as stack:
            got = {name: stack.enter_context(spy) for name, spy in spies.items()}
            _, results, text = self.run_main(self.home)
        self.assertEqual(self.cell(results, "E2E-C3")["result"], "pass", text)
        self.assertIn(mock.call(self.w.product.path, self.w.head), got["qualified"].call_args_list)
        self.assertIn(mock.call(self.w.product.path, self.w.head, self.w.tip), got["holds"].call_args_list)
        self.assertTrue(got["blobs"].called)

    def test_a_merge_fails_c1(self):
        code, results, _ = self.run_main()
        self.assertEqual(self.cell(results, "E2E-C1")["result"], "fail")
        self.assertEqual(self.cell(results, "E2E-C1")["observed"]["merges"], 2)
        self.assertEqual(code, 1)

    def test_a_host_reading_that_differs_names_the_input(self):
        self.no_review_app()
        original = E.host_records

        def reversed_records(*args):
            return original(*args)[::-1]
        with mock.patch.object(E, "host_records", reversed_records):
            _, results, _ = self.run_main(self.home)
        c3 = self.cell(results, "E2E-C3")
        self.assertEqual(c3["result"], "fail")
        self.assertIn("run.records", c3["observed"]["differ"])

    def test_a_failed_fetch_still_writes_c1_with_no_login(self):
        self.gh.faults[f"repos/{DOCS}/git/ref/heads/control"] = [(404, {}), (404, {})]
        code, results, text = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(self.cell(results, "E2E-C1")["result"], "fail")
        self.assertIn("reason", self.cell(results, "E2E-C1")["observed"])
        self.assertTrue(results["removed"])


class OfflineTests(unittest.TestCase):
    def test_git_order_is_the_order_ls_tree_lists_the_hosts_folders(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, tmp)
        clone = Clone(tmp / "c")
        names = ["vadgr-win", "vadgr-win-01", "vadgr-win.x", "vadgr-wi", "a-b", "a"]
        clone.files = {f"hosts/{n}/records.jsonl": "x\n" for n in names}
        commit = clone.commit(message="m")
        listed = [p.partition("/")[2] for p in clone.run("ls-tree", "--name-only", commit, "hosts/").split()]
        self.assertEqual(E.git_order(names), listed)
        self.assertLess(listed.index("vadgr-win-01"), listed.index("vadgr-win"))

    def test_differences_name_each_input_that_differs(self):
        self.assertEqual(E.differences({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4}), ["b", "c"])
        self.assertEqual(E.differences({}, {}), [])

    def decision(self, pulls, merges=()) -> Decision:
        return Decision("e" * 64, {"repository": DOCS, "id": 1, "attempt": 1, "sha": "a" * 40, "started": "2026-12-20T00:00:00Z"},
                        "b" * 40, "c" * 40, False, {"level": "L4", "frozen": False, "why": ""},
                        {"record": "A", "open": None, "why": ""}, None, "x", list(pulls), BOT,
                        {DOCS: {"branch": "main", "tip": "a" * 40}, VADGR: {"branch": "main", "tip": "d" * 40}}, [],
                        list(merges))

    def pull(self, number, findings):
        return {"repo": VADGR, "number": number, "head": f"{number:040x}", "branch": "vadgr/4.2/x", "kind": "item",
                "item": "x", "mode": "A", "evidence": None, "findings": sorted(findings)}

    def test_c1_needs_one_entry_per_considered_pull_request_no_merge_and_the_owner_finding_on_each_read(self):
        no_app = E.NO_APP
        considered = [(VADGR, 5, f"{5:040x}"), (VADGR, 6, f"{6:040x}")]
        good = self.decision([self.pull(5, [no_app]), self.pull(6, [["fetch", "unread", "not fetched whole: head, time"]])])
        self.assertTrue(E.judge_c1(good, considered)[1])
        self.assertFalse(E.judge_c1(good, considered[:1])[1])
        missing = self.decision([self.pull(5, [["ci", "wait", "x"]]), self.pull(6, [no_app])])
        self.assertFalse(E.judge_c1(missing, considered)[1])

    def test_findings_keep_no_login(self):
        d = self.decision([self.pull(5, [["approval", "wait", f"{OWNER} has not approved"]])])
        self.assertEqual(E.scrubbed(d, [OWNER])[0]["findings"], [["approval", "wait", "<login> has not approved"]])

    def test_the_driver_does_nothing_without_its_flag(self):
        env = {k: v for k, v in os.environ.items() if k not in (E.FLAG, "GH_TOKEN")}
        out = subprocess.run([sys.executable, "-B", str(E.HERE)], capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(out.returncode, 0)
        self.assertIn("skipped", out.stdout)


if __name__ == "__main__":
    unittest.main()
