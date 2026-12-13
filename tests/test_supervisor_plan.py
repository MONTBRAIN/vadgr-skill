"""What of the plan nobody has yet, and what somebody has that the plan no longer names."""
import unittest

from tests.test_verify_mode import PRODUCTS, it

from ledger.records import Record
from supervisor import plan as P
from verify.mode import Facts
from verify.records import Item

HERE, THERE = "vadgr-win-01", "vadgr-linux-01"
ROW = it(9, 1, vadgr=["1.0.0", "1.1.0"], vadgr_mobile=["0.5.0"])


def facts(*released) -> Facts:
    return Facts((), {(repo, v): "2027-01-01T00:00:00Z" for repo, v in released})


def gave(item, host=HERE, epoch=1, phase=9, iteration=1, repo="o/vadgr", minor="1.0.0", opaque=False, **more) -> Record:
    body = {"item": item, "host": host, "epoch": epoch, "repos": [repo, "o/vadgr-docs"], "phase": phase, "iteration": iteration,
            "repo": repo, "minor": minor, **more}
    return Record(f"{item}-{epoch}", HERE, "assignment", "2027-01-01T00:00:00Z", {k: v for k, v in body.items() if v is not None}, opaque=opaque)


def at(item, state, epoch=1, minor="1.0.0", repo="o/vadgr") -> Record:
    return Record(f"i-{item}-{state}", HERE, "item", "2027-01-01T00:00:00Z", Item(item, epoch, state, "", "", "", 9, 1, repo, minor).body())


class MinorsTests(unittest.TestCase):
    def of(self, *records, released=(), row=ROW):
        return [(p.item, p.host) for p in P.minors(row, facts(*released), PRODUCTS, list(records))]

    def test_the_order_of_the_columns_and_of_the_versions(self):
        self.assertEqual(P.minors(ROW, facts(), PRODUCTS, []), [
            P.Planned("vadgr-1.0.0", "o/vadgr", "1.0.0", None), P.Planned("vadgr-1.1.0", "o/vadgr", "1.1.0", None),
            P.Planned("vadgr-mobile-0.5.0", "o/vadgr-mobile", "0.5.0", None)])

    def test_a_released_one_is_passed_over(self):
        self.assertEqual(self.of(released=[("vadgr", "1.0.0")]), [("vadgr-1.1.0", None), ("vadgr-mobile-0.5.0", None)])
        self.assertEqual(self.of(released=[("vadgr-mobile", "1.0.0")])[0], ("vadgr-1.0.0", None))      # of another product

    def test_one_that_any_host_has_is_held_under_any_epoch(self):
        self.assertEqual(self.of(gave("vadgr-1.0.0", THERE), gave("vadgr-1.1.0", HERE, 4), gave("vadgr-1.1.0", THERE, 5)),
                         [("vadgr-1.0.0", THERE), ("vadgr-1.1.0", THERE), ("vadgr-mobile-0.5.0", None)])

    def test_the_newest_epoch_counts_in_any_order(self):
        self.assertEqual(self.of(gave("vadgr-1.0.0", THERE, 5), gave("vadgr-1.0.0", HERE, 4))[0], ("vadgr-1.0.0", THERE))

    def test_one_that_cannot_be_read_is_held_by_nobody_knows(self):
        self.assertEqual(self.of(gave("vadgr-1.0.0", opaque=True))[0], ("vadgr-1.0.0", "?"))
        self.assertEqual(self.of(gave("vadgr-1.0.0", epoch="x"))[0], ("vadgr-1.0.0", "?"))

    def test_a_repository_that_is_no_product_is_named(self):
        row = it(9, 2, vadgr=["1.0.0"], vadgr_cloud=["0.1.0"])
        self.assertEqual((P.unknown(row, PRODUCTS), P.unknown(ROW, PRODUCTS)), (["vadgr-cloud"], []))


class AstrayTests(unittest.TestCase):
    def of(self, *records, order=(ROW,), released=()):
        return [a["item"] for a in P.astray(list(order), facts(*released), list(records))]

    def test_what_the_plan_names_is_not_astray(self):
        self.assertEqual(self.of(gave("vadgr-1.0.0"), gave("vadgr-mobile-0.5.0", repo="o/vadgr-mobile", minor="0.5.0")), [])

    def test_a_row_added_before_the_open_one(self):
        moved = it(9, 2, vadgr=["1.0.0", "1.1.0"], vadgr_mobile=["0.5.0"])
        self.assertEqual(self.of(gave("vadgr-1.0.0"), order=(it(9, 1, vadgr=["0.9.0"]), moved)), ["vadgr-1.0.0"])

    def test_a_version_renamed_or_in_another_column(self):
        self.assertEqual(self.of(gave("vadgr-1.0.9", minor="1.0.9")), ["vadgr-1.0.9"])
        self.assertEqual(self.of(gave("vadgr-mobile-1.0.0", repo="o/vadgr-mobile")), ["vadgr-mobile-1.0.0"])

    def test_one_released_by_hand_until_it_has_merged(self):
        done = [("vadgr", "1.0.0")]
        for state, astray in (("planned", True), ("ready", True), ("blocked", True), ("merged", False), ("released", False), ("closed", False)):
            self.assertEqual(self.of(gave("vadgr-1.0.0"), at("vadgr-1.0.0", state), released=done), ["vadgr-1.0.0"] if astray else [], state)
        self.assertEqual(self.of(gave("vadgr-1.0.0"), released=done), ["vadgr-1.0.0"])

    def test_one_that_was_blocked_after_its_merge_is_not_astray_when_it_is_released(self):
        for before, astray in (("merged", []), ("ready", ["vadgr-1.0.0"])):
            stuck = at("vadgr-1.0.0", "blocked")
            stuck.body["from"] = before
            self.assertEqual(self.of(gave("vadgr-1.0.0"), stuck, released=[("vadgr", "1.0.0")]), astray, before)

    def test_a_closed_one_is_never_astray(self):
        self.assertEqual(self.of(gave("vadgr-1.0.9", minor="1.0.9"), at("vadgr-1.0.9", "closed", minor="1.0.9")), [])

    def test_one_whose_newest_assignment_lost_the_values_is_read_by_the_one_that_has_them(self):
        lost = gave("vadgr-1.0.0", THERE, 2, phase=None, iteration=None, repo="o/vadgr", minor=None)
        (got,) = P.astray([it(9, 1, vadgr=["2.0.0"])], facts(), [gave("vadgr-1.0.0"), lost])
        self.assertEqual(got, {"item": "vadgr-1.0.0", "phase": 9, "iteration": 1, "repo": "o/vadgr", "minor": "1.0.0"})

    def test_the_values_are_those_of_the_newest_epoch(self):
        rows = [gave("vadgr-1.0.0", THERE, 2, iteration=2), gave("vadgr-1.0.0", HERE, 1)]
        self.assertEqual([P.values(records, "vadgr-1.0.0")["iteration"] for records in (rows, rows[::-1])], [2, 2])

    def test_one_that_never_had_them_is_not_judged(self):
        self.assertEqual(self.of(gave("item-1", phase=None, iteration=None, minor=None)), [])


if __name__ == "__main__":
    unittest.main()
