"""What this host began and cannot finish by itself is a condition, and so somebody hears of it."""
import unittest
from datetime import datetime, timedelta, timezone

from tests.support import RemoteCase

from ledger.records import Record
from supervisor import left
from supervisor.cycle import SAME
from supervisor.recovery import FLAG
from supervisor.state import State

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
STALE, DAY = 1200, 86400


def row(kind_, age_s, **body) -> Record:
    at = (NOW - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return Record(id=f"{kind_}-{age_s}-{body.get('key')}", host="h", kind=kind_, at=at, body=body)


def intent(age_s, key="k", kind="push-branch", **fields):
    return row("intent", age_s, key=key, kind=kind, fields=fields)


class EffectsTests(unittest.TestCase):
    def said(self, *rows):
        return left.effects(list(rows), NOW, STALE)

    def test_one_that_is_open_for_long_is_named_with_its_kind(self):
        self.assertIsNone(self.said(intent(STALE)))
        self.assertEqual(self.said(intent(STALE + 1)), "push-branch is not done yet")
        self.assertEqual(self.said(intent(9000), intent(8000, "k2", "issue")), "push-branch is not done yet; issue is not done yet")
        self.assertEqual(self.said(intent(9000, repo="ORG/x", branch="b", commit="c")), "push-branch ORG/x b is not done yet")

    def test_one_that_was_completed_is_not(self):
        for result in ("done", "void", "observed"):
            self.assertIsNone(self.said(intent(9000), row("completion", 60, key="k", result=result, detail="")))
        # Asked again after its end, and open since then.
        again = [intent(9000), row("completion", 8000, key="k", result="done", detail=""), intent(STALE + 5)]
        self.assertEqual(self.said(*again), "push-branch is not done yet")

    def test_one_that_nobody_can_say_of_is_told_for_a_day(self):
        def unsure(age_s):
            return [intent(age_s + 5, kind="pairing-code"), row("completion", age_s, key="k", result="unknown", detail="never repeated")]
        self.assertEqual(self.said(*unsure(DAY)), "pairing-code: it is not known whether it happened")
        self.assertIsNone(self.said(*unsure(DAY + 1)))

    def test_what_cannot_be_read_is_no_effect_and_a_time_that_cannot_be_read_is_old(self):
        odd = intent(9000)
        self.assertIsNone(self.said(Record(id="o", host="h", kind="intent", at=odd.at, body=odd.body, opaque=True)))
        self.assertEqual(self.said(Record(id="o", host="h", kind="intent", at="soon", body=odd.body)), "push-branch is not done yet")


class ResumesTests(RemoteCase):
    def setUp(self):
        super().setUp()
        self.state, self.keys, self.live = State(self.tmp / "home"), ["a", "b"], True
        self.chore = left.resumes_chore(self.state, lambda: self.keys, lambda: self.live)

    def flag(self, *keys):
        self.state.write(FLAG, {"schema": 1, "worktrees": list(keys)})

    def test_a_worktree_that_waits_while_a_session_works(self):
        self.flag()
        self.assertIsNone(self.chore())
        self.flag("b")
        self.assertEqual(self.chore(), "b waits for its resume")
        self.flag("a", "b", "gone")
        self.assertEqual(self.chore(), "a waits for its resume; b waits for its resume")

    def test_with_no_session_it_is_as_it_was(self):
        self.flag("b")
        self.live = False
        self.assertIs(self.chore(), SAME)


class HandoverTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.raised, self.broken = [], [], False

        def raise_it(condition, why):
            self.rows.append(row("escalation", 0, condition=condition, why=why))      # the record comes first
            if self.broken:
                raise RuntimeError("offline")
            self.raised.append((condition, why))
        self.raise_it = raise_it
        self.new()

    def new(self):
        self.chore = left.handovers_chore(lambda: list(self.rows), self.raise_it, lambda: NOW)

    def test_a_change_of_the_skill_that_failed_is_raised_once(self):
        self.rows = [row("handover-failed", 90, **{"from": "a" * 40, "to": "b" * 40, "why": "no acknowledge"}),
                     row("rollback", 60, **{"from": "b" * 40, "to": "a" * 40})]
        for _ in range(3):
            self.assertIsNone(self.chore())
        self.new()
        self.assertIsNone(self.chore())
        self.assertEqual(self.raised, [("handover-failed", f"from {'a' * 8} to {'b' * 8}: no acknowledge"),
                                       ("rollback", f"from {'b' * 8} to {'a' * 8}")])

    def test_a_new_one_is_raised_again_and_an_old_one_never(self):
        body = {"from": "a" * 40, "to": "b" * 40}
        self.rows = [row("rollback", DAY + 1, **body)]
        self.chore()
        self.assertEqual(self.raised, [])
        for _ in range(2):
            self.rows.append(row("rollback", 5, **body))
            self.chore()
        self.assertEqual(len(self.raised), 2)

    def test_one_whose_issue_failed_is_tried_again(self):
        self.rows, self.broken = [row("rollback", 60, **{"from": "a" * 40, "to": "b" * 40})], True
        self.assertIn("offline", self.chore())
        self.broken = False
        self.assertIsNone(self.chore())
        self.assertIsNone(self.chore())
        self.assertEqual(len(self.raised), 1)


if __name__ == "__main__":
    unittest.main()
