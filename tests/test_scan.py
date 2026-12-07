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
        self.codes = {"check_no_secrets": 0, "check_no_ai_attribution": 0}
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
        self.assertEqual((code, self.seen), (0, [("check_no_secrets", *args), ("check_no_ai_attribution", *args)]))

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
        self.assertEqual(self.seen[0], ("check_no_secrets", "--event-file", path))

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

    def test_text_written_in_the_event_reaches_no_argument(self):
        self.run_with("pull_request", self.opened())
        self.assertFalse([a for call in self.seen for a in call if "planted" in a])

    def test_the_exit_code_is_the_larger_gate_code_and_both_gates_always_run(self):
        for secrets, attribution, want in ((1, 0, 1), (0, 1, 1), (2, 1, 2), (0, 0, 0)):
            self.seen.clear()
            self.codes.update(check_no_secrets=secrets, check_no_ai_attribution=attribution)
            with self.subTest(secrets=secrets, attribution=attribution):
                self.assertEqual(self.run_with("push", self.pushed())[0], want)
                self.assertEqual(len(self.seen), 2)


if __name__ == "__main__":
    unittest.main()
