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
    def of(self, *records, order=(ROW,), released=(), tags=()):
        return [a["item"] for a in P.astray(list(order), facts(*released), list(records), {"o/vadgr": tags})]

    def test_a_patch_until_the_plan_or_a_tag_takes_its_number(self):
        one = gave("patch-vadgr-1.0.1", minor="1.0.1")
        self.assertEqual(self.of(one), [])
        self.assertEqual(self.of(one, tags=("v1.0.0", "x")), [])
        for tag in ("v1.0.1", "v1.1.0"):
            self.assertEqual(self.of(one, tags=("v1.0.0", tag)), ["patch-vadgr-1.0.1"], tag)
        self.assertEqual(self.of(one, order=(ROW, it(9, 2, vadgr=["1.0.1"]))), ["patch-vadgr-1.0.1"])
        self.assertEqual(self.of(one, order=(ROW, it(9, 2, vadgr_mobile=["1.0.1"]))), [])

    def test_a_patch_of_a_product_that_was_not_read_keeps_the_mark_that_it_had(self):
        one, merged = gave("patch-vadgr-1.0.1", minor="1.0.1"), at("patch-vadgr-1.0.1", "merged", minor="1.0.1")
        for records, marked, want in (([one], {"patch-vadgr-1.0.1"}, 1), ([one], set(), 0), ([one, merged], {"patch-vadgr-1.0.1"}, 0)):
            self.assertEqual(len(P.astray([ROW], facts(), records, {}, marked)), want)
        self.assertEqual(P.astray([ROW], facts(), [one], {"o/vadgr": ("v1.0.0",)}, {"patch-vadgr-1.0.1"}), [])

    def test_a_patch_that_has_merged_is_not(self):
        for state, astray in (("ready", True), ("merged", False), ("released", False), ("closed", False)):
            self.assertEqual(self.of(gave("patch-vadgr-1.0.1", minor="1.0.1"), at("patch-vadgr-1.0.1", state, minor="1.0.1"), tags=("v1.0.1",)),
                             ["patch-vadgr-1.0.1"] if astray else [], state)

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
        (got,) = P.astray([it(9, 1, vadgr=["2.0.0"])], facts(), [gave("vadgr-1.0.0"), lost], {})
        self.assertEqual(got, {"item": "vadgr-1.0.0", "phase": 9, "iteration": 1, "repo": "o/vadgr", "minor": "1.0.0"})

    def test_the_values_are_those_of_the_newest_epoch(self):
        rows = [gave("vadgr-1.0.0", THERE, 2, iteration=2), gave("vadgr-1.0.0", HERE, 1)]
        self.assertEqual([P.values(records, "vadgr-1.0.0")["iteration"] for records in (rows, rows[::-1])], [2, 2])

    def test_one_that_never_had_them_is_not_judged(self):
        self.assertEqual(self.of(gave("item-1", phase=None, iteration=None, minor=None)), [])


def defect(key, kinds=("revert",), sources=(), repo="vadgr", at="2027-01-01T00:00:00Z", lease=(1, 1)) -> Record:
    return Record(f"d-{key}-{lease}", HERE, "defect", "2027-01-01T00:00:00Z", {
        "key": key, "repo": repo, "minors": ["1.0.0"], "at": at, "weight": 1, "kinds": list(kinds), "sources": list(sources), "lease": list(lease)})


A, B = "a" * 40, "b" * 40


class DefectTests(unittest.TestCase):
    def asks(self, *sources, tags=("v1.0.0",), after=()):
        (one,), _ = P.defects([defect("k", sources=sources)])
        return P.asks(one, tags, frozenset(after))

    def test_a_revert_asks_until_a_release_holds_it(self):
        self.assertTrue(self.asks(f"revert:{A}", after=[A]))
        self.assertTrue(self.asks(f"revert:{B}", f"revert:{A}", after=[A]))
        self.assertFalse(self.asks(f"revert:{A}", after=[B]))
        self.assertTrue(self.asks(f"revert:{A}", tags=("v9.0.0",), after=[A]))      # a later tag of another line does not hold it

    def test_a_regression_asks_until_a_release_above_its_item(self):
        for item, version in (("vadgr-1.1.0", "1.1.0"), ("patch-vadgr-1.0.10", "1.0.10")):
            source = f"regression:{item}:linux:A1"
            self.assertTrue(self.asks(source, tags=("v1.0.0", f"v{version}")), item)
            self.assertFalse(self.asks(source, tags=(f"v{version}", "v1.2.0")), item)
        self.assertTrue(self.asks("regression:vadgr-1.1.0:linux:A1", tags=()))

    def test_the_other_kinds_ask_for_nothing(self):
        for source in (f"quiet-fix:{A}", "patch:v1.0.1", f"failed-gate:{A}:ci", "regression:item-x:linux:A1", "revert"):
            self.assertFalse(self.asks(source, after=[A]), source)

    def test_the_newest_record_of_each_and_the_oldest_defect_first(self):
        got, bad = P.defects([defect("new", at="2027-01-03T00:00:00Z"), defect("old", sources=["x"], lease=(10, 1)), defect("old", sources=["y"], lease=(9, 9)),
                         defect("old", repo="vadgr-mobile", at="2027-01-02T00:00:00Z"),
                         Record("o", HERE, "defect", "2027-01-01T00:00:00Z", {"key": "z"}, opaque=True)])
        self.assertEqual([(d.key, d.repo, d.sources) for d in got], [("old", "vadgr", ("x",)), ("old", "vadgr-mobile", ()), ("new", "vadgr", ())])
        self.assertEqual(bad, [])                                     # of a schema that is not known: the judge tells that one

    def test_one_that_cannot_be_read_is_named_and_hides_no_other(self):
        for key, bad in (("sources", "x"), ("sources", [5]), ("kinds", None), ("at", 5), ("repo", None), ("repo", ["vadgr"]), ("key", {"a": 1})):
            one = defect("k")
            one.body[key] = bad
            found, unread = P.defects([one, defect("other")])
            self.assertEqual(([d.key for d in found], unread), (["other"], [one.id]), f"{key} {bad}")


class FixTests(unittest.TestCase):
    def of(self, *records, order=(ROW,), repo="o/vadgr", tags=("v1.1.0",), waiting=()):
        return P.fix(list(order), list(records), repo, tags, waiting)

    def test_a_new_patch_of_the_row_below(self):
        self.assertEqual(self.of(), P.Fix("patch-vadgr-1.1.1", 1, {"phase": 9, "iteration": 1, "repo": "o/vadgr", "minor": "1.1.1"}))

    def test_one_that_is_there(self):
        held = [gave("patch-vadgr-1.1.1", minor="1.1.1", epoch=n) for n in (1, 3)]
        self.assertEqual(self.of(*held), P.Fix("patch-vadgr-1.1.1", 3, None))
        self.assertIn("cannot be read", self.of(gave("patch-vadgr-1.1.1", minor="1.1.1", opaque=True)))

    def test_one_that_is_ready_takes_no_more(self):
        there, order = gave("patch-vadgr-1.1.1", minor="1.1.1"), (ROW, it(9, 2, vadgr=["1.1.1"]))
        ready = at("patch-vadgr-1.1.1", "ready", minor="1.1.1")
        self.assertIn("ready", self.of(there, ready))
        blocked = at("patch-vadgr-1.1.1", "blocked", minor="1.1.1")
        for before, held in (("ready", True), ("proving", False)):
            blocked.body["from"] = before
            self.assertEqual(isinstance(self.of(there, blocked), str), held, before)
        self.assertIn("ready", self.of(gave("vadgr-1.1.1", minor="1.1.1"), at("vadgr-1.1.1", "ready", minor="1.1.1"), order=order))
        self.assertEqual(self.of(there, at("patch-vadgr-1.1.1", "proving", minor="1.1.1")), P.Fix("patch-vadgr-1.1.1", 1, None))

    def test_one_that_merged_and_waits_for_nothing_takes_no_more(self):
        """Its release is gone from the line of the product, as when the default branch was set back."""
        for state in ("merged", "released", "closed"):
            self.assertIn(state, self.of(gave("patch-vadgr-1.1.1", minor="1.1.1"), at("patch-vadgr-1.1.1", state, minor="1.1.1")))

    def test_a_version_of_the_plan(self):
        order = (ROW, it(9, 2, vadgr=["1.1.1"]))
        self.assertEqual(self.of(order=order), P.Fix("vadgr-1.1.1", 1, None))
        self.assertEqual(self.of(gave("vadgr-1.1.1", minor="1.1.1", epoch=2), order=order), P.Fix("vadgr-1.1.1", 2, None))

    def test_what_gets_nothing(self):
        self.assertIn("#7", self.of(waiting=({"number": 7},)))
        self.assertIn("#7", self.of(waiting=({"number": 7},), order=(ROW, it(9, 2, vadgr=["1.1.1"]))))
        self.assertIn("released", self.of(tags=("nightly",)))
        self.assertIn("2.0.1", self.of(tags=("v2.0.0",)))

    def test_in_hand_is_what_a_finding_names_on_an_item_that_is_not_astray(self):
        def named(kind, name, item):
            return Record(f"{kind}-{name}-{item}", HERE, kind, "2027-01-01T00:00:00Z", {"item": item, "finding": name})
        rows = [named("finding", "a", "patch-1"), named("owner-finding", "b", "patch-1"), named("finding", "b", "patch-2"), named("gate", "c", "patch-2"),
                Record("o", HERE, "finding", "2027-01-01T00:00:00Z", {"item": "patch-2", "finding": "d"}, opaque=True)]
        self.assertEqual(P.in_hand(rows, {"patch-1"}), {"b": "patch-2"})
        self.assertEqual(P.in_hand(rows, set()), {"a": "patch-1", "b": "patch-1"})

    def test_a_finding_that_was_open_at_the_merge_is_in_no_hand(self):
        item = "patch-vadgr-1.0.1"
        named = Record("f", HERE, "finding", "2027-01-01T00:00:00Z", {"item": item, "finding": "a"})
        closed = Record("c", HERE, "closure", "2027-01-01T00:00:00Z", {"item": item, "finding": "a"})
        for state, held in (("ready", True), ("merged", False), ("released", False), ("closed", False)):
            rows = [gave(item, minor="1.0.1"), at(item, state, minor="1.0.1"), named]
            self.assertEqual((P.in_hand(rows, set()), P.in_hand([*rows, closed], set())), ({"a": item} if held else {}, {"a": item}), state)


if __name__ == "__main__":
    unittest.main()
