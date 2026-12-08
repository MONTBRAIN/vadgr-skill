import unittest
from dataclasses import replace

from tests.test_effects_run import HOST
from tests.test_verify_control import host_map
from tests.test_verify_parts import BOOK

from verify import cells as C
from verify.parts import PLATFORMS, parse
from verify.records import Record

DEFS = {c.id: c.definition for c in parse(BOOK).cells}
Q = "f" * 64
BUILDER = "vadgr-linux-01"


def rec(part="A", platform="windows", result="pass", q="q1", head="h1", at="2026-12-01T00:00:00Z", host=HOST, item="item-1", definitions=None,
        each=None, **kw):
    ids = parse(BOOK).parts()[part]
    body = {"item": item, "epoch": 4, "platform": platform, "head": head, "qualified": q, "part": part, "result": result,
            "cells": each or {i: {"result": "pass", "observed": "", "evidence": []} for i in ids},
            "definitions": {i: DEFS[i] for i in ids} if definitions is None else definitions}
    return Record(id=f"{at}{part}{platform}{result}", host=host, kind="cell", at=at, body=body, **kw)


class StateTests(unittest.TestCase):
    def test_the_newest_result_of_a_part_counts(self):
        rows = [rec(at="2026-12-01T00:00:02Z", result="fail"), rec(at="2026-12-01T00:00:01Z")]
        self.assertEqual(C.newest_results(rows, "item-1", "windows", "q1")["A"]["result"], "fail")
        self.assertEqual(C.unproved(parse(BOOK), rows, "item-1", "windows", "q1", ["A"]), ["A"])
        self.assertEqual(C.unproved(parse(BOOK), rows[1:], "item-1", "windows", "q1", ["A"]), [])

    def test_another_head_platform_or_item_proves_nothing(self):
        for kw in ({"q": "q2"}, {"platform": "linux"}, {"item": "item-2"}, {"result": "blocked"}):
            self.assertEqual(C.unproved(parse(BOOK), [rec(**kw)], "item-1", "windows", "q1", ["A"]), ["A"], kw)

    def test_a_changed_or_missing_definition_proves_nothing(self):
        for definitions in ({**DEFS, "A1": "x"}, {"A1": DEFS["A1"]}):
            self.assertEqual(C.unproved(parse(BOOK), [rec(definitions=definitions)], "item-1", "windows", "q1", ["A"]), ["A"])

    def test_a_record_that_cannot_be_read_is_an_error(self):
        for one in (rec(opaque=True), replace(rec(), body={"item": "item-1", "platform": "windows", "qualified": "q1"})):
            with self.assertRaises(ValueError):
                C.newest_results([one], "item-1", "windows", "q1")

    def test_a_builder_that_an_earlier_epoch_asked_for_builds_nothing(self):
        q = "f" * 64
        archive = {"item": "item-1", "epoch": 3, "head": "h", "qualified": q, "name": "n.tar.gz", "place": f"artifacts/{q[:16]}/n.tar.gz",
                   "sha256": "a" * 64, "size": 1}
        asked = {"item": "item-1", "qualified": q, "what": "wsl-archive", "host": "vadgr-linux-01"}
        rows = [Record(id="1", host="x", kind="assignment", at="2026-12-01T00:00:01Z", body={"item": "item-1", "epoch": 3, "host": HOST}),
                Record(id="2", host=HOST, kind="obligation", at="2026-12-01T00:00:02Z", body={**asked, "epoch": 3}),
                Record(id="3", host="vadgr-linux-01", kind="archive", at="2026-12-01T00:00:03Z", body=archive),
                Record(id="4", host="x", kind="assignment", at="2026-12-01T00:00:04Z", body={"item": "item-1", "epoch": 4, "host": HOST})]
        self.assertIsNone(C.archive(rows, "item-1", q))
        rows.append(Record(id="5", host=HOST, kind="obligation", at="2026-12-01T00:00:05Z", body={**asked, "epoch": 4}))
        self.assertEqual(C.archive(rows, "item-1", q).id, "3")

    def test_the_last_head_that_was_proved(self):
        rows = [rec(at="2026-12-01T00:00:01Z", q="q1", head="h1"), rec(at="2026-12-01T00:00:02Z", q="q1", head="h1b", part="CU"),
                rec(at="2026-12-01T00:00:03Z", q="q2", head="h2")]
        self.assertEqual(C.last_proved(rows[:2], "item-1", "windows"), ("h1b", DEFS))
        self.assertEqual(C.last_proved(rows, "item-1", "windows"), ("h2", {i: DEFS[i] for i in ("A1", "AW2")}))
        self.assertIsNone(C.last_proved(rows, "item-1", "macos"))

    def test_a_failure_takes_back_what_it_is_of(self):
        rows = [rec(at="2026-12-01T00:00:01Z"), rec(at="2026-12-01T00:00:02Z", part="CU"), rec(at="2026-12-01T00:00:03Z", part="CU", result="fail")]
        self.assertEqual(C.last_proved(rows, "item-1", "windows")[1], {i: DEFS[i] for i in ("A1", "AW2")})

    def test_a_failure_of_a_later_head_proves_no_head(self):
        rows = [rec(at="2026-12-01T00:00:01Z"), rec(at="2026-12-01T00:00:02Z", q="q2", head="h2", result="fail")]
        self.assertEqual(C.last_proved(rows, "item-1", "windows")[0], "h1")


def proved(platform, part, q=Q, ids=None, result="pass", at="2026-12-01T00:00:01Z"):
    """A result of every cell of a part, each naming one file of evidence."""
    each = {i: {"result": "pass" if ids is None or i in ids else "elsewhere", "observed": "x",
                "evidence": [{"name": f"{i}.txt", "sha256": evidence(platform, i)}]} for i in parse(BOOK).parts()[part]}
    one = rec(part=part, platform=platform, result=result, q=q, at=at, each=each)
    return replace(one, body={**one.body, "artifact": "a" * 64}) if platform == "wsl" else one


def evidence(platform, cell):
    return f"{platform}{cell}".encode().hex().ljust(64, "0")[:64]


def built(q=Q):
    """The holder asks a Linux host for the WSL archive of the head, and that host records it."""
    return [Record(id="b1", host="x", kind="assignment", at="2026-12-01T00:00:00Z", body={"item": "item-1", "epoch": 4, "host": HOST}),
            Record(id="b2", host=HOST, kind="obligation", at="2026-12-01T00:00:00Z",
                   body={"item": "item-1", "epoch": 4, "qualified": q, "what": "wsl-archive", "host": BUILDER}),
            Record(id="b3", host=BUILDER, kind="archive", at="2026-12-01T00:00:00Z",
                   body={"item": "item-1", "epoch": 4, "qualified": q, "name": "n.tar.gz", "place": f"artifacts/{q[:16]}/n.tar.gz",
                         "sha256": "a" * 64, "size": 1})]


def approved(part="CU", platform="wsl", why=None):
    why = parse(BOOK).excluded[(part, platform)] if why is None else why
    return Record(id=f"j{part}{platform}", host=HOST, kind="judgement", at="2026-12-01T00:00:00Z",
                  body={"what": "not-needed", "item": "item-1", "part": part, "platform": platform, "why": why, "lease": [1, 1]})


def everything(skip=()):
    book = parse(BOOK)
    rows = built() + [proved(p, part) for p in PLATFORMS for part in book.owed(p) if (p, part) not in skip]
    return rows + [approved(part, platform) for part, platform in book.excluded]


class EveryTests(unittest.TestCase):
    def every(self, records, q=Q):
        return C.every(parse(BOOK), records, "item-1", q)

    def test_every_platform_passed_every_part_of_its_matrix(self):
        self.assertEqual(self.every(everything()), "")

    def test_one_part_of_one_platform_is_missing(self):
        got = self.every(everything(skip={("macos", "CU")}))
        self.assertTrue(got.startswith("not passed on this head: "), got)
        self.assertIn("macos CU", got)

    def test_another_head_proves_nothing(self):
        self.assertTrue(self.every(everything(), q="e" * 64).startswith("not passed on this head: "))

    def test_a_cell_that_everybody_calls_elsewhere_was_run_by_nobody(self):
        rows = [r for r in everything() if not (r.kind == "cell" and r.body["part"] == "A")]
        rows += [proved(p, "A", ids=["A1"], at="2026-12-01T00:00:02Z") for p in PLATFORMS]
        self.assertEqual(self.every(rows), "run by nobody: AW2")

    def test_an_exclusion_is_approved_for_its_reason(self):
        rows = [r for r in everything() if r.kind != "judgement" or r.body["platform"] != "wsl"]
        self.assertEqual(self.every(rows), "excluded and not approved: wsl CU")
        self.assertEqual(self.every(rows + [approved("CU", "wsl", why="another reason")]), "excluded and not approved: wsl CU")
        self.assertEqual(self.every(rows + [approved("CU", "wsl")]), "")


def closing(host, run, result="pass", q=Q, n=0):
    return Record(id=f"c{n}", host=host, kind="closing", at="2026-12-01T00:00:00Z",
                  body={"item": "item-1", "qualified": q, "result": result, "run": run})


class ClosingTests(unittest.TestCase):
    def closing(self, records, q=Q, hosts=None):
        return C.closing(parse(BOOK), records, "item-1", q, host_map() if hosts is None else hosts)

    def test_three_over_the_machines_that_can(self):
        self.assertEqual(C.CLOSINGS, 3)
        rows = [closing("vadgr-win-01", "1"), closing("vadgr-win-01", "2"), closing("vadgr-macos-01", "1")]
        self.assertEqual(self.closing(rows), "")

    def test_two_are_not_enough(self):
        self.assertEqual(self.closing([closing("vadgr-win-01", "1"), closing("vadgr-macos-01", "1")]), "2 of 3 closing passes")

    def test_a_failed_one_refuses(self):
        rows = [closing("vadgr-win-01", "1"), closing("vadgr-win-01", "2"), closing("vadgr-macos-01", "1"),
                closing("vadgr-linux-01", "1", result="fail")]
        self.assertEqual(self.closing(rows), "a closing pass failed on this head: vadgr-linux-01")

    def test_one_machine_is_not_enough_when_another_can_run_it(self):
        rows = [closing("vadgr-win-01", "1"), closing("vadgr-wsl-01", "1"), closing("vadgr-linux-01", "1")]
        self.assertEqual(self.closing(rows), "the passes are of 1 machines, and 2 can run it")

    def test_one_machine_is_enough_when_no_host_map_names_another(self):
        rows = [closing("vadgr-win-01", "1"), closing("vadgr-wsl-01", "1"), closing("vadgr-linux-01", "1")]
        one = host_map()
        one["hosts"] = [h for h in one["hosts"] if h["machine_id"] == "windows-pc"]
        self.assertEqual(self.closing(rows, hosts=one), "")

    def test_of_this_head_alone(self):
        rows = [closing("vadgr-win-01", "1"), closing("vadgr-win-01", "2"), closing("vadgr-macos-01", "1", q="e" * 64)]
        self.assertEqual(self.closing(rows), "2 of 3 closing passes")


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.rows = [proved("windows", "A", ids=["A1"]), proved("linux", "A", ids=["A1"])]
        self.files = {evidence(p, c) for p in ("windows", "linux") for c in ("A1", "AW2")}

    def evidence(self, records, committed, q=Q):
        return C.evidence(records, "item-1", q, committed)

    def test_every_file_that_a_result_names_is_committed(self):
        self.assertEqual(self.evidence(self.rows, self.files), "")

    def test_one_that_is_missing_or_changed(self):
        self.assertEqual(self.evidence(self.rows, self.files - {evidence("linux", "A1")}), "not committed: linux A1")

    def test_no_result_of_this_head_is_no_pass(self):
        self.assertEqual(self.evidence(self.rows, self.files, q="e" * 64), "no result of this head names any evidence")


if __name__ == "__main__":
    unittest.main()
