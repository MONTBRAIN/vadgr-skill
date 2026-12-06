"""The owner's mode of each iteration, computed from the plan, his reviews and the releases."""

import json
import unittest
from unittest import mock

from tests import fake_github as FG
from tests.support import RemoteCase, discard, git
from tests.test_effects_kinds import FakeApi

from gates import mode as M
from gates.desk import Unjudged
from ledger.control import MODE, Mode

OWNER, DOCS = "TheOwner", "o/vadgr-docs"
PRODUCTS = ["o/vadgr", "o/vadgr-mobile"]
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


def it(phase: int, number: int, **versions) -> M.Iteration:
    return M.Iteration(phase, number, {repo.replace("_", "-"): tuple(v) for repo, v in versions.items()})


def pull(phase, number, *, design=False, repo="vadgr", created="2027-01-01T00:00:00Z", merged="2027-01-02T00:00:00Z",
         approved="2027-01-01T12:00:00Z", n=1) -> M.Pull:
    return M.Pull("vadgr-docs" if design else repo, n, phase, number, design, created, merged, approved)


def a_iteration(k: int, start: str, end: str) -> tuple[M.Iteration, list[M.Pull], dict]:
    """Iteration 9.<k>, successful: started at start, done at end."""
    one = it(9, k, vadgr=[f"1.{k}.0"])
    pulls = [pull(9, k, design=True, created=start, merged=start, approved=start, n=k),
             pull(9, k, created=start, merged=end, approved=start, n=100 + k)]
    return one, pulls, {("vadgr", f"1.{k}.0"): end}


def world(*specs) -> tuple[list[M.Iteration], M.Facts]:
    order, pulls, releases = [], [], {}
    for one, p, r in specs:
        order.append(one)
        pulls += p
        releases.update(r)
    return order, M.Facts(tuple(pulls), releases)


def month(m: int, day: int = 1) -> str:
    return f"2027-{m:02d}-{day:02d}T00:00:00Z"


class PlanTests(unittest.TestCase):
    def test_the_iterations_in_their_order(self):
        got = M.iterations(PLANS)
        self.assertEqual([(i.phase, i.number) for i in got], [(0, 1), (0, 2), (1, 1)])
        self.assertEqual(got[0].versions, {"vadgr": ("1.1.0",), "vadgr-mobile": ("1.2.0",)})
        self.assertEqual(got[1].versions, {"vadgr": ("1.3.0", "1.3.1")})
        self.assertEqual(got[2].name, "1.1")

    def test_a_plan_with_no_iteration_is_refused(self):
        with self.assertRaises(ValueError):
            M.iterations("# Plan\n")


class ApprovalTests(unittest.TestCase):
    def review(self, state, commit="h1", login=OWNER, at="2027-01-01T00:00:00Z"):
        return {"user": {"login": login}, "state": state, "commit_id": commit, "submitted_at": at}

    def test_his_approval_of_the_head(self):
        self.assertEqual(M.approval([self.review("APPROVED", at="T1")], OWNER, "h1"), "T1")

    def test_his_login_in_any_case(self):
        self.assertEqual(M.approval([self.review("APPROVED", login="theowner", at="T1")], OWNER, "h1"), "T1")

    def test_an_approval_of_another_head(self):
        self.assertIsNone(M.approval([self.review("APPROVED", commit="h0")], OWNER, "h1"))

    def test_anyone_elses_approval(self):
        self.assertIsNone(M.approval([self.review("APPROVED", login="vadgr-bot")], OWNER, "h1"))

    def test_a_comment_or_a_review_not_yet_sent_changes_nothing(self):
        for later in ("COMMENTED", "PENDING"):
            got = M.approval([self.review("APPROVED", at="T1"), self.review(later, at="T2")], OWNER, "h1")
            self.assertEqual(got, "T1", later)

    def test_a_later_request_for_changes_or_a_dismissal_ends_it(self):
        for later in ("CHANGES_REQUESTED", "DISMISSED", "A_STATE_NOT_KNOWN_HERE"):
            self.assertIsNone(M.approval([self.review("APPROVED"), self.review(later)], OWNER, "h1"), later)

    def test_an_approval_after_a_request_for_changes(self):
        got = M.approval([self.review("CHANGES_REQUESTED", at="T1"), self.review("APPROVED", at="T2")], OWNER, "h1")
        self.assertEqual(got, "T2")

    def test_a_review_with_no_state_ends_an_approval(self):
        bare = {"user": {"login": OWNER}, "commit_id": "h1", "submitted_at": "T2"}
        self.assertIsNone(M.approval([self.review("APPROVED", at="T1"), bare], OWNER, "h1"))

    def test_a_review_that_cannot_be_read_is_none(self):
        self.assertIsNone(M.approval([{"state": "APPROVED"}, "x"], OWNER, "h1"))


class IterationTests(unittest.TestCase):
    def setUp(self):
        self.one, pulls, releases = a_iteration(1, month(1), month(2))
        self.pulls, self.releases = pulls, releases

    def facts(self, pulls=None, releases=None) -> M.Facts:
        return M.Facts(tuple(self.pulls if pulls is None else pulls), self.releases if releases is None else releases)

    def test_a_successful_A_iteration(self):
        facts = self.facts()
        self.assertEqual(M.started(self.one, facts), month(1))
        self.assertTrue(M.run_in_a(self.one, facts))
        self.assertTrue(M.released(self.one, facts))
        self.assertTrue(M.successful(self.one, facts))

    def test_not_released_does_not_count(self):
        self.assertFalse(M.successful(self.one, self.facts(releases={})))

    def test_every_version_is_released(self):
        two = it(9, 1, vadgr=["1.1.0", "1.1.1"])
        self.assertFalse(M.released(two, self.facts()))

    def test_an_iteration_with_no_version_is_never_released(self):
        self.assertFalse(M.released(it(9, 1), self.facts()))

    def test_an_iteration_that_started_before_the_ruling_does_not_count(self):
        early = [pull(9, 1, design=True, created="2026-12-04T23:59:59Z"), *self.pulls[1:]]
        self.assertFalse(M.successful(self.one, self.facts(pulls=early)))

    def test_a_pull_request_merged_without_his_approval_is_not_A(self):
        for which in (0, 1):
            pulls = list(self.pulls)
            pulls[which] = pulls[which]._replace(approved=None)
            self.assertFalse(M.run_in_a(self.one, self.facts(pulls=pulls)), which)

    def test_an_approval_after_the_merge_is_not_A(self):
        pulls = [self.pulls[0], self.pulls[1]._replace(approved=month(3))]
        self.assertFalse(M.run_in_a(self.one, self.facts(pulls=pulls)))

    def test_no_design_or_no_implementation_is_not_A(self):
        self.assertFalse(M.run_in_a(self.one, self.facts(pulls=self.pulls[1:])))
        self.assertFalse(M.run_in_a(self.one, self.facts(pulls=self.pulls[:1])))
        mobile = it(9, 1, vadgr=["1.1.0"], vadgr_mobile=["2.0.0"])
        self.assertFalse(M.run_in_a(mobile, self.facts()))

    def test_an_unmerged_pull_request_needs_nothing(self):
        open_one = pull(9, 1, merged=None, approved=None, n=200)
        self.assertTrue(M.run_in_a(self.one, self.facts(pulls=[*self.pulls, open_one])))

    def test_another_iterations_pull_requests_are_not_its(self):
        other = [p._replace(iteration=2) for p in self.pulls]
        self.assertIsNone(M.started(self.one, self.facts(pulls=other)))
        self.assertFalse(M.run_in_a(self.one, self.facts(pulls=other)))


class ScheduleTests(unittest.TestCase):
    def test_five_A_then_B_then_A(self):
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        order, facts = world(*specs, (it(9, 6, vadgr=["1.6.0"]), [], {}), (it(9, 7, vadgr=["1.7.0"]), [], {}),
                             (it(9, 8, vadgr=["1.8.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([got[i.name] for i in order], ["A"] * 5 + ["B", "A", "B"])
        self.assertEqual(M.count(order, facts, NOW), 5)

    def test_an_iteration_not_released_does_not_count(self):
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        specs[2] = (specs[2][0], specs[2][1], {})
        order, facts = world(*specs, (it(9, 6, vadgr=["1.6.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual(got["9.6"], "A")
        self.assertEqual(M.count(order, facts, NOW), 4)

    def test_the_mode_is_fixed_when_it_starts(self):
        # The sixth started before the fifth was done, so it stays A, and the seventh is the first B.
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 5)]
        fifth = a_iteration(5, month(5), month(7))
        sixth = (it(9, 6, vadgr=["1.6.0"]), [pull(9, 6, design=True, created=month(6), merged=None, approved=None, n=6)], {})
        order, facts = world(*specs, fifth, sixth, (it(9, 7, vadgr=["1.7.0"]), [], {}), (it(9, 8, vadgr=["1.8.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([got[f"9.{k}"] for k in (5, 6, 7, 8)], ["A", "A", "B", "A"])

    def test_rows_released_before_the_ruling_do_not_start_the_alternation(self):
        old = [(it(0, k, vadgr=[f"0.{k}.0"]), [], {("vadgr", f"0.{k}.0"): "2026-01-01T00:00:00Z"}) for k in (1, 2)]
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        order, facts = world(*old, *specs, (it(9, 6, vadgr=["1.6.0"]), [], {}), (it(9, 7, vadgr=["1.7.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        # 9.6 is the first B; the old rows, passed over, take the mode of their place from it.
        self.assertEqual([got[i.name] for i in order], ["A", "B"] + ["A"] * 5 + ["B", "A"])

    def test_a_running_iteration_started_below_five_stays_A_behind_an_old_row(self):
        old = (it(0, 1, vadgr=["0.1.0"]), [], {("vadgr", "0.1.0"): "2026-01-01T00:00:00Z"})
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 5)]
        fifth = a_iteration(5, month(5), month(7))
        running = (it(9, 6, vadgr=["1.6.0"]), [pull(9, 6, design=True, created=month(6), merged=None, approved=None, n=6)], {})
        order, facts = world(old, *specs, fifth, running, (it(9, 7, vadgr=["1.7.0"]), [], {}), (it(9, 8, vadgr=["1.8.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([got[n] for n in ("0.1", "9.6", "9.7", "9.8")], ["A", "A", "B", "A"])

    def test_an_old_row_not_released_and_passed_over_starts_nothing(self):
        old = (it(0, 4, vadgr=["0.9.0"]), [], {})
        stalled = (it(9, 1, vadgr=["1.1.0"]), [pull(9, 1, design=True, created=month(1, 2), merged=None, approved=None, n=1)], {})
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(2, 7)]
        order, facts = world(old, stalled, *specs, (it(9, 7, vadgr=["1.7.0"]), [], {}), (it(9, 8, vadgr=["1.8.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([got[n] for n in ("0.4", "9.1", "9.7", "9.8")], ["A", "A", "B", "A"])

    def test_a_passed_over_row_that_starts_late_moves_nothing(self):
        old, released = (it(0, 4, vadgr=["0.9.0"]), [], {}), (it(0, 1, vadgr=["0.1.0"]), [], {("vadgr", "0.1.0"): "2026-01-01T00:00:00Z"})
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        sixth = (it(9, 6, vadgr=["1.6.0"]), [pull(9, 6, design=True, created=month(6), merged=None, approved=None, n=6)], {})
        seventh = (it(9, 7, vadgr=["1.7.0"]), [pull(9, 7, design=True, created=month(7), merged=None, approved=None, n=7)], {})
        order, facts = world(old, released, *specs, sixth, seventh)
        before = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        late = M.Facts(facts.pulls + (pull(0, 4, design=True, created=month(8), merged=None, approved=None, n=12),), facts.releases)
        after = M.modes(order, late, Mode("schedule", None, ""), NOW)
        self.assertEqual([before[n] for n in ("9.6", "9.7")], ["B", "A"])
        self.assertEqual([after[n] for n in ("9.6", "9.7")], ["B", "A"])

    def late_world(self):
        """9.1 to 9.5 succeed; 9.6 starts at five, merges with his approvals and is released; 9.7 starts
        at six; 9.8 has not started."""
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 7)]
        seventh = (it(9, 7, vadgr=["1.7.0"]), [pull(9, 7, design=True, created=month(8), merged=None, approved=None, n=7)], {})
        return world(*specs, seventh, (it(9, 8, vadgr=["1.8.0"]), [], {}))

    def test_a_late_merge_on_an_old_iteration_moves_nothing(self):
        order, facts = self.late_world()
        before = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([before[n] for n in ("9.6", "9.7", "9.8")], ["B", "A", "B"])
        for approved in (month(9), None):
            late = pull(9, 1, created=month(9), merged=month(9, 2), approved=approved, n=901)
            after = M.modes(order, M.Facts(facts.pulls + (late,), facts.releases), Mode("schedule", None, ""), NOW)
            self.assertEqual([after[n] for n in ("9.6", "9.7", "9.8")], ["B", "A", "B"], approved)

    def test_the_count_at_a_time_reads_what_was_recorded_before_it(self):
        order, facts = self.late_world()
        late = pull(9, 1, created=month(1, 3), merged=month(9, 2), approved=None, n=901)
        later = M.Facts(facts.pulls + (late,), facts.releases)
        # Six succeed. Before the merge the pull request was open, and an open one asks nothing;
        # after it, 9.1 merged a pull request he did not approve.
        self.assertEqual(M.count(order, later, month(8)), 6)
        self.assertEqual(M.count(order, later, month(10)), 5)
        republished = M.Facts(facts.pulls, {**facts.releases, ("vadgr", "1.2.0"): month(9)})
        self.assertEqual(M.count(order, republished, month(8)), 5)

    def test_a_row_started_below_five_is_A_wherever_it_stands(self):
        # 9.8 started early, at a count of two, two places after the first B: it is still A.
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        first_b = (it(9, 6, vadgr=["1.6.0"]), [pull(9, 6, design=True, created=month(6), merged=None, approved=None, n=6)], {})
        early = (it(9, 8, vadgr=["1.8.0"]), [pull(9, 8, design=True, created=month(3, 2), merged=None, approved=None, n=8)], {})
        order, facts = world(*specs, first_b, (it(9, 7, vadgr=["1.7.0"]), [], {}), early)
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([got[n] for n in ("9.6", "9.8")], ["B", "A"])

    def test_the_alternation_goes_on_whatever_each_outcome(self):
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        failed = (it(9, 6, vadgr=["1.6.0"]), [pull(9, 6, design=True, created=month(6), merged=None, approved=None, n=6)], {})
        order, facts = world(*specs, failed, (it(9, 7, vadgr=["1.7.0"]), [], {}), (it(9, 8, vadgr=["1.8.0"]), [], {}))
        got = M.modes(order, facts, Mode("schedule", None, ""), NOW)
        self.assertEqual([got[f"9.{k}"] for k in (6, 7, 8)], ["B", "A", "B"])

    def test_his_mode_A_makes_every_iteration_A(self):
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        order, facts = world(*specs, (it(9, 6, vadgr=["1.6.0"]), [], {}))
        for record in (Mode("A", "2027-02-01T00:00:00Z", ""), Mode("A", None, "authority/mode.json cannot be read")):
            got = M.modes(order, facts, record, NOW)
            self.assertEqual(set(got.values()), {"A"})

    def test_his_mode_B_from_the_next_iteration(self):
        first = a_iteration(1, month(1), month(1, 15))
        running = (it(9, 2, vadgr=["1.2.0"]), [pull(9, 2, design=True, created=month(2), merged=None, approved=None, n=2)], {})
        order, facts = world(first, running, (it(9, 3, vadgr=["1.3.0"]), [], {}))
        got = M.modes(order, facts, Mode("B", month(2, 10), ""), NOW)
        self.assertEqual([got[f"9.{k}"] for k in (1, 2, 3)], ["A", "A", "B"])

    def test_the_schedule_without_his_record(self):
        specs = [a_iteration(k, month(k), month(k, 15)) for k in range(1, 6)]
        order, facts = world(*specs, (it(9, 6, vadgr=["1.6.0"]), [], {}))
        self.assertEqual(M.modes(order, facts, Mode("schedule", None, ""), NOW)["9.6"], "B")
        self.assertEqual(M.modes(order, facts, Mode("A", "2027-11-01T00:00:00Z", ""), NOW)["9.6"], "A")

    def test_the_open_iteration_is_the_first_not_released(self):
        first = a_iteration(1, month(1), month(1, 15))
        order, facts = world(first, (it(9, 2, vadgr=["1.2.0"]), [], {}), (it(9, 3, vadgr=["1.3.0"]), [], {}))
        self.assertEqual(M.open_iteration(order, facts).name, "9.2")
        order, facts = world(first)
        self.assertIsNone(M.open_iteration(order, facts))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.order = [it(9, 1, vadgr=["1.1.0"]), it(9, 2, vadgr=["1.2.0"], vadgr_mobile=["2.0.0"])]
        for repo in (DOCS, *PRODUCTS):
            self.pulls(repo, 1, [])

    def pulls(self, repo, page, rows):
        self.api.answers[f"repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page={page}"] = rows

    def row(self, number, branch, created="2027-01-01T00:00:00Z", merged="2027-01-02T00:00:00Z", head="h"):
        return {"number": number, "head": {"ref": branch, "sha": head}, "created_at": created, "merged_at": merged}

    def read(self) -> M.Facts:
        return M.read_facts(self.api, OWNER, DOCS, PRODUCTS, self.order)

    def test_the_pull_requests_of_an_iteration_and_his_approvals(self):
        self.pulls(DOCS, 1, [self.row(5, "vadgr/9.1/design", head="d1"), self.row(6, "evidence/x"),
                             self.row(7, "vadgr/9.1/other")])
        self.pulls("o/vadgr", 1, [self.row(8, "vadgr/9.1/vadgr-1.1.0", head="v1", merged=None),
                                  self.row(9, "vadgr/9.1/vadgr-1.1.0", head="v2")])
        self.api.answers[f"repos/{DOCS}/pulls/5/reviews?per_page=100&page=1"] = [
            {"user": {"login": OWNER}, "state": "APPROVED", "commit_id": "d1", "submitted_at": "2027-01-01T06:00:00Z"}]
        self.api.answers["repos/o/vadgr/pulls/9/reviews?per_page=100&page=1"] = []
        facts = self.read()
        got = sorted((p.repo, p.number, p.design, p.approved) for p in facts.pulls)
        self.assertEqual(got, [("vadgr", 8, False, None), ("vadgr", 9, False, None),
                               ("vadgr-docs", 5, True, "2027-01-01T06:00:00Z")])
        # No review is read for a pull request that did not merge.
        self.assertNotIn("repos/o/vadgr/pulls/8/reviews?per_page=100&page=1", self.api.asked)

    def test_it_stops_at_the_ruling(self):
        self.pulls(DOCS, 1, [self.row(n, "x", created="2027-01-01T00:00:00Z") for n in range(100)])
        self.pulls(DOCS, 2, [self.row(200, "vadgr/9.1/design", created="2026-12-01T00:00:00Z")])
        self.assertEqual(self.read().pulls, ())
        self.assertNotIn(f"repos/{DOCS}/pulls?state=all&sort=created&direction=desc&per_page=100&page=3", self.api.asked)

    def test_the_releases_of_the_iterations(self):
        self.api.answers["repos/o/vadgr/releases/tags/v1.1.0"] = {"draft": False, "prerelease": False,
                                                                  "published_at": "2027-02-01T00:00:00Z"}
        self.api.answers["repos/o/vadgr/releases/tags/v1.2.0"] = {"draft": False, "prerelease": True,
                                                                  "published_at": "2027-02-02T00:00:00Z"}
        facts = self.read()
        self.assertEqual(facts.releases, {("vadgr", "1.1.0"): "2027-02-01T00:00:00Z"})

    def test_a_column_that_names_no_repository_of_the_settings_is_not_released(self):
        self.order = [it(9, 1, vadgr_spare=["0.1.0"])]
        self.assertEqual(self.read().releases, {})

    def test_no_answer_is_no_result(self):
        self.api.answers[f"repos/{DOCS}/pulls?state=all&sort=created&direction=desc&per_page=100&page=1"] = 502
        with self.assertRaises(Unjudged):
            self.read()
        self.setUp()
        self.api.answers["repos/o/vadgr/releases/tags/v1.1.0"] = None
        with self.assertRaises(Unjudged):
            self.read()

    def test_a_list_that_cannot_be_read_is_no_result(self):
        self.pulls(DOCS, 1, {"not": "a list"})
        with self.assertRaises(Unjudged):
            self.read()
        self.pulls(DOCS, 1, [{"number": 1}])
        with self.assertRaises(Unjudged):
            self.read()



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
