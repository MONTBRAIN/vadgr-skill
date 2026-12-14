"""What the verifying workflow last decided, as the host of the work reads it: why a pull request does
not merge, and why a merged one is not released."""

import unittest
from dataclasses import replace
from unittest import mock

from tests.test_gates_delivery import DOCS_REPO, OTHER, DeliveryCase
from tests.test_effects_run import HOST, REPO
from tests.test_verify_decision import entry, release, releasing, sample

from gates import delivery
from verify.decision import dump
from verify.records import current

LIST = f"repos/{DOCS_REPO}/actions/artifacts?name=decision&per_page=100&page=1"
BASES = {DOCS_REPO: {"branch": "master", "tip": "d" * 40}, REPO: {"branch": "main", "tip": "1" * 40}}
RUN = {"repository": DOCS_REPO, "id": 7, "attempt": 1, "sha": "d" * 40, "started": "2026-12-20T00:00:00Z"}


class DecidedCase(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.files, self.calls, self.no_download = {}, [], False
        for name, value in (("settings_of", lambda view: {"owner": "TheOwner", "docs": DOCS_REPO}), ("download", self.download)):
            patch = mock.patch.object(delivery, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.api.answers[f"repos/{DOCS_REPO}"] = {"default_branch": "master"}
        self.state("proving")

    def download(self, docs, run, folder, name="verdict"):
        self.calls.append((docs, run, name))
        if self.no_download:
            return False
        if run in self.files:
            (folder / f"{name}.json").write_bytes(self.files[run])
        return True

    def state(self, state):
        item = current(self.mine.records(HOST), "item-1")
        self.mine.append("item", replace(item, state=state).body())
        self.mine.push()

    @staticmethod
    def artifact(run, when="2026-12-20T00:10:00Z", branch="master", fork=5, expired=False):
        return {"name": "decision", "created_at": when, "expired": expired,
                "workflow_run": {"id": run, "head_branch": branch, "repository_id": 5, "head_repository_id": fork}}

    def decides(self, *findings, head=None, number=7, repo=REPO):
        self.holds(sample(run=RUN, bases=BASES, merges=[], pulls=[entry(repo, number, head or self.head, findings=sorted(findings))]))

    def holds(self, decision, run=7):
        self.files[run] = dump(decision)
        self.api.answers[LIST] = {"artifacts": [self.artifact(run)]}


class PullTests(DecidedCase):
    def test_a_change_that_weakens_is_refused_with_each_reason(self):
        self.decides(("compare", "lost", '["workflow","ci.yml"]'), ("compare", "owner", '["x","changes a set one path"]'),
                     ("item", "wait", "proving"))
        got = self.gate("decided")[1]
        self.assertEqual(got["result"], "refused", got)
        self.assertEqual(got["why"], 'compare lost: ["workflow","ci.yml"]; compare owner: ["x","changes a set one path"]')
        self.assertEqual([(r["gate"], r["pr"], r["result"]) for r in self.recorded()], [("decided", "7", "refused")])

    def test_a_branch_behind_its_base_is_refused(self):
        for state in ("proving", "ready"):
            self.state(state)
            self.decides(("tip", "refused", "behind the tip"))
            self.assertEqual(self.gate("decided")[1]["why"], "tip refused: behind the tip", state)

    def test_what_another_gate_still_owes_refuses_only_an_item_that_is_ready(self):
        self.decides(("evidence", "refused", "no evidence"), ("item", "refused", "not ready"))
        self.assertEqual(self.result("decided"), "error")
        for state in ("ready", "merged"):           # the evidence of a merged item can still be open
            self.state(state)
            self.decides(("evidence", "refused", "no evidence"))
            got = self.gate("decided")[1]
            self.assertEqual((got["result"], got["why"]), ("refused", "evidence refused: no evidence"), state)

    def test_what_waits_or_cannot_be_read_decides_nothing_and_is_told(self):
        self.state("ready")
        for found in (("ci", "wait", "a check still runs"), ("fetch", "unread", "not fetched whole: bytes, 9"),
                      ("approval", "wait", "the owner"), ("merge", "held", "another release")):
            self.decides(found)
            got = self.gate("decided")[1]
            # The run's time tells a worker whether a later one says the same.
            self.assertEqual((got["result"], got["why"]), ("error", f"{found[0]} {found[1]}: {found[2]} (the run of {RUN['started']})"))
        self.assertEqual(self.recorded(), [])

    def test_nothing_found_is_no_merge(self):
        """The act job reads GitHub again before it merges, and can stop there."""
        self.state("ready")
        self.decides()
        got = self.gate("decided")[1]
        self.assertEqual((got["result"], "not merged" in got["why"], RUN["started"] in got["why"]), ("error", True, True), got)

    def test_a_decision_that_did_not_read_this_head_says_nothing(self):
        for changes in ({"head": OTHER}, {"number": 8}, {"repo": DOCS_REPO}):
            self.decides(("tip", "refused", "behind the tip"), **changes)
            got = self.gate("decided")[1]
            self.assertEqual((got["result"], "has not read" in got["why"], RUN["started"] in got["why"]), ("error", True, True), changes)

    def test_the_documents_pull_request_is_read_in_the_documents(self):
        self.api.answers[f"repos/{DOCS_REPO}/pulls/7"] = {
            **self.pull, "base": {"ref": "master", "repo": {"full_name": DOCS_REPO, "default_branch": "master"}}}
        self.decides(("compare", "lost", "[]"), repo=DOCS_REPO)
        self.assertEqual(self.result("decided-docs"), "refused")
        self.assertEqual(self.result("decided"), "error")

    def test_a_merged_pull_request_has_nothing_more_to_wait_for(self):
        """The owner merges what the job refuses."""
        self.decides(("compare", "lost", "[]"))
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed", "merged": True}
        self.assertEqual(self.result("decided"), "pass")
        self.assertEqual(self.calls, [])

    def test_the_same_answer_is_recorded_once_a_day(self):
        self.decides(("tip", "refused", "behind the tip"))
        self.gate("decided")
        self.gate("decided")
        self.assertEqual(len(self.recorded()), 1)


class NewestTests(DecidedCase):
    def test_the_newest_run_of_the_default_branch(self):
        self.decides(("tip", "refused", "behind the tip"))
        self.files[8] = dump(sample(run=RUN, bases=BASES, merges=[], pulls=[entry(REPO, 7, self.head)]))
        for other in (self.artifact(8, "2026-12-20T00:40:00Z", branch="side"), self.artifact(8, "2026-12-20T00:40:00Z", fork=6),
                      self.artifact(8, "2026-12-20T00:40:00Z", expired=True), self.artifact(8, "2026-12-19T00:40:00Z")):
            self.api.answers[LIST] = {"artifacts": [other, self.artifact(7)]}
            self.assertEqual(self.result("decided"), "refused", other)
        self.api.answers[LIST] = {"artifacts": [self.artifact(7), self.artifact(8, "2026-12-20T00:40:00Z")]}
        self.assertEqual(self.result("decided"), "error")
        self.assertEqual(self.calls[-1], (DOCS_REPO, 8, "decision"))

    def test_no_decision_or_one_that_cannot_be_read_is_no_answer(self):
        self.decides()
        self.no_download = True
        self.assertEqual(self.result("decided"), "error")
        self.no_download = False
        for data in (b"{}", b"\xff", None):
            self.files = {} if data is None else {7: data}
            self.assertEqual(self.result("decided"), "error", data)
        for answer in ({"artifacts": []}, {"artifacts": [{"name": "decision"}]}, {}, 502, 404):
            self.api.answers[LIST] = answer
            self.assertEqual(self.result("decided"), "error", answer)
        self.assertEqual(self.recorded(), [])


class ReleaseTests(DecidedCase):
    def setUp(self):
        super().setUp()
        self.state("merged")
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed", "merged": True}

    def says(self, state, **changes):
        base = release(**{"repo": REPO, "step": "none", "state": state, "assets": [], "version": f"v{self.minor}", **changes})
        self.holds(releasing(run=RUN, bases=BASES, pulls=[], merges=[], reruns=[], releases=[base]))
        got = self.gate("decided")[1]
        return got["result"], got["why"]

    def test_why_a_merged_item_is_not_released(self):
        self.assertEqual(self.says("refused: the candidate failed"), ("refused", f"v{self.minor}: refused: the candidate failed"))
        self.assertEqual(self.says("unread: ValueError: x", version=None, pull=None), ("error", "no version: unread: ValueError: x"))
        self.assertEqual(self.says("no release: the brake is on"), ("error", f"v{self.minor}: no release: the brake is on"))
        self.assertEqual(self.says("released")[0], "pass")
        self.assertEqual(self.says("released", version="v0.0.1"), ("error", "v0.0.1: released"))

    def test_a_decision_with_no_release_of_that_product_says_nothing(self):
        self.holds(releasing(run=RUN, bases=BASES, pulls=[], merges=[], reruns=[], releases=[]))
        self.assertEqual(self.result("decided"), "error")


if __name__ == "__main__":
    unittest.main()
