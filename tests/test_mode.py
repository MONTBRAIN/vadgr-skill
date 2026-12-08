"""The owner's mode of each iteration, computed from the plan, his reviews and the releases."""

import json
import unittest
from unittest import mock

from tests import fake_github as FG
from tests.support import RemoteCase, discard, git
from tests.test_effects_kinds import FakeApi

from gates import mode as M
from gates.desk import Unjudged
from ledger.control import MODE

NOW = "2027-12-01T00:00:00Z"

PLANS = """# Plan

## Phase 0: First

### The iterations in this phase

| # | iteration | `vadgr` | `vadgr-mobile` | `vadgr-computer-use` | how it ends |
|---|---|---|---|---|---|
| 1 | first | `1.1.0` | `1.2.0` | frozen | x |
| 2 | second | `1.3.0` (first), then `1.3.1` (fix) | - | - | y |

```
| 9 | an example in a fence | `9.9.9` | - | - | z |
```

## Phase 1: Second

### Not the table

| 7 | a row of another table | `7.7.7` | - | - | w |

### The iterations in this phase

| # | iteration | `vadgr` | `vadgr-mobile` | `vadgr-computer-use` | how it ends |
|---|---|---|---|---|---|
| 1 | third | `2.1.0` | `2.2.0` | `2.3.0` | v |
"""


class CurrentTests(RemoteCase):
    """The plan at the tip of the documents, his settings and his record, read together."""

    def setUp(self):
        super().setUp()
        work = self.tmp / "work"
        git(self.tmp, "clone", "-q", self.remote_url, str(work))
        (work / "PLANS.md").write_text(PLANS, encoding="utf-8", newline="\n")
        git(work, "add", "-A")
        git(work, "commit", "-qm", "plan")
        git(work, "push", "-q", "origin", "HEAD:main")
        git(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.home = self.tmp / "home"
        git(self.tmp, "clone", "-q", self.remote_url, str(self.home / "repos" / "docs"))
        self.work, self.api = work, FakeApi()
        for repo in (FG.DOCS, *FG.PRODUCTS):
            self.api.answers[f"repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page=1"] = []
        self.texts = {"authority/settings.json": json.dumps(FG.SETTINGS)}

    def current(self) -> M.Now:
        view = mock.Mock(control_text=lambda path: self.texts.get(path))
        return M.current(self.home, view, self.api, NOW)

    def test_the_open_iteration_and_its_mode(self):
        got = self.current()
        self.assertEqual([i.name for i in got.order], ["0.1", "0.2", "1.1"])
        self.assertEqual((got.open.name, got.modes["0.1"], got.count), ("0.1", "A", 0))

    def test_it_reads_the_tip_of_the_documents(self):
        (self.work / "PLANS.md").write_text(PLANS.replace("| 1 | third |", "| 2 | third |"), encoding="utf-8", newline="\n")
        git(self.work, "commit", "-qam", "newer")
        git(self.work, "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.current().order[-1].name, "1.2")

    def test_his_mode_B_record(self):
        self.texts[MODE] = json.dumps({"schema": 1, "mode": "B", "since": "2026-12-06T00:00:00Z"})
        self.assertEqual(set(self.current().modes.values()), {"B"})

    def test_a_reading_of_github_that_fails_is_no_result(self):
        self.api.answers[f"repos/{FG.DOCS}/pulls?state=all&sort=created&direction=desc&per_page=100&page=1"] = 502
        with self.assertRaises(Unjudged):
            self.current()
        self.setUp()
        self.api.answers[f"repos/{FG.DOCS}/pulls?state=all&sort=created&direction=desc&per_page=100&page=1"] = [
            {"number": 1}]
        with self.assertRaises(Unjudged):
            self.current()

    def test_what_cannot_be_read_is_no_result(self):
        del self.texts["authority/settings.json"]
        with self.assertRaises(Unjudged):
            self.current()
        self.setUp()
        discard(self.home / "repos" / "docs")
        with self.assertRaises(Unjudged):
            self.current()
        self.setUp()
        (self.work / "PLANS.md").write_text("# no plan\n", encoding="utf-8", newline="\n")
        git(self.work, "commit", "-qam", "empty")
        git(self.work, "push", "-q", "origin", "HEAD:main")
        with self.assertRaises(Unjudged):
            self.current()


if __name__ == "__main__":
    unittest.main()
