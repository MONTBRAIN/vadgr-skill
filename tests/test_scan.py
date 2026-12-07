"""scripts/scan.py: what reaches the two gates, for each event GitHub sends the scan."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scan  # noqa: E402

OLD = "a" * 40
RUN = "b" * 40
MAIN_TIP = "c" * 40


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.seen = []
        self.present = True
        self.codes = {"secret_patterns": 0, "check_no_ai_attribution": 0}
        for name, value in (("exists", lambda sha: self.present), ("gate", self.record),
                            ("default_tip", self.tip)):
            patcher = mock.patch.object(scan, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def record(self, module, args):
        self.seen.append((module.__name__, *args))
        return self.codes[module.__name__]

    def tip(self, event):
        name = event["repository"]["default_branch"]
        if type(name) is not str or not scan.BRANCH_NAME.fullmatch(name):
            raise scan.BadValue(name)
        return MAIN_TIP

    def run_with(self, kind, event, sha=RUN):
        path = Path(self.folder.name) / "event.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        names = {"GITHUB_EVENT_NAME": kind, "GITHUB_EVENT_PATH": str(path), "GITHUB_SHA": sha}
        with mock.patch.dict(os.environ, names):
            return scan.main(), str(path)

    def opened(self, base=OLD, title="$(planted)"):
        return {"pull_request": {"base": {"sha": base}, "title": title},
                "repository": {"default_branch": "main"}}

    def pushed(self, before=OLD, branch="main"):
        return {"before": before, "repository": {"default_branch": branch}}

    def test_both_gates_scan_a_pull_request_from_its_base(self):
        code, path = self.run_with("pull_request", self.opened())
        args = ("--event-file", path, "--git-range", f"{OLD}..{RUN}")
        self.assertEqual((code, self.seen), (0, [("secret_patterns", *args), ("check_no_ai_attribution", *args)]))

    def test_a_pull_request_update_still_scans_from_the_base(self):
        event = {**self.opened(), "before": "d" * 40}
        self.run_with("pull_request", event)
        self.assertEqual({call[-1] for call in self.seen}, {f"{OLD}..{RUN}"})

    def test_a_push_scans_from_its_old_tip(self):
        code, _ = self.run_with("push", self.pushed())
        self.assertEqual(self.seen[0][-1], f"{OLD}..{RUN}")

    def test_a_first_push_or_a_gone_tip_scans_from_the_default_branch(self):
        self.run_with("push", self.pushed(before=scan.NO_COMMIT))
        self.present = False
        self.run_with("push", self.pushed())
        self.assertEqual([s[-1] for s in self.seen], [f"{MAIN_TIP}..{RUN}"] * 4)

    def test_no_range_when_the_start_is_the_run_commit(self):
        _, path = self.run_with("push", self.pushed(before=RUN))
        self.assertEqual(self.seen[0], ("secret_patterns", "--event-file", path))

    def test_any_other_event_scans_only_its_own_text(self):
        _, path = self.run_with("workflow_dispatch", {})
        self.assertEqual(self.seen[1], ("check_no_ai_attribution", "--event-file", path))

    def test_a_value_of_the_wrong_form_stops_before_any_gate(self):
        cases = [("pull_request", self.opened(base="main; id"), RUN),
                 ("push", self.pushed(before=7), RUN),
                 ("push", self.pushed(before=scan.NO_COMMIT, branch="main$(id)"), RUN),
                 ("push", self.pushed(), "HEAD")]
        for kind, event, sha in cases:
            with self.subTest(kind=kind, event=event, sha=sha), self.assertRaises(scan.BadValue):
                self.run_with(kind, event, sha)
        self.assertEqual(self.seen, [])

    def test_a_commit_id_is_forty_lower_case_hex_characters_in_text(self):
        for before in ("A" * 40, "1" * 39, "1" * 40 + "x", int("1" * 40)):
            with self.subTest(before=before), self.assertRaises(scan.BadValue):
                self.run_with("push", self.pushed(before=before))
        self.assertEqual(self.seen, [])

    def test_text_written_in_the_event_reaches_no_argument(self):
        self.run_with("pull_request", self.opened())
        self.assertFalse([a for call in self.seen for a in call if "planted" in a])

    def test_the_exit_code_is_the_larger_gate_code_and_both_gates_always_run(self):
        for secrets, attribution, want in ((1, 0, 1), (0, 1, 1), (2, 1, 2), (0, 0, 0)):
            self.seen.clear()
            self.codes.update(secret_patterns=secrets, check_no_ai_attribution=attribution)
            with self.subTest(secrets=secrets, attribution=attribution):
                self.assertEqual(self.run_with("push", self.pushed())[0], want)
                self.assertEqual(len(self.seen), 2)


class GitTests(unittest.TestCase):
    """The two git questions and the gate call, with git and the gates replaced."""

    def answer(self, code=0, out=""):
        self.asked = []

        def run(args, **kwargs):
            self.asked.append((args, kwargs.get("check", False)))
            return scan.subprocess.CompletedProcess(args, code, stdout=out, stderr="")

        patcher = mock.patch.object(scan.subprocess, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_commit_exists_only_when_git_finds_a_commit_object(self):
        self.answer(code=0)
        self.assertTrue(scan.exists(OLD))
        self.assertEqual(self.asked, [(["git", "cat-file", "-e", OLD + "^{commit}"], False)])
        self.answer(code=1)
        self.assertFalse(scan.exists(OLD))

    def test_the_default_tip_is_the_named_branch_and_must_be_a_commit_id(self):
        self.answer(out=MAIN_TIP + "\n")
        self.assertEqual(scan.default_tip({"repository": {"default_branch": "trunk"}}), MAIN_TIP)
        self.assertEqual(self.asked, [(["git", "rev-parse", "origin/trunk"], True)])
        self.answer(out="fatal: ambiguous argument\n")
        with self.assertRaises(scan.BadValue):
            scan.default_tip({"repository": {"default_branch": "trunk"}})

    def test_a_default_branch_of_the_wrong_form_stops_before_git(self):
        self.answer(out=MAIN_TIP + "\n")
        for name in ("main$(id)", "main;id", 7, ["main"]):
            with self.subTest(name=name), self.assertRaises(scan.BadValue):
                scan.default_tip({"repository": {"default_branch": name}})
        self.assertEqual(self.asked, [])

    def test_a_gate_gets_its_own_name_and_the_arguments_and_its_code_is_kept(self):
        heard = []
        module = mock.Mock(__name__="check_no_ai_attribution", main=lambda: heard.append(list(sys.argv)) or 3)
        with mock.patch.object(sys, "argv", ["scan"]):
            self.assertEqual(scan.gate(module, ["--event-file", "e.json"]), 3)
        self.assertEqual(heard, [["check_no_ai_attribution", "--event-file", "e.json"]])


if __name__ == "__main__":
    unittest.main()
