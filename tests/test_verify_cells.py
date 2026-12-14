import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from tests.support import discard, git
from tests.test_effects_run import HOST
from tests.test_verify_control import host_map
from tests.test_verify_parts import BOOK, NAMED

from tests.github_from_git import GitHubFromGit

from obligations import heads
from verify import cells as C
from verify.record import Recorder, read
from verify.replay import manifest
from verify.parts import PLATFORMS, parse
from verify.records import Record, name_of

DEFS = {c.id: c.definition for c in parse(BOOK).cells}
Q = "f" * 64
BUILDER, WSL = "vadgr-linux-01", "vadgr-wsl-01"


def rec(part="A", platform="windows", result="pass", q="q1", head="h1", at="2026-12-01T00:00:00Z", host=HOST, item="item-1", definitions=None,
        each=None, **kw):
    ids = parse(BOOK).parts()[part]
    body = {"item": item, "epoch": 4, "platform": platform, "head": head, "qualified": q, "part": part, "result": result,
            "cells": each or {i: {"result": "pass", "observed": "", "evidence": []} for i in ids},
            "definitions": {i: DEFS[i] for i in ids} if definitions is None else definitions}
    return Record(id=f"{at}{part}{platform}{result}", host=host, kind="cell", at=at, body=body, **kw)


class StateTests(unittest.TestCase):
    def test_the_newest_result_of_a_part_counts(self):
        rows = [rec(at="2026-12-01T00:00:02Z", result="fail"), rec(at="2026-12-01T00:00:01Z", host=BUILDER)]
        self.assertEqual(C.newest_results(rows, "item-1", "windows", "q1")["A"]["result"], "fail")
        self.assertEqual(C.unproved(parse(BOOK), rows, "item-1", "windows", "q1", ["A"]), ["A"])
        self.assertEqual(C.unproved(parse(BOOK), rows[1:], "item-1", "windows", "q1", ["A"]), [])

    def test_a_clock_that_goes_back_makes_no_result_of_a_host_older(self):
        rows = [rec(at="2026-12-01T00:00:02Z"), rec(at="2026-12-01T00:00:01Z", result="fail")]
        self.assertEqual(C.unproved(parse(BOOK), rows, "item-1", "windows", "q1", ["A"]), ["A"])
        self.assertIsNone(C.last_proved(rows, "item-1", "windows")[1].get("A1"))

    def test_a_clock_that_goes_back_makes_no_archive_of_a_host_older(self):
        rows = built()
        rows.append(replace(rows[-1], id="b4", at="2026-11-30T23:59:59Z", body={**rows[-1].body, "sha256": "e" * 64}))
        self.assertEqual(C.archive(rows, "item-1", Q).id, "b4")

    def test_the_newest_archive_of_two_builders_is_by_the_time(self):
        asked, good = built()[1:]
        second = [replace(asked, id="b4", body={**asked.body, "host": "vadgr-linux-02"}),
                  replace(good, id="b5", host="vadgr-linux-02", at="2026-11-30T00:00:00Z", body={**good.body, "sha256": "e" * 64})]
        self.assertEqual(C.archive([*built(), *second], "item-1", Q).id, "b3")

    def found(self, *more):
        return getattr(C.archive([*built(), *more], "item-1", Q), "id", None)

    def test_a_refused_archive_never_counts_again(self):
        """The clock of the second builder is behind the one of the first."""
        first, good = built()[1:]
        cells = replace(first, body={**first.body, "what": "cells", "platform": "wsl", "host": WSL})
        refused = replace(first, host=WSL, body={**first.body, "refused": ["b3"]})
        rebuilt = replace(good, id="b5", host="vadgr-linux-02", at="2026-11-30T00:00:00Z", body={**good.body, "sha256": "e" * 64})
        self.assertEqual(self.found(cells), "b3")
        self.assertIsNone(self.found(cells, refused))
        self.assertIsNone(self.found(cells, refused, rebuilt))              # nobody gave it that work
        self.assertEqual(self.found(cells, refused, moved(refused, "vadgr-linux-02", 1), rebuilt), "b5")
        other = replace(cells, body={**cells.body, "host": "vadgr-wsl-02"})
        taken, back = moved(other, WSL, 1), moved(other, "vadgr-wsl-02", 2)
        self.assertIsNone(self.found(other, taken, refused))
        self.assertIsNone(self.found(other, taken, refused, back))          # it is as bad after the cells went on

    def test_a_refusal_counts_from_a_host_that_has_the_wsl_cells_and_names_records(self):
        first = built()[1]
        cells = replace(first, body={**first.body, "what": "cells", "platform": "wsl", "host": WSL})
        refused = replace(first, host=WSL, body={**first.body, "refused": ["b3"]})
        for rows in ((refused,), (replace(cells, host="vadgr-mac-01"), refused), (cells, replace(refused, opaque=True)),
                     (replace(cells, body={**cells.body, "platform": "linux"}), refused),
                     (cells, replace(refused, body={**refused.body, "epoch": 3})), (cells, replace(refused, body={**refused.body, "refused": "b3"}))):
            self.assertEqual(self.found(*rows), "b3", rows)
        for names in (5, None, {}):                                         # what it names cannot be read
            self.assertEqual(self.found(cells, replace(refused, body={**refused.body, "refused": names})), "b3", names)

    def test_two_holders_of_one_epoch_ask_for_nothing(self):
        assigned, first, good = built()
        second = replace(assigned, id="b4", body={**assigned.body, "host": "vadgr-mac-01"})
        self.assertIsNone(self.found(second))
        self.assertIsNone(self.found(second, moved(first, "vadgr-linux-02", 1), replace(good, id="b5", host="vadgr-linux-02")))

    def test_a_judgement_moves_only_what_the_holder_or_a_host_of_the_wsl_cells_asked(self):
        first, good = built()[1:]
        strange = replace(first, host="vadgr-mac-01", body={**first.body, "refused": []})
        second = replace(good, id="b5", host="vadgr-linux-02", at="2026-12-09T00:00:00Z")
        self.assertEqual(self.found(strange, moved(strange, "vadgr-linux-02", 1), second), "b3")
        self.assertEqual(self.found(moved(first, "vadgr-linux-02", 1), second), "b5")
        self.assertEqual(self.found(replace(moved(first, "vadgr-linux-02", 1), opaque=True), second), "b3")

    def test_with_no_archive_a_result_of_wsl_can_only_be_blocked(self):
        def of(result, rows=()):
            return C.newest_results([*rows, rec(platform="wsl", result=result, q=Q)], "item-1", "wsl", Q)
        self.assertEqual([set(of(r)) for r in ("pass", "fail", "blocked")], [set(), set(), {"A"}])
        self.assertEqual(of("blocked", built()), {})                  # there is one to test now

    def test_another_head_platform_or_item_proves_nothing(self):
        for kw in ({"q": "q2"}, {"platform": "linux"}, {"item": "item-2"}, {"result": "blocked"}):
            self.assertEqual(C.unproved(parse(BOOK), [rec(**kw)], "item-1", "windows", "q1", ["A"]), ["A"], kw)

    def test_a_changed_or_missing_definition_proves_nothing(self):
        for definitions in ({**DEFS, "A1": "x"}, {"A1": DEFS["A1"]}):
            self.assertEqual(C.unproved(parse(BOOK), [rec(definitions=definitions)], "item-1", "windows", "q1", ["A"]), ["A"])

    def test_a_part_that_passed_proves_only_the_cells_that_passed(self):
        for row in ({"result": "elsewhere", "observed": "x", "evidence": []}, {"result": "blocked"}, {}, "pass", None):
            each = {"A1": {"result": "pass", "observed": "", "evidence": []}, **({} if row is None else {"AW2": row})}
            self.assertEqual(C.unproved(parse(BOOK), [rec(each=each)], "item-1", "windows", "q1", ["A"]), ["A"], row)
            self.assertEqual(C.last_proved([rec(each=each)], "item-1", "windows"), ("h1", {"A1": DEFS["A1"]}), row)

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


def proved(platform, part, q=Q, result="pass", at="2026-12-01T00:00:01Z"):
    """A result of every cell of a part, each naming one file of evidence."""
    each = {i: {"result": "pass", "observed": "x",
                "evidence": [{"name": f"{i}.txt", "sha256": evidence(platform, i), "blob": blob(platform, i)}]} for i in parse(BOOK).parts()[part]}
    one = rec(part=part, platform=platform, result=result, q=q, at=at, each=each)
    return replace(one, body={**one.body, "artifact": "a" * 64}) if platform == "wsl" else one


def evidence(platform, cell):
    return hashlib.sha256(content(platform, cell)).hexdigest()


def blob(platform, cell):
    """The git blob id of the file, as git derives it."""
    data = content(platform, cell)
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def content(platform, cell):
    return f"{platform}{cell}\r\n".encode()


def built(q=Q):
    """The holder asks a Linux host for the WSL archive of the head, and that host records it."""
    return [Record(id="b1", host="x", kind="assignment", at="2026-12-01T00:00:00Z", body={"item": "item-1", "epoch": 4, "host": HOST}),
            Record(id="b2", host=HOST, kind="obligation", at="2026-12-01T00:00:00Z",
                   body={"item": "item-1", "epoch": 4, "qualified": q, "what": "wsl-archive", "host": BUILDER}),
            Record(id="b3", host=BUILDER, kind="archive", at="2026-12-01T00:00:00Z",
                   body={"item": "item-1", "epoch": 4, "qualified": q, "name": "n.tar.gz", "place": f"artifacts/{q[:16]}/n.tar.gz",
                         "sha256": "a" * 64, "size": 1})]


def moved(of, host, sequence):
    """The conductor gives that obligation to another host."""
    return Record(id=f"m{sequence}", host=HOST, kind="judgement", at="2026-12-01T00:00:00Z",
                  body={"what": "reassign", "item": "item-1", "id": name_of(of), "host": host, "lease": [1, sequence]})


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

    def test_a_platform_proves_the_cells_that_it_has_and_no_other(self):
        rows = [r for r in everything() if not (r.kind == "cell" and r.body["part"] == "A")]
        book, now = parse(NAMED), {c.id: c.definition for c in parse(NAMED).cells}
        def passed(platform, *ids):
            one = proved(platform, "A", at="2026-12-01T00:00:02Z")
            return replace(one, body={**one.body, "definitions": {i: now[i] for i in ids}})
        rows += [passed("windows", "A1"), passed("linux", "A1"), passed("wsl", "A1", "AW2")]
        self.assertEqual(C.every(book, [*rows, passed("macos", "A1")], "item-1", Q), "not passed on this head: macos A")
        self.assertEqual(C.every(book, [*rows, passed("macos", "A1", "AW2")], "item-1", Q), "")

    def test_an_exclusion_is_approved_for_its_reason(self):
        rows = [r for r in everything() if r.kind != "judgement" or r.body["platform"] != "wsl"]
        self.assertEqual(self.every(rows), "excluded and not approved: wsl CU")
        self.assertEqual(self.every(rows + [approved("CU", "wsl", why="another reason")]), "excluded and not approved: wsl CU")
        self.assertEqual(self.every(rows + [approved("CU", "wsl")]), "")


def closing(host, run, result="pass", q=Q, n=0, ran=("A1", "AW2", "CU-L1", "CU-L2a")):
    return Record(id=f"c{n}", host=host, kind="closing", at="2026-12-01T00:00:00Z",
                  body={"item": "item-1", "qualified": q, "result": result, "run": run, "ran": {i: "pass" for i in ran}})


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

    def test_the_three_together_ran_every_cell_that_their_platforms_owe(self):
        def rows(*ran):
            return [closing("vadgr-win-01", "1", ran=ran[0]), closing("vadgr-win-01", "2", ran=ran[1]), closing("vadgr-macos-01", "1", ran=ran[2])]
        self.assertEqual(self.closing(rows(["A1"], ["A1"], ["A1"])), "no closing pass ran: AW2, CU-L1, CU-L2a")
        self.assertEqual(self.closing(rows(["A1"], ["AW2"], ["CU-L1", "CU-L2a"])), "")
        # With no pass of macOS nobody owes its part, nor a cell that only WSL and macOS have.
        hosts = host_map()
        hosts["hosts"] = [h for h in hosts["hosts"] if h["platform"] != "macos"]
        three = [closing("vadgr-win-01", str(n), ran=["A1"]) for n in (1, 2, 3)]
        self.assertEqual(self.closing(three, hosts=hosts), "no closing pass ran: AW2")
        self.assertEqual(C.closing(parse(NAMED), three, "item-1", Q, hosts), "")

    def test_a_pass_that_does_not_say_what_it_ran_ran_nothing(self):
        rows = [closing("vadgr-win-01", "1"), closing("vadgr-win-01", "2"), closing("vadgr-macos-01", "1")]
        for r in rows:
            r.body["ran"] = "all"
        self.assertTrue(self.closing(rows).startswith("no closing pass ran: A1"))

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


def git_blob(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


# The bytes of the .gitattributes that every evidence folder holds, so git stores its files as written.
ATTRIBUTES = b"* -text\n"
CONVERTED = "the evidence folder stores its files with line conversion: it needs a .gitattributes of '* -text' first"


class EvidenceRuleTests(unittest.TestCase):
    def setUp(self):
        self.rows = [proved("windows", "A"), proved("linux", "A")]
        self.files = {blob(p, c) for p in ("windows", "linux") for c in ("A1", "AW2")} | {git_blob(ATTRIBUTES)}

    def evidence(self, records, committed, q=Q):
        return C.evidence(records, "item-1", q, committed)

    def changed(self, platform, cell, **row):
        """The rows with the evidence row of that cell changed; a value None drops its key."""
        rows = []
        for r in self.rows:
            if r.body["platform"] == platform:
                one = {k: v for k, v in {**r.body["cells"][cell]["evidence"][0], **row}.items() if v is not None}
                r = replace(r, body={**r.body, "cells": {**r.body["cells"], cell: {**r.body["cells"][cell], "evidence": [one]}}})
            rows.append(r)
        return rows

    def test_every_blob_that_a_result_names_is_in_the_evidence_tree(self):
        self.assertEqual(self.evidence(self.rows, self.files), "")

    def test_one_that_is_missing_or_changed(self):
        self.assertEqual(self.evidence(self.rows, self.files - {blob("linux", "A1")}), "not committed: linux A1")

    def test_the_sha256_of_a_committed_file_is_no_blob_id(self):
        sha = {evidence(p, c) for p in ("windows", "linux") for c in ("A1", "AW2")} | {git_blob(ATTRIBUTES)}
        self.assertEqual(self.evidence(self.rows, sha), "not committed: linux A1, linux AW2, windows A1, windows AW2")

    def test_a_folder_with_no_attribute_file_is_refused(self):
        self.assertEqual(self.evidence(self.rows, self.files - {git_blob(ATTRIBUTES)}), CONVERTED)
        self.assertEqual(self.evidence(self.rows, {git_blob(b"* -text\r\n"), git_blob(b"* text\n")} | self.files - {git_blob(ATTRIBUTES)}),
                         CONVERTED)

    def test_the_attribute_file_is_asked_before_any_file_is_counted(self):
        self.assertEqual(self.evidence(self.rows, set()), CONVERTED)
        self.assertEqual(self.evidence(self.rows, set(), q="e" * 64), "no result of this head names any evidence")

    def test_a_row_with_no_blob_id_is_recorded_again(self):
        got = self.evidence(self.changed("linux", "AW2", blob=None), self.files)
        self.assertEqual(got, "recorded with no git blob id beside its sha256, so its host records it again: linux AW2")

    def test_a_blob_id_or_a_sha256_of_another_shape_is_recorded_again(self):
        good = blob("linux", "A1")
        for row in ({"blob": good.upper()}, {"blob": good[:39]}, {"blob": good + "0"}, {"blob": f"{good}\n"}, {"blob": 5},
                    {"sha256": None}, {"sha256": evidence("linux", "A1")[:63]}, {"sha256": evidence("linux", "A1").upper()}):
            got = self.evidence(self.changed("linux", "A1", **row), self.files | {row.get("blob")} - {None, 5})
            self.assertEqual(got, "recorded with no git blob id beside its sha256, so its host records it again: linux A1", row)

    def test_an_evidence_row_that_is_no_object_is_recorded_again(self):
        rows = [replace(r, body={**r.body, "cells": {**r.body["cells"], "A1": {**r.body["cells"]["A1"], "evidence": ["a.txt"]}}})
                for r in self.rows]
        self.assertTrue(self.evidence(rows, self.files).startswith("recorded with no git blob id"))

    def test_no_result_of_this_head_is_no_pass(self):
        self.assertEqual(self.evidence(self.rows, self.files, q="e" * 64), "no result of this head names any evidence")

    def test_the_blob_id_is_what_git_derives_from_the_bytes(self):
        temp = Path(tempfile.mkdtemp(prefix="vadgr-blob-"))
        self.addCleanup(discard, temp)
        git(temp, "init", "-q")
        for data in (b"", b"exit 0\n", content("linux", "A1"), bytes(range(256)), ATTRIBUTES):
            (temp / "f").write_bytes(data)
            self.assertEqual(C.blob(data), git(temp, "hash-object", "--no-filters", "f").stdout.strip(), data)


class EvidenceTreeTests(unittest.TestCase):
    """The host's gate reads the blob ids from git ls-tree of the evidence folder, on a real
    repository, and gives the rule's answer over the ids of the same files."""

    FOLDER = "e2e_evidence/vadgr-0.5.0/"

    def setUp(self):
        self.tree = Path(tempfile.mkdtemp(prefix="vadgr-evidence-"))
        self.addCleanup(discard, self.tree)
        git(self.tree, "init", "-q")
        git(self.tree, "config", "core.autocrlf", "false")
        self.rows = [proved("windows", "A"), proved("linux", "A")]

    def evidence(self, attributes=True):
        """The evidence files of every cell, with CRLF line ends, and the folder's attribute file."""
        files = {f"{self.FOLDER}{p}/{c}.txt": content(p, c) for p in ("windows", "linux") for c in ("A1", "AW2")}
        return {**files, f"{self.FOLDER}.gitattributes": ATTRIBUTES} if attributes else files

    def commit(self, files: dict[str, bytes]) -> str:
        for name, data in files.items():
            (self.tree / name).parent.mkdir(parents=True, exist_ok=True)
            (self.tree / name).write_bytes(data)
        git(self.tree, "add", "-A")
        git(self.tree, "commit", "-q", "-m", "x")
        return git(self.tree, "rev-parse", "HEAD").stdout.strip()

    def same(self, head: str, files: dict[str, bytes]) -> str:
        listed = heads.blobs(self.tree, head, self.FOLDER)
        self.assertEqual(listed, {n: git_blob(d) for n, d in files.items() if n.startswith(self.FOLDER)})
        got = C.evidence(self.rows, "item-1", Q, set(listed.values()))
        self.assertEqual(got, C.evidence(self.rows, "item-1", Q, {git_blob(d) for n, d in files.items() if n.startswith(self.FOLDER)}))
        return got

    def test_the_files_of_the_folder_at_that_commit(self):
        files = self.evidence()
        files["README.md"] = content("linux", "A1")
        head = self.commit(files)
        self.assertEqual(self.same(head, files), "")
        changed = {**files, f"{self.FOLDER}linux/A1.txt": b"changed\n"}
        later = self.commit(changed)
        self.assertEqual(self.same(later, changed), "not committed: linux A1")
        self.assertEqual(self.same(head, files), "")

    def test_a_file_outside_the_folder_is_not_committed_evidence(self):
        files = {n.replace("0.5.0", "0.4.0") if "linux/A1" in n else n: d for n, d in self.evidence().items()}
        self.assertEqual(self.same(self.commit(files), files), "not committed: linux A1")

    def test_a_submodule_in_the_folder_is_no_file(self):
        files = self.evidence()
        head = self.commit(files)
        git(self.tree, "update-index", "--add", "--cacheinfo", f"160000,{head},{self.FOLDER}module")
        git(self.tree, "commit", "-q", "-m", "a submodule")
        self.assertEqual(self.same(git(self.tree, "rev-parse", "HEAD").stdout.strip(), files), "")

    def test_the_blob_ids_of_a_fetched_tree_give_the_gates_answer(self):
        files = self.evidence()
        head = self.commit(files)
        later = self.commit({**files, f"{self.FOLDER}linux/A1.txt": b"changed\n"})
        store = self.tree.parent / f"{self.tree.name}-store"
        self.addCleanup(discard, store)
        rec = Recorder(store, GitHubFromGit({"ORG/docs": (self.tree, "master")}))
        for commit in (head, later):
            tree = rec.ask(f"repos/ORG/docs/git/commits/{commit}").body["tree"]["sha"]
            rec.ask(f"repos/ORG/docs/git/trees/{tree}?recursive=1")
        record = read(store, rec.close({"repository": "ORG/docs", "id": 1, "attempt": 1, "sha": head,
                                        "started": "2026-12-08T00:00:00Z"}, head))
        for commit, answer in ((head, ""), (later, "not committed: linux A1")):
            with self.subTest(commit=commit):
                fetched = {f.blob for p, f in manifest(record, "ORG/docs", commit).items() if p.startswith(self.FOLDER)}
                self.assertEqual(C.evidence(self.rows, "item-1", Q, fetched), answer)
                self.assertEqual(fetched, set(heads.blobs(self.tree, commit, self.FOLDER).values()))

    def test_an_empty_folder_holds_nothing(self):
        self.assertEqual(heads.blobs(self.tree, self.commit({"README.md": b"x\n"}), self.FOLDER), {})

    def test_a_clone_that_converts_line_ends_stores_the_files_as_written_under_the_attribute(self):
        git(self.tree, "config", "core.autocrlf", "true")
        files = self.evidence()
        head = self.commit(files)
        name = f"{self.FOLDER}linux/A1.txt"
        self.assertIn(b"\r\n", files[name])
        self.assertEqual(git(self.tree, "rev-parse", f"{head}:{name}").stdout.strip(), C.blob(files[name]))
        self.assertEqual(self.same(head, files), "")

    def test_a_clone_that_converts_line_ends_changes_the_files_without_it(self):
        git(self.tree, "config", "core.autocrlf", "true")
        files = self.evidence(attributes=False)
        head = self.commit(files)
        name = f"{self.FOLDER}linux/A1.txt"
        self.assertNotEqual(git(self.tree, "rev-parse", f"{head}:{name}").stdout.strip(), C.blob(files[name]))
        self.assertEqual(C.evidence(self.rows, "item-1", Q, set(heads.blobs(self.tree, head, self.FOLDER).values())), CONVERTED)


if __name__ == "__main__":
    unittest.main()
