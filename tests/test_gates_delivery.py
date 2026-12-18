import contextlib
import io
import json
import unittest
from unittest import mock

from tests.support import git
from tests.test_effects_kinds import FakeApi
from tests.test_effects_run import HOST, REPO
from tests.test_gates_plan import TOKEN, PlanCase

from gates import delivery, mode
from ledger.control import MODE
from oracle.plans import Iteration
from supervisor.worktrees import Registry
from gates.items import REQUIRED
from verify.checks import Finding

OTHER = "c" * 40
DOCS_REPO = "ORG/docs"
PROGRESS = """# Progress

`vadgr` 0.9.9 is planned.

## Shipped

| repo | released | what it made true |
|---|---|---|
| `vadgr-mobile` | **`0.9.9`** | another product |
| `vadgr` | **`0.9.8`** | an older one, and 0.9.9 is next |
{row}
## Phase 0

| `vadgr` | **`0.9.9`** | a row of another table |
"""


class TableTests(unittest.TestCase):
    def test_what_it_decides(self):
        self.assertEqual(set(delivery.GATES), {"ci", "merged-upstream", "released-upstream", "tracker", "clean-trees",
                                               "owner-design", "owner-merge", "review", "review-docs", "decided",
                                               "decided-docs"})
        every = {n for names in REQUIRED.values() for n in names}
        # Nothing is reviewed under a low ceiling, so no move may ask for the review check. And the verifying
        # job wants the item ready first, so no move may ask for its decision.
        self.assertEqual(set(delivery.GATES) - every, {"review", "review-docs", "decided", "decided-docs"})


class DeliveryCase(PlanCase):
    def setUp(self):
        super().setUp()
        self.plan_item()
        self.key = self.open(branch="p", epoch="4")[1]["key"]
        self.path = next(w.path for w in self.registered() if w.key == self.key)
        self.head = self.write({"src/x.txt": "x"})
        self.api = FakeApi()
        patch = mock.patch.object(delivery, "api_of", lambda: self.api)
        patch.start()
        self.addCleanup(patch.stop)
        self.pull = {"number": 7, "state": "open", "merged": False, "merge_commit_sha": OTHER, "head": {"sha": self.head},
                     "base": {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}}}
        self.api.answers[f"repos/{REPO}/pulls/7"] = self.pull
        self.checks([("build", "completed", "success")])

    def checks(self, rows, total=None):
        self.api.answers[f"repos/{REPO}/commits/{self.head}/check-runs?per_page=100&page=1"] = {
            "total_count": len(rows) if total is None else total,
            "check_runs": [{"name": n, "status": s, "conclusion": c} for n, s, c in rows]}
        self.api.answers.setdefault(f"repos/{REPO}/commits/{self.head}/status", {"state": "pending", "total_count": 0})
        self.api.answers.setdefault(f"repos/{REPO}/rules/branches/main", [])

    def gate(self, name, *argv, pr="7"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = delivery.main([name, "--item", "item-1", "--head", self.head, "--pr", pr, *argv, "--nonce", self.nonce, "--token", TOKEN,
                                  "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def result(self, name, *argv):
        return self.gate(name, *argv)[1]["result"]

    def recorded(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "gate"]


class CiTests(DeliveryCase):
    def test_every_check_of_that_head(self):
        self.checks([("build", "completed", "success"), ("win-only", "completed", "skipped"), ("note", "completed", "neutral")])
        code, got = self.gate("ci")
        self.assertEqual((code, got["result"]), (0, "pass"), got)
        self.assertEqual(self.recorded(), [{"item": "item-1", "epoch": 4, "gate": "ci", "head": self.head, "result": "pass", "why": ""}])

    def test_one_that_is_not_green_refuses_and_is_named(self):
        for end in ("failure", "cancelled", "timed_out", "action_required", "stale", "startup_failure", "new-word"):
            self.checks([("build", "completed", "success"), ("macos", "completed", end)])
            got = self.gate("ci")[1]
            self.assertEqual((got["result"], "macos" in got["why"]), ("refused", True), end)

    def test_the_rule_is_the_one_of_the_verifying_workflow(self):
        self.checks([("build", "completed", "success")])
        for kind, want in (("refused", "refused"), ("wait", "error"), ("unread", "error")):
            with mock.patch("verify.checks.ci_row", return_value=Finding("ci", kind, "its words")) as rule:
                got = self.gate("ci")[1]
            self.assertEqual((got["result"], "its words" in got["why"], rule.call_count), (want, True, 1), kind)
        self.checks([("build", "completed", "failure")])
        with mock.patch("verify.checks.ci_row", return_value=None):
            self.assertEqual(self.result("ci"), "pass")

    def test_one_that_runs_is_judged_later(self):
        for status in ("queued", "in_progress", "waiting"):
            self.checks([("build", "completed", "success"), ("macos", status, None)])
            self.assertEqual(self.result("ci"), "error", status)
        self.assertEqual(self.recorded(), [])

    def test_nothing_that_succeeded_is_no_pass(self):
        for rows, want in (([], "error"), ([("build", "completed", "skipped")], "refused")):
            self.checks(rows)
            self.assertEqual(self.result("ci"), want, rows)

    def test_a_list_that_is_not_whole_is_no_answer(self):
        self.checks([("build", "completed", "success")], total=2)
        self.assertEqual(self.result("ci"), "error")
        self.api.answers[f"repos/{REPO}/commits/{self.head}/check-runs?per_page=100&page=1"] = 502
        self.assertEqual(self.result("ci"), "error")

    def test_every_page(self):
        first = [(f"c{n}", "completed", "success") for n in range(100)]
        self.checks(first, total=101)
        self.api.answers[f"repos/{REPO}/commits/{self.head}/check-runs?per_page=100&page=2"] = {
            "total_count": 101, "check_runs": [{"name": "last", "status": "completed", "conclusion": "failure"}]}
        self.assertIn("last", self.gate("ci")[1]["why"])

    def test_the_older_statuses_count_when_there_are_any(self):
        for state, want in (("success", "pass"), ("failure", "refused"), ("error", "refused"), ("pending", "error")):
            self.api.answers[f"repos/{REPO}/commits/{self.head}/status"] = {"state": state, "total_count": 1}
            self.assertEqual(self.result("ci"), want, state)

    def test_the_pull_request_is_of_this_head_and_this_product(self):
        for change in ({"head": {"sha": OTHER}}, {"base": {"ref": "main", "repo": {"full_name": "ORG/other", "default_branch": "main"}}},
                       {"base": {"ref": "side", "repo": {"full_name": REPO, "default_branch": "main"}}}, {"state": "closed"}):
            self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, **change}
            self.assertEqual(self.result("ci"), "refused", change)

    def test_a_pull_request_that_is_not_there(self):
        self.assertEqual(self.gate("ci", pr="8")[1]["result"], "error")
        self.assertEqual(self.gate("ci", pr="7/../8")[1]["result"], "error")

    def test_a_lost_epoch_records_nothing(self):
        self.assign(host="vadgr-linux-01", epoch=5)
        self.assertEqual(self.result("ci"), "error")
        self.assertEqual(self.recorded(), [])


class MergeCase(DeliveryCase):
    def merge(self) -> str:
        git(self.seed, "pull", "-q", self.upstream.as_uri(), "main")
        (self.seed / "merged.txt").write_text("x")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "squashed")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "HEAD:main")
        sha = git(self.seed, "rev-parse", "HEAD").stdout.strip()
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed", "merged": True, "merge_commit_sha": sha}
        return sha


class MergedTests(MergeCase):
    def test_merged_and_on_the_default_branch(self):
        self.merge()
        self.assertEqual(self.gate("merged-upstream")[1]["result"], "pass")

    def test_open_or_closed_without_a_merge(self):
        self.assertEqual(self.result("merged-upstream"), "refused")
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed"}
        self.assertEqual(self.result("merged-upstream"), "refused")

    def test_closed_while_the_branch_has_that_commit_anyway(self):
        sha = self.merge()
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed", "merged": False, "merge_commit_sha": sha}
        self.assertEqual(self.result("merged-upstream"), "refused")

    def test_another_head_was_merged(self):
        sha = self.merge()
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed", "merged": True, "merge_commit_sha": sha,
                                                     "head": {"sha": OTHER}}
        self.assertEqual(self.result("merged-upstream"), "refused")

    def test_a_merge_that_is_not_on_the_default_branch(self):
        self.merge()
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed", "merged": True, "merge_commit_sha": self.head}
        self.assertEqual(self.result("merged-upstream"), "refused")


class ReleasedTests(MergeCase):
    def release(self, at: str, draft=False):
        git(self.seed, "tag", "-f", "v0.9.9", at)
        git(self.seed, "push", "-q", "-f", self.upstream.as_uri(), "v0.9.9")
        self.api.answers[f"repos/{REPO}/releases/tags/v0.9.9"] = {"draft": draft, "tag_name": "v0.9.9"}

    def test_a_published_release_of_a_tag_that_holds_the_merge(self):
        self.release(self.merge())
        self.assertEqual(self.gate("released-upstream")[1]["result"], "pass")

    def test_an_older_tag(self):
        sha = self.merge()
        self.release(f"{sha}^")
        self.assertEqual(self.result("released-upstream"), "refused")

    def test_a_tag_with_no_release(self):
        self.release(self.merge())
        self.api.answers[f"repos/{REPO}/releases/tags/v0.9.9"] = 404
        self.assertEqual(self.result("released-upstream"), "refused")

    def test_a_draft_or_none(self):
        sha = self.merge()
        self.assertEqual(self.result("released-upstream"), "refused")
        self.release(sha, draft=True)
        self.assertEqual(self.result("released-upstream"), "refused")

    def test_a_prerelease_is_not_published(self):
        self.release(self.merge())
        self.api.answers[f"repos/{REPO}/releases/tags/v0.9.9"] = {"draft": False, "prerelease": True, "tag_name": "v0.9.9"}
        self.assertEqual(self.result("released-upstream"), "refused")

    def test_a_tag_that_cannot_be_fetched_is_no_absence(self):
        from ledger import gitcmd
        self.release(self.merge())
        real = delivery.Delivery.fetched

        def fetched(this, name, *refs):
            if any("refs/tags/" in r for r in refs):
                raise gitcmd.GitTimeout(("fetch",), None, "timed out")
            return real(this, name, *refs)

        with mock.patch.object(delivery.Delivery, "fetched", fetched):
            self.assertEqual(self.result("released-upstream"), "error")

    def test_a_release_whose_tag_is_not_there(self):
        self.merge()
        self.api.answers[f"repos/{REPO}/releases/tags/v0.9.9"] = {"draft": False, "tag_name": "v0.9.9"}
        self.assertEqual(self.result("released-upstream"), "refused")


class TrackerTests(DeliveryCase):
    def tracker(self, row):
        (self.docs_seed / "PROGRESS.md").write_text(PROGRESS.format(row=row), newline="\n")
        git(self.docs_seed, "add", "-A")
        git(self.docs_seed, "commit", "-q", "--allow-empty", "-m", "progress")
        git(self.docs_seed, "push", "-q", self.docs.as_uri(), "main")

    def test_the_row_of_the_shipped_table(self):
        self.tracker("| `vadgr` | **`0.9.9`** | it ships |")
        self.assertEqual(self.gate("tracker")[1]["result"], "pass")

    def test_without_it(self):
        for row in ("", "| `vadgr` | `0.9.90` | no |", "| `vadgr-x` | `0.9.9` | no |"):
            self.tracker(row)
            self.assertEqual(self.result("tracker"), "refused", row)

    def test_no_tracker_at_all(self):
        self.assertEqual(self.result("tracker"), "refused")


class CleanTests(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.drop()
        self.api.answers[f"repos/{REPO}/git/ref/heads/{HOST}/p"] = 404
        patch = mock.patch.object(delivery, "fork_of", lambda session, repo: repo)
        patch.start()
        self.addCleanup(patch.stop)

    def drop(self):
        for w in self.registered():
            Registry(self.home).remove(w.key)

    def pushed(self, branch=f"{HOST}/p", item="item-1", host=None):
        self.mine.append("intent", {"key": branch, "kind": "push-branch", "fields": {"repo": REPO, "branch": branch, "commit": self.head},
                                    "reason": "r", "claim": {"by": "assignment", "item": item, "epoch": 4}})
        self.mine.push()

    def test_no_worktree_and_no_branch(self):
        self.pushed()
        self.assertEqual(self.gate("clean-trees")[1]["result"], "pass")

    def test_a_branch_that_is_left(self):
        self.pushed()
        self.api.answers[f"repos/{REPO}/git/ref/heads/{HOST}/p"] = {"object": {"sha": self.head}}
        got = self.gate("clean-trees")[1]
        self.assertEqual((got["result"], f"{HOST}/p" in got["why"]), ("refused", True))

    def test_the_design_branch_is_of_the_iteration_and_not_left_by_the_item(self):
        # Every item of the iteration pushes it, and the patches of the iteration build on it later.
        self.pushed(branch="vadgr/1.14/design")
        self.api.answers[f"repos/{REPO}/git/ref/heads/vadgr/1.14/design"] = {"object": {"sha": self.head}}
        self.assertEqual(self.result("clean-trees"), "pass")

    def test_a_branch_of_another_item_is_not_this_ones(self):
        self.pushed(branch=f"{HOST}/q", item="item-2")
        self.api.answers[f"repos/{REPO}/git/ref/heads/{HOST}/q"] = {"object": {"sha": self.head}}
        self.assertEqual(self.result("clean-trees"), "pass")

    def test_no_answer_is_no_absence(self):
        self.pushed()
        self.api.answers[f"repos/{REPO}/git/ref/heads/{HOST}/p"] = 502
        self.assertEqual(self.result("clean-trees"), "error")

    def test_a_worktree_that_is_left(self):
        self.open(branch="again", epoch="4")
        self.assertEqual(self.result("clean-trees"), "refused")

    def test_an_intent_that_cannot_be_read_is_no_absence(self):
        self.mine.append("intent", {"key": "z", "kind": "push-branch", "fields": 5, "claim": {"item": "item-1"}})
        self.mine.push()
        self.assertEqual(self.result("clean-trees"), "error")


class OwnerCase(DeliveryCase):
    """His approvals, read from GitHub, in the mode that the plan gives the item's iteration, 1.14."""

    def setUp(self):
        super().setUp()
        self.modes, self.schedule, self.open, self.order, self.releases = {"1.14": "A"}, {"1.14": "A"}, None, [], {}
        for name, value in (("settings_of", lambda view: {"owner": "TheOwner", "docs": DOCS_REPO}),
                            ("current", lambda home, view, api, now: mode.Now(self.order, mode.Facts((), self.releases), self.modes, 0, self.open,
                                                                          self.schedule))):
            patch = mock.patch.object(delivery, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.pull["head"] = {"sha": self.head, "ref": "vadgr/1.14/item-1"}
        self.design = {"number": 3, "state": "open", "merged": False, "merged_at": None,
                       "head": {"sha": self.head, "ref": "vadgr/1.14/design"},
                       "base": {"ref": "master", "repo": {"full_name": DOCS_REPO, "default_branch": "master"}}}
        self.api.answers[f"repos/{DOCS_REPO}/pulls/3"] = self.design
        self.evidence()

    def evidence(self, *rows):
        """The open pull requests of the documents."""
        self.api.answers[f"repos/{DOCS_REPO}/pulls?state=open&per_page=100&page=1"] = [
            {"number": number, "head": {"sha": sha, "ref": ref}} for number, sha, ref in rows]

    def reviews(self, repo, number, *rows):
        self.api.answers[f"repos/{repo}/pulls/{number}/reviews?per_page=100&page=1"] = [
            {"user": {"login": login}, "state": state, "commit_id": commit, "submitted_at": at} for login, state, commit, at in rows]

    def approve(self, repo=DOCS_REPO, number=3, commit=None, at="2027-01-01T00:00:00Z"):
        self.reviews(repo, number, ("TheOwner", "APPROVED", commit or self.head, at))


class OwnerDesignTests(OwnerCase):
    def test_his_approval_of_the_head_of_the_design(self):
        self.approve()
        code, got = self.gate("owner-design", pr="3")
        self.assertEqual((code, got["result"], got["why"]), (0, "pass", ""))
        self.assertEqual(self.recorded()[-1]["gate"], "owner-design")
        self.assertNotIn("mode", self.recorded()[-1])

    def test_no_approval_or_another_ones_is_refused(self):
        self.reviews(DOCS_REPO, 3)
        self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "refused")
        self.assertEqual(self.recorded()[-1]["waits"], [f"{DOCS_REPO}#3"])
        self.reviews(DOCS_REPO, 3, ("vadgr-bot", "APPROVED", self.head, "2027-01-01T00:00:00Z"))
        self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "refused")

    def test_an_approval_of_an_older_head_is_refused(self):
        self.approve(commit=OTHER)
        self.assertIn("approved", self.gate("owner-design", pr="3")[1]["why"])

    def test_the_design_of_another_head_branch_or_repository_is_refused(self):
        self.approve()
        for change in ({"head": {"sha": OTHER, "ref": "vadgr/1.14/design"}}, {"head": {"sha": self.head, "ref": "vadgr/1.13/design"}},
                       {"head": {"sha": self.head, "ref": "design/x"}}, {"state": "closed"},
                       {"base": {"ref": "side", "repo": {"full_name": DOCS_REPO, "default_branch": "master"}}},
                       {"base": {"ref": "master", "repo": {"full_name": "ORG/else", "default_branch": "master"}}}):
            self.api.answers[f"repos/{DOCS_REPO}/pulls/3"] = {**self.design, **change}
            self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "refused", change)
            self.assertNotIn("waits", self.recorded()[-1])          # no approval of it would help

    def test_a_merged_design_needs_his_approval_before_the_merge(self):
        merged = {**self.design, "state": "closed", "merged": True, "merged_at": "2027-01-02T00:00:00Z"}
        self.api.answers[f"repos/{DOCS_REPO}/pulls/3"] = merged
        self.approve(at="2027-01-01T00:00:00Z")
        self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "pass")
        self.approve(at="2027-01-03T00:00:00Z")
        self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "refused")

    def test_a_B_iteration_needs_nothing_of_him(self):
        self.modes["1.14"] = "B"
        got = self.gate("owner-design", pr="3")[1]
        self.assertEqual((got["result"], "B iteration" in got["why"]), ("pass", True))
        self.assertNotIn(f"repos/{DOCS_REPO}/pulls/3", self.api.asked)
        # It says which record of his mode it read, so a new one ends it.
        self.assertEqual(self.recorded()[-1]["mode"], mode.digest(None))

    def test_an_iteration_the_plan_does_not_name_is_refused(self):
        self.modes = {"1.13": "A"}
        self.assertIn("1.14", self.gate("owner-design", pr="3")[1]["why"])

    def test_a_mode_that_cannot_be_computed_records_nothing(self):
        def fails(home, view, api, now):
            raise delivery.Unjudged("no answer")
        with mock.patch.object(delivery, "current", fails):
            self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "error")
        self.assertEqual(self.recorded(), [])


class OwnerMergeTests(OwnerCase):
    def test_a_merge_before_his_mode_A_needs_no_approval(self):
        self.schedule = {"1.14": "B"}            # the schedule, his record set aside, made it B
        self.owner_writes(MODE, json.dumps({"schema": 1, "mode": "A", "since": "2027-01-05T00:00:00Z"}), "mode A")
        self.reviews(REPO, 7)
        self.pull.update({"state": "closed", "merged": True, "merged_at": "2027-01-04T00:00:00Z"})
        got = self.gate("owner-merge")[1]
        self.assertEqual((got["result"], "before his mode A" in got["why"]), ("pass", True), got)
        self.pull.update({"merged_at": "2027-01-06T00:00:00Z"})
        self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")

    def test_a_merge_before_his_mode_A_in_an_iteration_the_schedule_made_A_needs_him(self):
        self.schedule = {"1.14": "A"}
        self.owner_writes(MODE, json.dumps({"schema": 1, "mode": "A", "since": "2027-01-05T00:00:00Z"}), "mode A")
        self.reviews(REPO, 7)
        self.pull.update({"state": "closed", "merged": True, "merged_at": "2027-01-04T00:00:00Z"})
        self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")

    def test_his_approval_of_the_head_of_the_implementation(self):
        self.approve(REPO, 7)
        self.assertEqual(self.gate("owner-merge")[1]["result"], "pass")

    def test_no_approval_is_refused(self):
        self.reviews(REPO, 7, ("TheOwner", "APPROVED", self.head, "2027-01-01T00:00:00Z"),
                     ("TheOwner", "CHANGES_REQUESTED", self.head, "2027-01-02T00:00:00Z"))
        self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")

    def test_its_open_evidence_needs_his_approval_too(self):
        self.approve(REPO, 7)
        mine = (9, OTHER, "vadgr/1.14/item-1")
        self.evidence((3, self.head, "vadgr/1.14/design"), (4, OTHER, "vadgr/1.14/item-2"), mine)
        self.reviews(DOCS_REPO, 9)
        got = self.gate("owner-merge")[1]
        self.assertEqual((got["result"], f"{OTHER[:12]} of #9" in got["why"]), ("refused", True), got)
        self.assertEqual(self.recorded()[-1]["waits"], [f"{DOCS_REPO}#9"])
        self.approve(DOCS_REPO, 9)                                  # of another commit
        self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")
        self.approve(DOCS_REPO, 9, commit=OTHER)
        self.assertEqual(self.gate("owner-merge")[1]["result"], "pass")
        self.assertNotIn("waits", self.recorded()[-1])

    def test_it_names_every_pull_request_that_waits_for_him_at_once(self):
        self.reviews(REPO, 7)
        self.evidence((9, OTHER, "vadgr/1.14/item-1"))
        self.reviews(DOCS_REPO, 9)
        got = self.gate("owner-merge")[1]
        self.assertTrue("of #7" in got["why"] and "of #9" in got["why"], got)
        self.assertEqual(self.recorded()[-1]["waits"], [f"{REPO}#7", f"{DOCS_REPO}#9"])

    def test_a_request_that_no_approval_would_help_names_none_that_waits(self):
        self.pull["head"] = {"sha": self.head, "ref": "vadgr/1.13/item-1"}
        self.evidence((9, OTHER, "vadgr/1.14/item-1"))
        self.reviews(DOCS_REPO, 9)
        got = self.gate("owner-merge")[1]
        self.assertEqual((got["result"], "#7 is not on vadgr/1.14/item-1" in got["why"]), ("refused", True), got)
        self.assertNotIn("waits", self.recorded()[-1])

    def test_the_same_answer_is_recorded_once_a_day(self):
        self.reviews(REPO, 7)
        for _ in range(2):
            self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")
        self.assertEqual(len(self.recorded()), 1)
        self.approve(REPO, 7)
        self.assertEqual(self.gate("owner-merge")[1]["result"], "pass")
        self.assertEqual([r["result"] for r in self.recorded()], ["refused", "pass"])
        self.reviews(DOCS_REPO, 3)
        for _ in range(2):
            self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], "refused")
        self.assertEqual(len(self.recorded()), 3)

    def test_documents_that_cannot_be_read_decide_nothing(self):
        self.approve(REPO, 7)
        for row in ({"number": 9}, {"number": 9, "head": None}, {"head": {"sha": OTHER, "ref": "vadgr/1.14/item-1"}}):
            self.api.answers[f"repos/{DOCS_REPO}/pulls?state=open&per_page=100&page=1"] = [row]
            self.assertEqual(self.gate("owner-merge")[1]["result"], "error", row)
        self.assertEqual(self.recorded(), [])

    def test_documents_that_cannot_be_listed_decide_nothing(self):
        self.approve(REPO, 7)
        del self.api.answers[f"repos/{DOCS_REPO}/pulls?state=open&per_page=100&page=1"]
        self.assertEqual(self.gate("owner-merge")[1]["result"], "error")

    def test_another_iterations_branch_is_refused(self):
        self.approve(REPO, 7)
        for ref in ("vadgr/1.13/item-1", "vadgr/1.14/", "feat/x"):
            self.pull["head"] = {"sha": self.head, "ref": ref}
            self.assertEqual(self.gate("owner-merge")[1]["result"], "refused", ref)

    def test_another_items_branch_of_the_same_iteration_is_refused(self):
        self.approve(REPO, 7)
        for ref in ("vadgr/1.14/item-2", "vadgr/1.14/item-1x", "vadgr/1.14/item-1/x", "vadgr/1.14/design"):
            self.pull["head"] = {"sha": self.head, "ref": ref}
            got = self.gate("owner-merge")[1]
            self.assertEqual(got["result"], "refused", ref)
            self.assertIn("vadgr/1.14/item-1", got["why"], ref)

    def test_a_merge_before_his_approval_is_refused(self):
        self.pull.update({"state": "closed", "merged": True, "merged_at": "2027-01-01T00:00:00Z"})
        self.approve(REPO, 7, at="2027-01-02T00:00:00Z")
        self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")

    def test_a_B_iteration_needs_nothing_of_him(self):
        self.modes["1.14"] = "B"
        self.assertEqual(self.gate("owner-merge")[1]["result"], "pass")


class OwnerMinorTests(OwnerCase):
    def test_the_merge_of_a_minor_in_a_B_iteration_asks_for_no_pull_request(self):
        self.modes["1.14"] = "B"
        self.assertEqual(self.gate("owner-merge")[1]["result"], "pass")
        self.assertNotIn(f"repos/{REPO}/pulls/7", self.api.asked)


class OwnerPatchTests(OwnerCase):
    """A patch of iteration 1.14 while 1.15 is open."""

    def setUp(self):
        super().setUp()
        self.open = Iteration(1, 15, {"vadgr": ("1.0.0",)})
        patch = mock.patch.object(delivery, "patch_named", lambda item: ("vadgr", "0.9.9"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_its_merge_has_the_mode_of_the_open_iteration(self):
        self.reviews(REPO, 7)
        for own, opened, want in (("B", "A", "refused"), ("A", "B", "pass"), ("A", "A", "refused")):
            self.modes = {"1.14": own, "1.15": opened}
            self.assertEqual(self.gate("owner-merge")[1]["result"], want, (own, opened))

    def test_one_that_merged_has_the_mode_of_the_iteration_that_was_open_then(self):
        self.order = [Iteration(1, 14, {"vadgr": ("0.9.8",)}), Iteration(1, 15, {"vadgr": ("1.0.0",)}), Iteration(1, 16, {"vadgr": ("1.1.0",)})]
        self.releases = {("vadgr", "0.9.8"): "2026-12-20T00:00:00Z", ("vadgr", "1.0.0"): "2027-01-05T00:00:00Z"}
        self.open = self.order[2]
        self.reviews(REPO, 7)
        self.pull.update({"state": "closed", "merged": True})
        for then, now, at, want in (("B", "A", "2027-01-04T00:00:00Z", "pass"), ("A", "B", "2027-01-04T00:00:00Z", "refused"),
                                    ("A", "B", "2027-01-06T00:00:00Z", "pass")):
            self.modes = {"1.14": "A", "1.15": then, "1.16": now}
            self.pull["merged_at"] = at
            self.assertEqual(self.gate("owner-merge")[1]["result"], want, (then, now, at))

    def test_one_that_merged_before_his_mode_A_is_judged_by_the_schedule_of_that_iteration(self):
        self.order, self.releases = [self.open], {}
        self.modes = {"1.14": "A", "1.15": "A"}
        self.owner_writes(MODE, json.dumps({"schema": 1, "mode": "A", "since": "2027-01-05T00:00:00Z"}), "mode A")
        self.reviews(REPO, 7)
        self.pull.update({"state": "closed", "merged": True, "merged_at": "2027-01-04T00:00:00Z"})
        for own, opened, want in (("A", "B", "pass"), ("B", "A", "refused")):
            self.schedule = {"1.14": own, "1.15": opened}
            self.assertEqual(self.gate("owner-merge")[1]["result"], want, (own, opened))

    def test_with_no_open_iteration_it_needs_him(self):
        self.modes, self.open = {"1.14": "B"}, None
        self.reviews(REPO, 7)
        self.assertEqual(self.gate("owner-merge")[1]["result"], "refused")
        self.approve(REPO, 7)
        self.assertEqual(self.gate("owner-merge")[1]["result"], "pass")

    def test_its_design_has_the_mode_of_its_own(self):
        self.reviews(DOCS_REPO, 3)
        for own, opened, want in (("B", "A", "pass"), ("A", "B", "refused")):
            self.modes = {"1.14": own, "1.15": opened}
            self.assertEqual(self.gate("owner-design", pr="3")[1]["result"], want, (own, opened))


class ForkTests(unittest.TestCase):
    def test_the_place_of_the_branches(self):
        session = mock.Mock()
        with mock.patch.object(delivery, "tools", lambda home, run: mock.Mock(push_url=lambda repo: "https://github.com/bot/vadgr.git")):
            self.assertEqual(delivery.fork_of(session, "ORG/vadgr"), "bot/vadgr")


if __name__ == "__main__":
    unittest.main()
