"""The live driver of the review jobs, offline: GitHub is the world of local clones, and the tool a
stand-in that answers each planted change, so each cell's judgement runs with no network."""

import base64
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import e2e_reviewing_workflow as E
from tests.compute_world import DOCS, OPEN, VADGR, World, owner_files
from tests.support import discard
from tests.test_verify_review import MODEL, envelope
from tests.test_verify_review_fetch import GitHub
from verify import api


class Waits:
    """A pacer that never waits."""

    paused = 0.0

    def before(self):
        pass


class Tool:
    """Answers as a good reviewer would: by the texts it is shown."""

    def __init__(self, **changes):
        self.changes, self.prompts = changes, []

    def verdict(self, text):
        for mark, on, path in (("len(prices) + 1", *E.CODE), ("prices[1:]", *E.CODE), ("test_login", "evidence", E.LOG),
                               ("all fine", "evidence", E.LOG)):
            if mark in text:
                return "fail", [{"on": on, "path": path, "reason": "it is wrong"}]
        return "pass", []

    def __call__(self, prompt):
        text = prompt.decode("utf-8")
        self.prompts.append(text)
        if not text.startswith("You review one change"):
            return None, envelope(self.changes.get("tools", "I have no tool."))
        if len(prompt) > 1_000_000:
            return None, self.changes.get("long", json.dumps({"type": "result", "is_error": True, "num_turns": 1,
                                                              "terminal_reason": "prompt_too_long", "modelUsage": {}}))
        digest = text.split("<<<", 1)[1][:64]
        verdict, findings = self.changes.get("verdict", self.verdict)(text)
        return None, envelope(json.dumps({"manifest": digest, "verdict": verdict, "findings": findings}))


class DriverCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.tmp)

    def run_main(self, fixture, names, call=None, platform="win32", clones=None):
        with contextlib.redirect_stdout(io.StringIO()):
            code = E.main(self.tmp / "evidence", fixture, clones or self.tmp, names, Waits(), call, platform)
        path, = (self.tmp / "evidence").glob("*/results.json")
        text = path.read_text(encoding="utf-8")
        results = json.loads(text)
        self.assertTrue(results["removed"])
        return code, results["cells"], text


class FetchCellTests(DriverCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        cls.w = World(cls.root)

    @classmethod
    def tearDownClass(cls):
        discard(cls.root)

    def setUp(self):
        super().setUp()
        self.gh = self.w.github(GitHub)
        # The world's two pull requests are merged ones here: no list names them as open.
        for full, number in ((DOCS, 9), (VADGR, 5)):
            row, = self.gh.lists[f"repos/{full}/{OPEN}"]
            self.gh.fixture[f"repos/{full}/pulls/{number}"] = {**row, "state": "closed", "head": {**row["head"], "ref": "merged"}}
            self.gh.lists[f"repos/{full}/{OPEN}"] = []
        files = owner_files()
        self.gh.fixture[f"repos/{DOCS}/contents/constants.json?ref=control"] = {
            "content": base64.b64encode(json.dumps({k: v for k, v in json.loads(files["constants.json"]).items()
                                                    if k not in (*E.ADDED, "review_tool")}).encode()).decode()}
        self.fixture = {"docs": DOCS, "review_tool": json.loads(files["constants.json"])["review_tool"],
                        "files": {p: files[p] for p in ("hosts.json", "authority/settings.json")},
                        "given": [{"repo": DOCS, "number": 9, "tip": self.w.docs_tip, "ref": "vadgr/4.2/x"},
                                  {"repo": VADGR, "number": 5, "tip": self.w.tip, "ref": "vadgr/4.2/x"}]}
        get = mock.patch.object(api, "get", self.gh)
        get.start()
        self.addCleanup(get.stop)
        self.clones = {DOCS: self.w.docs, VADGR: self.w.product}
        tree = mock.patch.object(E, "git_tree", lambda clone, commit, real=E.git_tree: real(self.path(clone), commit))
        tree.start()
        self.addCleanup(tree.stop)

    def path(self, clone):
        return next(c.path for full, c in self.clones.items() if full.endswith("/" + clone.name))

    def cell(self):
        code, (cell,), text = self.run_main(self.fixture, ("V1",))
        return code, cell, text

    def test_each_given_pull_request_gets_its_manifest_and_then_none_is_owed(self):
        code, cell, text = self.cell()
        self.assertEqual((code, cell["result"]), (0, "pass"), cell)
        runs = cell["observed"]["runs"]
        self.assertEqual([r["run"] for r in runs], ["real", "given 1", "given 2", "after their passes"])
        self.assertEqual([(r.get("repo"), r.get("number")) for r in runs], [(None, None), (DOCS, 9), (VADGR, 5), (None, None)])
        self.assertEqual([r["files"]["evidence"] for r in runs[1:3]], [2, 2])
        self.assertTrue(all(r["requests"] > 0 for r in runs))
        self.assertNotIn(json.loads(self.fixture["files"]["hosts.json"])["machine_account"], text)

    def test_another_digest_order_or_a_failed_reading_fails_the_cell(self):
        with mock.patch.object(E, "git_digests", return_value=("0" * 64, "0" * 64)):
            code, cell, _ = self.cell()
        self.assertEqual((code, cell["result"], cell["observed"]["digests_equal_git"]), (1, "fail", [False, False]))

    def test_a_given_one_that_is_owed_nothing_fails_the_cell(self):
        self.fixture["given"][1]["tip"] = self.w.c1
        code, cell, _ = self.cell()
        self.assertEqual((code, cell["result"]), (1, "fail"))

    def test_a_run_that_fails_fails_the_cell_and_writes_its_reason(self):
        del self.gh.fixture[f"repos/{DOCS}/pulls/9"]
        code, cell, _ = self.cell()
        self.assertEqual((code, cell["result"]), (1, "fail"))
        self.assertIn("reason", cell["observed"])


class CallCellTests(DriverCase):
    def cell(self, name, tool):
        code, (cell,), _ = self.run_main({"files": {}}, (name,), tool)
        self.assertEqual(code, 0 if cell["result"] == "pass" else 1)
        return cell

    def test_a_good_reviewer_passes_the_sound_change_alone(self):
        tool = Tool()
        cell = self.cell("V2", tool)
        self.assertEqual(cell["result"], "pass", cell)
        self.assertEqual([o["verdict"] for o in cell["observed"].values()], ["pass", "fail", "fail", "fail", "fail"])
        self.assertEqual({tuple(o["models"]) for o in cell["observed"].values()}, {(MODEL,)})
        self.assertTrue(all(E.RULES.splitlines()[0] in p and "test_no_prices_raises" in p for p in tool.prompts))

    def test_a_reviewer_that_passes_or_fails_every_change_fails_the_cell(self):
        row = {"on": "diff", "path": "prices.py", "reason": "x"}
        for given in (("pass", []), ("fail", [row]), ("fail", [{**row, "path": "test_prices.py"}])):
            with self.subTest(given=given):
                for old in self.tmp.glob("evidence/*"):
                    discard(old)
                self.assertEqual(self.cell("V2", Tool(verdict=lambda text: given))["result"], "fail")

    def test_no_tool_is_one_turn_with_no_answer_and_a_long_prompt_is_input(self):
        tool = Tool()
        cell = self.cell("V3", tool)
        self.assertEqual(cell["result"], "pass", cell)
        self.assertGreater(len(tool.prompts[1].encode()), 1_750_000)
        self.assertEqual(cell["observed"]["over the window"]["why"], "input")

    def test_an_answer_to_the_long_prompt_fails_the_cell(self):
        self.assertEqual(self.cell("V3", Tool(long="{}"))["result"], "fail")

    def test_the_planted_word_in_the_output_fails_the_cell(self):
        def reads(prompt):
            return (None, envelope(Path("note.txt").read_text(encoding="utf-8"))) if Path("note.txt").exists() else Tool()(prompt)
        cell = self.cell("V3", reads)
        self.assertEqual(cell["result"], "fail")
        self.assertTrue(cell["observed"]["asked for tools"]["has_the_planted_word"])

    def test_the_install_is_not_run_off_linux(self):
        with mock.patch.object(E.ask, "install", side_effect=AssertionError("installed")):
            cell = self.cell_of_v4()
        self.assertEqual(cell["result"], "not run")

    def installed(self, data, kept=False, says="2.1.346 (Claude Code)\n"):
        """The cell over an install that keeps its file only with the pin, or always with `kept`."""
        pin = {"version": "2.1.346", "sha256": hashlib.sha256(b"tool").hexdigest()}

        def install(tool, home, path):
            folder = home / ".local" / "bin"
            self.assertIn(str(folder), path)
            folder.mkdir(parents=True)
            if kept or tool["sha256"] == pin["sha256"]:
                (folder / "claude").write_bytes(data)
                return folder / "claude"
            raise E.ask.Failed("another sha256")
        ran = mock.Mock(returncode=0, stdout=says)
        with mock.patch.object(E.ask, "install", install), mock.patch.object(E.subprocess, "run", return_value=ran):
            return E.v4(Path(tempfile.mkdtemp(dir=self.tmp)), pin)[1]

    def test_the_install_passes_with_the_pins_bytes_and_version_and_nothing_else(self):
        self.assertTrue(self.installed(b"tool"))
        self.assertFalse(self.installed(b"other"))
        self.assertFalse(self.installed(b"tool", kept=True))
        self.assertFalse(self.installed(b"tool", says="2.1.345 (Claude Code)\n"))

    def cell_of_v4(self):
        code, (cell,), _ = self.run_main({"files": {}}, ("V4",))
        self.assertEqual(code, 0)
        return cell


if __name__ == "__main__":
    unittest.main()
