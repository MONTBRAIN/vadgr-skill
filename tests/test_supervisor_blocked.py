"""What a host has blocked, and when its cause is looked at again."""
import unittest
from dataclasses import replace
from datetime import timedelta

from tests.test_work import HEAD, LINUX, MAC, NOW, Q, WIN, WSL, ask, assigned, at, cell, item, rec

from supervisor import blocked as B


def look(found="no phone yet", name="i1", cell_="", host=WIN, owner="", age_s=30):
    return rec("look", {"item": name, "epoch": 1, "cell": cell_, "found": found, "owner": owner}, host, age_s)


def stuck(why="no phone", **more):
    return item("i1", "blocked", why=why, **more)


def mixed(**results):
    return {k: {"result": v, "observed": f"{k} said so", "evidence": []} for k, v in results.items()}


class BlockedTests(unittest.TestCase):
    def rows(self, *records, host=None):
        return [(b.item, b.cell, b.host, b.why, b.owner, b.at) for b in B.blocked(list(records), host)]

    def test_an_item_is_its_holders(self):
        records = assigned(), stuck()
        self.assertEqual(self.rows(*records), [("i1", "", WIN, "no phone", "", at(60))])
        self.assertEqual((self.rows(*records, host=WIN) != [], self.rows(*records, host=MAC)), (True, []))

    def test_one_that_is_not_blocked_or_has_no_holder_has_no_row(self):
        self.assertEqual(self.rows(assigned(), item("i1", "proving")), [])
        self.assertEqual(self.rows(stuck()), [])
        self.assertEqual(self.rows(assigned(), stuck(age_s=90), item("i1", "proving", age_s=60)), [])

    def test_after_a_hand_over_it_is_the_new_holders(self):
        records = assigned(), stuck(age_s=900), look(owner="phone", age_s=800), assigned(epoch=2, host=LINUX, age_s=700)
        self.assertEqual(self.rows(*records), [("i1", "", LINUX, "no phone", "", at(900))])
        self.assertEqual(self.rows(*records, look("it is not here", host=LINUX, age_s=600)), [("i1", "", LINUX, "it is not here", "", at(600))])

    def test_the_newest_look_after_the_block_says_it(self):
        looks = look("a", owner="phone", age_s=50), look("b", owner="account", age_s=40), look("c", age_s=30)
        self.assertEqual(self.rows(assigned(), stuck(), *looks[:2]), [("i1", "", WIN, "b", "account", at(40))])
        self.assertEqual(self.rows(assigned(), stuck(), *looks), [("i1", "", WIN, "c", "", at(30))])

    def test_a_look_before_a_later_block_does_not_count(self):
        self.assertEqual(self.rows(assigned(), stuck(age_s=900), look(owner="phone", age_s=800), item("i1", "proving", age_s=700), stuck("no screen", age_s=600)),
                         [("i1", "", WIN, "no screen", "", at(600))])

    def test_a_look_at_another_thing_or_of_another_host_does_not_count(self):
        for one in (look(name="i2"), look(cell_="A1"), look(host=MAC), replace(look(), opaque=True)):
            self.assertEqual(self.rows(assigned(), stuck(), one)[0][3], "no phone")

    def test_a_look_of_an_odd_shape(self):
        for found, owner, want in ((5, "phone", ("no phone", "phone")), ("x", "boss", ("x", "")), ("x", ["phone"], ("x", "")), ("x", None, ("x", ""))):
            self.assertEqual(self.rows(assigned(), stuck(), look(found, owner=owner))[0][3:5], want)

    def test_a_cell_of_a_host_that_was_asked(self):
        rows = mixed(A1="pass", A2="blocked", A3="blocked")
        records = assigned(), item(), ask(), cell("A", "blocked", rows=rows)
        self.assertEqual(self.rows(*records), [("i1", "A2", MAC, "A2 said so", "", at(60)), ("i1", "A3", MAC, "A3 said so", "", at(60))])
        self.assertEqual(self.rows(*records, look(cell_="A2", host=MAC, owner="prompt"), host=MAC)[1][1:5], ("A2", MAC, "no phone yet", "prompt"))
        self.assertEqual(self.rows(*records, host=WIN), [])

    def test_a_cell_of_the_holder_itself(self):
        mine = cell("A", "blocked", WIN, "windows")
        self.assertEqual(len(self.rows(assigned(), item(), ask(WIN, platform="windows"), mine)), 3)
        # Another host of the platform was asked, and the holder ran it: the block is the holder's.
        self.assertEqual({r[2] for r in self.rows(assigned(), item(), ask("vadgr-win-02", platform="windows"), mine)}, {WIN})

    def test_another_host_of_the_platform_has_no_row_and_no_say(self):
        other = cell("A", "blocked", "vadgr-macos-02")
        self.assertEqual(self.rows(assigned(), item(), ask(), other), [])
        self.assertEqual(self.rows(assigned(), item(), ask(), cell("A", "blocked"), look("gone", cell_="A1", host="vadgr-macos-02", owner="phone"))[0][3:5], ("seen", ""))

    def test_a_part_that_went_to_another_host(self):
        from obligations.named import name_of
        asked = ask()
        moved = rec("judgement", {"what": "reassign", "id": name_of(asked), "host": "vadgr-macos-02", "item": "i1", "lease": [1, 1]})
        self.assertEqual(self.rows(assigned(), item(), asked, moved, cell("A", "blocked")), [])

    def test_a_newer_result_ends_it(self):
        records = assigned(), item(), ask(), cell("A", "blocked", age_s=90)
        for result in ("pass", "fail"):
            self.assertEqual(self.rows(*records, cell("A", result, age_s=30)), [], result)

    def test_it_ends_when_the_qualified_head_or_the_definition_moves(self):
        asked = ask()
        moved = replace(asked, id="r-new", body={**asked.body, "qualified": "z" * 64})
        self.assertEqual(self.rows(assigned(), item(), asked, moved, cell("A", "blocked")), [])
        self.assertEqual(self.rows(assigned(), item(), ask(definitions={"A": {"A1": "new"}}), cell("A", "blocked")), [])

    def test_a_wsl_cell_waits_for_an_archive_and_not_after_a_newer_one(self):
        rows = assigned(), item(), ask(WSL, platform="wsl"), ask(LINUX, (), "wsl-archive", "linux"), cell("A", "blocked", WSL, "wsl")
        self.assertEqual({(b, h) for _, b, h, *_ in self.rows(*rows)}, {("A1", WSL), ("A2", WSL), ("A3", WSL)})
        built = rec("archive", {"item": "i1", "epoch": 1, "head": HEAD, "qualified": Q, "name": "a.tar.gz", "place": f"artifacts/{Q[:16]}/a.tar.gz",
                                "sha256": "e" * 64}, LINUX)
        self.assertEqual(self.rows(*rows, built), [])

    def test_a_closed_item_has_none(self):
        self.assertEqual(self.rows(assigned(), item("i1", "closed"), ask(), cell("A", "blocked")), [])

    def test_a_record_that_cannot_be_read_hides_no_other(self):
        good = assigned(), stuck(), assigned("i2"), item("i2"), ask(name="i2"), cell("A", "blocked", name="i2")
        for odd in (rec("obligation", {}, MAC, opaque=True), rec("obligation", {"host": MAC, "item": "i1"}), rec("item", {"item": "i3", "state": 5}),
                    rec("assignment", {"item": 5}), rec("look", {}), rec("cell", {"item": "i3"}), rec("cell", {}), rec("cell", {}, opaque=True), cell(name=5), rec("item", {"item": ["i1"]}),
                    rec("judgement", {"what": "reassign", "id": "x", "host": ["h"]})):
            with self.subTest(odd.body):
                self.assertEqual(len(self.rows(*good, odd)), 4)

    def test_an_item_that_was_asked_for_and_cannot_be_read_hides_no_other(self):
        good = assigned(), stuck(), assigned("i2"), item("i2"), ask(name="i2"), cell("A", "blocked", name="i2")
        self.assertEqual(len(self.rows(*good, ask(name="i3"), rec("item", {"item": "i3", "state": 5}))), 4)

    def test_a_record_of_a_later_version_does_not_stop_the_reading_of_its_item(self):
        self.assertEqual(B.stopped([assigned(), stuck(), rec("item", {"item": "i1"}, opaque=True)]), {"i1"})

    def test_a_result_with_no_blocked_cell_is_no_blocked_part(self):
        for cells in (mixed(A1="pass"), {"A1": 5}, {"A1": {"result": 5}}):
            self.assertEqual(B.parts([assigned(), item(), ask(definitions={"A": {"A1": "d"}}), cell("A", "blocked", rows=cells)]), {}, cells)

    def test_the_oldest_look_is_first(self):
        found = self.rows(assigned(), stuck(age_s=60), assigned("i2"), item("i2", "blocked", age_s=900), assigned("i3"), item("i3", "blocked", age_s=300))
        self.assertEqual([r[0] for r in found], ["i2", "i3", "i1"])


class DueTests(unittest.TestCase):
    def due(self, age_s, **kw):
        row = B.Blocked("i1", "", WIN, "w", "", at(age_s))
        return bool(B.due([replace(row, **kw)], NOW, 3600))

    def test_at_the_interval_and_not_before(self):
        self.assertEqual([self.due(s) for s in (0, 3599, 3600, 9000)], [False, False, True, True])

    def test_a_clock_that_went_back_and_a_time_that_cannot_be_read(self):
        self.assertEqual([self.due(-1), *(self.due(0, at=at) for at in ("soon", None, "9999-12-31T23:59:59Z"))], [True] * 4)

    def test_a_look_after_the_clock_went_back_is_the_newest(self):
        records = [assigned(), stuck(age_s=-9000), look("later", age_s=10)]
        row, = B.blocked(records, WIN)
        self.assertEqual((row.why, B.due([row], NOW, 3600)), ("later", []))
        self.assertEqual(B.next_look(row, 3600), NOW + timedelta(seconds=3590))
        self.assertIsNone(B.next_look(replace(row, at="soon"), 3600))


class PartTests(unittest.TestCase):
    def test_a_part_with_one_cell_blocked_is_blocked_and_one_with_a_failure_is_not(self):
        for rows, result, want in ((mixed(A1="pass", A2="blocked", A3="pass"), "blocked", [("i1", "macos", "A")]), (mixed(A1="fail", A2="blocked", A3="pass"), "fail", [])):
            self.assertEqual(list(B.parts([assigned(), item(), ask(), cell("A", result, rows=rows)])), want)


if __name__ == "__main__":
    unittest.main()
