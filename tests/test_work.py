import unittest
from datetime import datetime, timedelta, timezone

from commands import work as W
from ledger.control import DEFAULT_CONSTANTS as C
from ledger.records import Record

WIN, WSL, LINUX, MAC = "vadgr-win-01", "vadgr-wsl-01", "vadgr-linux-01", "vadgr-macos-01"
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
HEAD, Q = "a" * 40, "q" * 64


def at(age_s: int) -> str:
    return (NOW - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


_COUNT = iter(range(10**9))


def rec(kind, body, host=WIN, age_s=60, opaque=False):
    return Record(id=f"r{next(_COUNT)}", host=host, kind=kind, at=at(age_s), body=body, opaque=opaque)


def assigned(item="i1", epoch=1, host=WIN, age_s=90000):
    return rec("assignment", {"item": item, "epoch": epoch, "host": host, "repos": ["o/vadgr"]}, host, age_s)


def item(name="i1", state="proving", epoch=1, why="", iteration=14, repo="o/vadgr", minor="0.4.9", host=WIN, age_s=60, head=HEAD, **more):
    return rec("item", {"item": name, "epoch": epoch, "state": state, "head": head, "from": "", "why": why, "phase": 1,
                        "iteration": iteration, "repo": repo, "minor": minor}, host, age_s, **more)


def ask(host=MAC, parts=("A",), what="cells", platform="macos", name="i1", by=WIN, definitions=None, epoch=1, kind="obligation", **more):
    given = {p: {f"{p}{n}": "d" for n in range(1, 4)} for p in parts} if definitions is None else definitions
    return rec(kind, {"item": name, "epoch": epoch, "head": HEAD, "qualified": Q, "what": what, "host": host, "platform": platform,
                      "parts": list(parts), "why": "", "definitions": given, "repo": "o/vadgr-computer-use", "branch": "b"}, by, **more)


def cell(part="A", result="pass", host=MAC, platform="macos", name="i1", rows=None, **more):
    rows = rows or {f"{part}{n}": {"result": result, "observed": "seen", "evidence": []} for n in range(1, 4)}
    return rec("cell", {"item": name, "epoch": 1, "platform": platform, "head": HEAD, "qualified": Q, "part": part, "cells": rows,
                        "result": result, "artifact": "", "definitions": {k: "d" for k in rows}}, host, **more)


class WorksTests(unittest.TestCase):
    def of(self, *records):
        return W.works(list(records), NOW)

    def test_each_item_that_is_not_closed_with_its_holder(self):
        found, bad = self.of(assigned(), item(), assigned("i2"), item("i2", "closed"))
        self.assertEqual(([w.item for w in found], bad), (["i1"], []))
        self.assertEqual((found[0].repo, found[0].minor, found[0].iteration, found[0].state, found[0].host, found[0].epoch),
                         ("o/vadgr", "0.4.9", 14, "proving", WIN, 1))

    def test_the_newest_iteration_first_and_a_blocked_item_first_in_it(self):
        found, _ = self.of(item("a", iteration=13), item("c", "blocked"), item("e"), item("b"), item("d", iteration=15))
        self.assertEqual([w.item for w in found], ["d", "c", "b", "e", "a"])

    def test_a_new_epoch_is_another_hosts(self):
        found, _ = self.of(assigned(), item(), assigned(epoch=2, host=LINUX), item("i1", "gated", epoch=2, host=LINUX))
        self.assertEqual((found[0].state, found[0].host, found[0].epoch), ("gated", LINUX, 2))

    def test_an_epoch_that_its_new_holder_has_not_planned_yet(self):
        found, _ = self.of(assigned(), item(), assigned(epoch=2, host=LINUX))
        self.assertEqual((found[0].state, found[0].host, found[0].epoch), ("proving", LINUX, 2))

    def test_the_age_is_since_it_came_to_its_state_and_no_later_record_resets_it(self):
        found, _ = self.of(item("i1", "proving", age_s=9000), item("i1", "blocked", why="no phone", age_s=7200),
                           rec("step", {"item": "i1", "step": "verify"}, age_s=5), item("i1", "blocked", epoch=2, why="no phone", age_s=60))
        self.assertEqual((found[0].age_s, found[0].why), (7200, "no phone"))

    def test_a_time_that_cannot_be_read_is_no_age(self):
        odd = item("i1", "blocked")
        odd = Record(odd.id, odd.host, odd.kind, "yesterday", odd.body)
        self.assertIsNone(self.of(odd)[0][0].age_s)

    def test_one_of_a_newer_schema_after_a_good_one_is_unreadable_and_not_its_old_state(self):
        found, bad = self.of(item(age_s=60), item("i1", "blocked", opaque=True, age_s=5), item("i2"))
        self.assertEqual(([w.item for w in found], bad), (["i2"], ["i1 unreadable"]))

    def test_a_readable_one_after_it_is_the_state(self):
        found, bad = self.of(item(opaque=True, age_s=60), item("i1", "ready", age_s=5))
        self.assertEqual(([w.state for w in found], bad), (["ready"], []))

    def test_one_with_a_wrong_field_is_unreadable(self):
        found, bad = self.of(item("i1", "Proving"), item("i2"))
        self.assertEqual(([w.item for w in found], bad), (["i2"], ["i1 unreadable"]))

    def test_one_that_names_no_item_names_its_host_once(self):
        odd = rec("item", {"state": "blocked"}, LINUX), rec("item", {}, LINUX, opaque=True)
        self.assertEqual(self.of(*odd, item())[1], ["linux-01 items unreadable"])


class OwedTests(unittest.TestCase):
    HOSTS = [WIN, WSL, LINUX, MAC]

    def of(self, *records):
        return W.owed([assigned(), item(), *records], self.HOSTS)

    def counts(self, *records):
        found, bad = self.of(*records)
        return [(o.host, o.platform, o.what, o.left, o.of) for o in found], bad

    def test_the_cells_left_of_those_asked(self):
        self.assertEqual(self.counts(ask(parts=("A", "B"))), ([(MAC, "macos", "cells", 6, 6)], []))
        self.assertEqual(self.counts(ask(parts=("A", "B")), cell("A")), ([(MAC, "macos", "cells", 3, 6)], []))
        self.assertEqual(self.counts(ask(), cell("A")), ([(MAC, "macos", "cells", 0, 3)], []))

    def test_a_part_that_failed_is_left_whole_with_most_cells_passed(self):
        rows = {"A1": {"result": "pass"}, "A2": {"result": "pass"}, "A3": {"result": "fail"}}
        self.assertEqual(self.counts(ask(), cell("A", "fail", rows=rows))[0], [(MAC, "macos", "cells", 3, 3)])

    def test_a_part_with_no_definitions_counts_as_one_cell(self):
        self.assertEqual(self.counts(ask(parts=("A", "B"), definitions={"A": {"A1": "d", "A2": "d"}}))[0], [(MAC, "macos", "cells", 3, 3)])

    def test_what_was_asked_for_a_blocked_item_is_not_shown_as_owed(self):
        for state, rows in (("proving", 1), ("blocked", 0)):
            self.assertEqual(len(W.owed([assigned(), item(state=state), ask()], [MAC])[0]), rows, state)

    def test_asks_of_two_items_are_two_rows(self):
        found, _ = self.of(ask(), assigned("i2"), item("i2"), ask(name="i2"))
        self.assertEqual([(o.item, o.repo) for o in found], [("i1", "o/vadgr-computer-use"), ("i2", "o/vadgr-computer-use")])

    def test_another_ask_is_one_of_one(self):
        self.assertEqual(self.counts(ask(LINUX, (), "wsl-archive", "linux"), ask(MAC, (), "code-review", None, kind="request"))[0],
                         [(LINUX, "linux", "wsl-archive", 1, 1), (MAC, None, "code-review", 1, 1)])

    def test_a_reassigned_one_is_of_its_new_host(self):
        from obligations.named import name_of
        one = ask()
        moved = rec("judgement", {"what": "reassign", "id": name_of(one), "host": LINUX, "lease": [1, 1]})
        self.assertEqual([r[0] for r in self.counts(one, moved)[0]], [LINUX])

    def test_an_ask_that_cannot_be_read_names_its_writer_and_hides_no_other(self):
        for odd in (ask(opaque=True, by=LINUX), rec("obligation", {"host": MAC, "item": "i1"}, LINUX),
                    ask(parts=(["A"],), definitions={}, by=LINUX)):
            rows, bad = self.counts(odd, ask())
            self.assertEqual((rows, bad), ([(MAC, "macos", "cells", 3, 3)], ["owes: linux-01 unreadable"]), odd)

    def test_a_cell_that_cannot_be_read_hides_the_counts_of_its_item_alone(self):
        for odd in (cell(opaque=True), rec("cell", {"item": "i1"}, MAC)):
            found, bad = self.of(odd, ask(), assigned("i2"), item("i2"), ask(name="i2"), ask(LINUX, (), "wsl-archive", "linux"))
            self.assertEqual(([(o.item, o.what) for o in found], bad), ([("i1", "wsl-archive"), ("i2", "cells")], ["i1 cells unreadable"]), odd)

    def test_the_results_of_another_item_are_still_counted(self):
        for odd in (cell(opaque=True), rec("cell", {"item": "i1"}, MAC)):
            found, bad = self.of(odd, ask(), assigned("i2"), item("i2"), ask(name="i2", parts=("A", "B")), cell(name="i2"))
            self.assertEqual(([(o.item, o.left, o.of) for o in found], bad), ([("i2", 3, 6)], ["i1 cells unreadable"]), odd)

    def test_an_assignment_that_cannot_be_read_is_said_while_it_may_be_the_newest(self):
        for odd, said in (({"epoch": 1, "host": 5}, False), ({"epoch": 2, "host": 5}, True), ({"epoch": 3, "host": 5}, True),
                          ({"host": MAC}, True)):
            self.assertEqual(self.of(assigned(epoch=2), rec("assignment", {"item": "i1", **odd}))[1],
                             ["i1 assignment unreadable"] if said else [], odd)
        for epoch, said in ((1, False), (3, True)):
            bad = self.of(assigned(epoch=2), rec("assignment", {"item": "i1", "epoch": epoch, "host": MAC}, opaque=True))[1]
            self.assertEqual(bad, ["i1 assignment unreadable"] if said else [], epoch)
        self.assertEqual(self.of(item("i1", "closed"), rec("assignment", {"item": "i1", "epoch": 9, "host": 5}))[1], [])

    def test_a_cell_or_a_finding_that_names_no_item_names_its_host(self):
        rows, bad = self.counts(rec("cell", {}, MAC, opaque=True), rec("finding", {}, LINUX, opaque=True), ask())
        self.assertEqual((rows, bad), ([(MAC, "macos", "cells", 3, 3)], ["macos-01 cells unreadable", "linux-01 findings unreadable"]))

    def test_a_finding_that_cannot_be_read_names_its_item(self):
        for odd in (rec("finding", {"item": "i1"}, opaque=True), rec("owner-finding", {"item": "i1", "finding": "f"})):
            self.assertEqual(self.of(odd, ask())[1], ["i1 findings unreadable"])


class WordTests(unittest.TestCase):
    def of(self, *records, host=MAC, holder=WIN):
        return W.word(list(records), host, holder, NOW, C)

    def date(self, kind, state="open", age_s=0, host=MAC):
        return rec(f"first-{kind}", {"host": host, "state": state, "date": at(age_s), "why": ""})

    def test_each_open_date_and_none_when_it_is_closed(self):
        for kind, want in (("dead", "dead"), ("stale", "away"), ("outside", "outside")):
            self.assertEqual(self.of(self.date(kind, age_s=60)), want)
            self.assertEqual(self.of(self.date(kind, age_s=60), self.date(kind, "closed", 5)), "idle")

    def test_their_order(self):
        every = [self.date(k, age_s=10**5) for k in ("silent", "outside", "stale", "dead")]
        for n, want in ((4, "dead"), (3, "away"), (2, "outside"), (1, "silent")):
            self.assertEqual(self.of(*every[:n]), want)

    def test_silent_only_past_the_stuck_threshold(self):
        # The date opens when a host was silent for the stale limit.
        limit = C["stuck_threshold_s"] - C["stale_limit_s"]
        self.assertEqual(self.of(self.date("silent", age_s=limit)), "idle")
        self.assertEqual(self.of(self.date("silent", age_s=limit + 1)), "silent")

    def test_the_holder_of_the_lease_is_not_judged_by_old_dates(self):
        old = [self.date(k, age_s=10**5) for k in ("silent", "outside", "stale", "dead")]
        self.assertEqual(self.of(*old, holder=MAC), "idle")
        self.assertEqual(self.of(*old, holder=None), "dead")

    def test_healthy_when_it_owes_something(self):
        self.assertEqual(self.of(assigned(), item(), ask()), "healthy")
        self.assertEqual(self.of(assigned(), item(), ask(), cell()), "idle")


class BlockedTests(unittest.TestCase):
    def of(self, *records):
        return [(b.item, b.platform, b.cell, b.why) for b in W.blocked_cells(list(records))]

    def test_the_newest_result_of_a_part_says_it(self):
        rows = {"A1": {"result": "blocked", "observed": "no phone", "evidence": []}, "A2": {"result": "pass", "observed": "ok", "evidence": []}}
        self.assertEqual(self.of(item(), cell("A", "blocked", rows=rows)), [("i1", "macos", "A1", "no phone")])
        self.assertEqual(self.of(item(), cell("A", "blocked", rows=rows, age_s=60), cell("A", age_s=5)), [])

    def test_of_another_platform_or_part_it_is_another(self):
        rows = {"A1": {"result": "blocked", "observed": "x", "evidence": []}}
        self.assertEqual(len(self.of(item(), cell("A", "blocked", rows=rows), cell("B"), cell("A", platform="linux", host=LINUX))), 1)

    def test_not_of_a_closed_item_and_never_of_one_it_cannot_read(self):
        rows = {"A1": {"result": "blocked", "observed": "x", "evidence": []}}
        self.assertEqual(self.of(item("i1", "closed"), cell("A", "blocked", rows=rows)), [])
        odd = rec("cell", {"item": "i1", "platform": "macos", "part": "C", "cells": 3})
        self.assertEqual(self.of(item(), cell("A", "blocked", rows=rows, opaque=True), odd, cell("B", rows={"B1": 4})), [])


if __name__ == "__main__":
    unittest.main()
