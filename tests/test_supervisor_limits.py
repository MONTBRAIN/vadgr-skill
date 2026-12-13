"""What one item may cost, read from the records alone."""
import unittest
from dataclasses import replace

from tests.test_work import LINUX, MAC, WIN, assigned, cell, item, rec

from ledger.control import DEFAULT_CONSTANTS
from supervisor import limits

LIMITS = {**DEFAULT_CONSTANTS, "item_attempts_per_state": 5, "cross_platform_fix_rounds": 5, "item_working_clock_s": 86400}


def head(n):
    return f"{n:040x}"


class Life:
    """The records of one item, in the order in which they are written."""

    def __init__(self):
        self.rows, self.epoch, self.host, self.n = [assigned()], 1, WIN, 0
        self.to("planned", "designed", "implementing", "gated", "proving")

    def to(self, *states, **more):
        for state in states:
            self.n += state == "gated"
            was = more.get("from_", "")
            row = item(state=state, epoch=self.epoch, host=self.host, head=head(self.n))
            self.rows.append(replace(row, body={**row.body, "from": was}))
        return self

    def again(self, *states):
        """Back to implementing, and through the states to proving or to those."""
        return self.to("implementing", *(states or ("gated", "proving")))

    def ran(self, result="fail", host=MAC, platform="macos", part="A", rows=None, at=None, qualified=None):
        one = cell(part, result, host, platform, rows=rows)
        h = head(self.n) if at is None else at
        self.rows.append(replace(one, body={**one.body, "head": h, "qualified": qualified or f"q{self.n}"}))
        return self

    def owed(self, qualified=None):
        self.rows.append(rec("obligation", {"item": "i1", "epoch": self.epoch, "head": head(self.n), "qualified": qualified or f"q{self.n}",
                                            "what": "cells", "host": MAC, "platform": "macos", "parts": ["A"]}, self.host))
        return self

    def taken(self, host, state):
        self.epoch, self.host = self.epoch + 1, host
        self.rows.append(assigned(epoch=self.epoch, host=host))
        return self.to(state)

    def worked(self, seconds, host=None, epoch=None):
        self.rows.append(rec("worked", {"item": "i1", "epoch": epoch or self.epoch, "seconds": seconds}, host or self.host))
        return self

    def over(self, **constants):
        return limits.over(self.rows, "i1", {**LIMITS, **constants})


class EntryTests(unittest.TestCase):
    def test_five_entries_pass_and_the_sixth_does_not(self):
        life = Life()
        for _ in range(4):
            life.again()
        self.assertEqual(life.over(), "")
        life.to("implementing")
        self.assertIn("implementing", life.over())
        self.assertIn("item_attempts_per_state", life.over())
        self.assertEqual(life.over(item_attempts_per_state=6), "")

    def test_a_block_and_the_return_to_the_same_state_are_none(self):
        life = Life()
        for _ in range(9):
            life.to("blocked", from_="proving").to("proving")
        self.assertEqual(life.over(item_attempts_per_state=1), "")

    def test_a_return_from_a_block_to_implementing_is_one(self):
        life = Life().to("blocked", from_="proving").to("implementing")
        self.assertIn("implementing", life.over(item_attempts_per_state=1))

    def test_a_block_that_enters_a_state_counts_for_that_state(self):
        life = Life().to("blocked", from_="implementing")
        self.assertIn("implementing", life.over(item_attempts_per_state=1))
        self.assertIn("implementing", life.to("implementing").over(item_attempts_per_state=1))
        self.assertEqual(life.over(item_attempts_per_state=2), "")

    def test_the_order_of_the_hosts_and_of_the_clocks_does_not_count(self):
        life = Life().taken(LINUX, "proving").again()
        want = limits.entries(life.rows, "i1")
        for rows in (sorted(life.rows, key=lambda r: r.host or ""), sorted(life.rows, key=lambda r: r.host or "", reverse=True),
                     [replace(r, at="2026-12-01T00:00:00Z") for r in life.rows]):
            self.assertEqual([e.state for e in limits.entries(rows, "i1")], [e.state for e in want])

    def test_the_first_return_after_a_takeover_at_a_later_state_is_free(self):
        for state, from_ in (("proving", ""), ("gated", ""), ("ready", ""), ("blocked", "proving")):
            life = Life()
            if state == "gated":
                life.rows.pop()             # it got as far as gated
            elif state == "ready":
                life.to("ready")
            life.epoch, life.host = 2, LINUX
            life.rows.append(assigned(epoch=2, host=LINUX))
            life.to(state, from_=from_).again()
            self.assertEqual(life.over(item_attempts_per_state=1), "", state)
            life.again()
            self.assertIn("implementing", life.over(item_attempts_per_state=1), state)

    def test_after_a_takeover_at_implementing_no_return_is_free(self):
        life = Life()
        del life.rows[-2:]
        life.taken(LINUX, "implementing").to("gated", "proving")
        self.assertEqual(life.over(item_attempts_per_state=1), "")
        self.assertIn("implementing", life.again().over(item_attempts_per_state=1))

    def test_after_a_takeover_before_any_code_the_first_entry_counts(self):
        life = Life()
        del life.rows[-3:]
        life.taken(LINUX, "designed").again()
        self.assertEqual(life.over(item_attempts_per_state=1), "")
        self.assertIn("implementing", life.again().over(item_attempts_per_state=1))

    def test_another_item_counts_for_itself(self):
        life = Life()
        life.rows += [item("i2", state) for state in ("planned", "designed", "implementing", "gated", "implementing")]
        self.assertEqual(life.over(item_attempts_per_state=1), "")


class RoundTests(unittest.TestCase):
    def rounds(self, n, **kw):
        life = Life()
        for _ in range(n):
            life.owed().ran(**kw).again()
        return life

    def test_a_lap_after_a_failure_elsewhere_counts_for_the_cell_and_not_for_the_item(self):
        self.assertEqual(self.rounds(5).over(item_attempts_per_state=1), "")
        life = self.rounds(6)
        self.assertIn("A1", life.over(item_attempts_per_state=1))
        self.assertIn("cross_platform_fix_rounds", life.over())
        self.assertEqual(life.over(cross_platform_fix_rounds=6), "")

    def test_two_cells_count_apart(self):
        life = self.rounds(3, part="A")
        for _ in range(3):
            life.owed().ran(part="B").again()
        self.assertEqual(life.over(item_attempts_per_state=1, cross_platform_fix_rounds=3), "")
        self.assertIn("B1", life.owed().ran(part="B").again().over(cross_platform_fix_rounds=3))

    def test_only_a_cell_that_failed_is_counted(self):
        rows = {"A1": {"result": "pass", "observed": "o", "evidence": []}, "A2": {"result": "fail", "observed": "o", "evidence": []}}
        why = self.rounds(2, rows=rows).over(cross_platform_fix_rounds=1)
        self.assertIn("A2", why)
        self.assertNotIn("A1", why)

    def test_with_a_failure_of_its_own_host_too_the_lap_is_the_items(self):
        life = Life().owed().ran().ran(host=WIN, platform="windows").again()
        self.assertIn("implementing", life.over(item_attempts_per_state=1, cross_platform_fix_rounds=0))

    def test_they_stay_rounds_when_the_host_of_the_failures_takes_the_item(self):
        life = self.rounds(3).taken(MAC, "proving")
        self.assertEqual(life.over(item_attempts_per_state=1), "")

    def test_a_cell_that_passed_later_on_that_head_did_not_fail(self):
        life = Life().owed().ran().ran("pass").again()
        self.assertIn("implementing", life.over(item_attempts_per_state=1, cross_platform_fix_rounds=0))

    def test_a_blocked_one_did_not_fail(self):
        self.assertIn("implementing", self.rounds(1, result="blocked").over(item_attempts_per_state=1))

    def test_a_head_that_moved_with_the_same_qualified_one(self):
        # A change of the runbook alone: the result is of the commit before it, and it still counts.
        life = Life().owed("same").ran(at=head(77), qualified="same").again()
        self.assertEqual(life.over(item_attempts_per_state=1), "")

    def test_the_newest_request_on_a_head_says_what_was_judged(self):
        life = Life().owed("old").owed("new").ran(qualified="new").again()
        self.assertEqual(life.over(item_attempts_per_state=1), "")

    def test_a_return_that_a_takeover_asks_for_is_no_round(self):
        life = Life().taken(LINUX, "proving").owed().ran().again()
        self.assertEqual(life.over(item_attempts_per_state=1, cross_platform_fix_rounds=0), "")

    def test_with_no_obligation_the_lap_is_the_items(self):
        for row in (None, {"host": LINUX}, {"opaque": True}):
            life = Life().owed()
            if row is None:
                life.rows.pop()
            else:
                life.rows[-1] = replace(life.rows[-1], **row)
            self.assertIn("implementing", life.ran().again().over(item_attempts_per_state=1), row)


class HoursTests(unittest.TestCase):
    def test_at_the_limit_and_one_second_above_it(self):
        life = Life().worked(86000).worked(400)
        self.assertEqual(life.over(), "")
        self.assertIn("item_working_clock_s", life.worked(1).over())

    def test_of_two_holders(self):
        life = Life().worked(86000).taken(LINUX, "proving").worked(401)
        self.assertIn("item_working_clock_s", life.over())

    def test_a_host_counts_only_for_an_epoch_that_it_held(self):
        life = Life().taken(LINUX, "proving").worked(90000, host=WIN, epoch=2).worked(90000, host=MAC, epoch=1).worked(90000, epoch=7)
        self.assertEqual(life.over(), "")

    def test_one_that_cannot_be_read_counts_nothing(self):
        life = Life().worked(86400)
        for body in ({"seconds": "9"}, {"seconds": True}, {"seconds": -5}, {"epoch": "1"}, {"item": None}):
            life.rows.append(rec("worked", {"item": "i1", "epoch": 1, "seconds": 9, **body}))
        life.rows.append(rec("worked", {"item": "i1", "epoch": 1, "seconds": 9}, opaque=True))
        self.assertEqual(life.over(), "")
        self.assertIn("item_working_clock_s", life.worked(1).over())      # and none of them gives time back


class StateTests(unittest.TestCase):
    def test_no_limit_stops_what_is_proved(self):
        life = Life()
        for _ in range(9):
            life.again()
        life.worked(10**6)
        self.assertNotEqual(life.over(), "")
        for states in (("ready",), ("merged",), ("released",), ("closed",)):
            self.assertEqual(life.to(*states).over(), "", states)
        self.assertEqual(life.to("blocked", from_="ready").over(), "")

    def test_one_that_is_not_there_or_cannot_be_read(self):
        self.assertEqual(limits.over([], "i1", LIMITS), "")
        life = Life().worked(10**6)
        life.rows.append(rec("item", {"item": "i1", "epoch": "1"}))
        self.assertEqual(life.over(), "")

    def test_a_result_that_cannot_be_read_makes_the_lap_the_items(self):
        life = Life().owed()
        life.rows.append(rec("cell", {"item": "i1"}, MAC))
        self.assertIn("implementing", life.again().over(item_attempts_per_state=1))


class OddTests(unittest.TestCase):
    def test_an_assignment_of_an_odd_shape_gives_nobody_a_second(self):
        life = Life().worked(86400)
        for body in ({"epoch": [1]}, {"host": [WIN]}, {"epoch": None, "host": None}):
            life.rows.append(rec("assignment", {"item": "i1", "epoch": 1, "host": WIN, "repos": [], **body}))
        self.assertEqual(life.over(), "")
        self.assertIn("item_working_clock_s", life.worked(1).over())


class ChangedTests(unittest.TestCase):
    def test_what_a_host_brought_about_and_nothing_else(self):
        life = Life()
        base = limits.changed(life.rows)
        gate = rec("gate", {"item": "i1", "epoch": 1, "gate": "suites", "head": head(1), "result": "fail"})
        done = [gate, rec("closure", {"item": "i1", "finding": "f1", "fix": "x"}), cell(host=WIN, platform="windows", result="fail")]
        seen = {base}
        for row in done:
            life.rows.append(row)
            seen.add(limits.changed(life.rows))
        seen.add(limits.changed(life.to("implementing").rows))
        self.assertEqual(len(seen), 5)
        life.rows.append(rec("closure", {"item": "i1", "finding": "f2", "fix": "x"}))
        self.assertNotIn(limits.changed(life.rows), seen)
        now = limits.changed(life.rows)
        life.rows += [replace(row, id=f"again{n}") for n, row in enumerate(done)]
        life.to("blocked", from_="implementing").to("implementing")
        life.rows += [rec("step", {"item": "i1", "epoch": 1, "step": "red", "note": "n"}), rec("worked", {"item": "i1", "epoch": 1, "seconds": 5}), rec("gate", {}, opaque=True)]
        self.assertEqual(limits.changed(life.rows), now)

    def test_another_result_or_head_is_a_change(self):
        gate = {"item": "i1", "epoch": 1, "gate": "suites", "head": head(1), "result": "fail"}
        rows = [rec("gate", gate)]
        for more in ({"result": "pass"}, {"head": head(2)}, {"gate": "lint"}, {"item": "i2"}):
            self.assertNotEqual(limits.changed(rows), limits.changed([*rows, rec("gate", {**gate, **more})]), more)
        failed = [cell(host=WIN, platform="windows", result="fail")]
        self.assertNotEqual(limits.changed(failed), limits.changed([*failed, cell(host=WIN, platform="windows")]))


if __name__ == "__main__":
    unittest.main()
