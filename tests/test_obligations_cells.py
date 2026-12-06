import contextlib
import hashlib
import io
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.support import git
from tests.test_effects_run import HOST
from tests.test_gates_plan import TOKEN
from tests.test_obligations_owed import RaiseCase
from tests.test_obligations_runbook import BOOK

from gates.items import REQUIRED
from ledger.records import Record
from obligations import cells, heads, owed, state
from obligations.runbook import PLATFORMS, parse

DEFS = {c.id: c.definition for c in parse(BOOK).cells}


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
        self.assertEqual(state.newest(rows, "item-1", "windows", "q1")["A"]["result"], "fail")
        self.assertEqual(state.unproved(parse(BOOK), rows, "item-1", "windows", "q1", ["A"]), ["A"])
        self.assertEqual(state.unproved(parse(BOOK), rows[1:], "item-1", "windows", "q1", ["A"]), [])

    def test_another_head_platform_or_item_proves_nothing(self):
        for kw in ({"q": "q2"}, {"platform": "linux"}, {"item": "item-2"}, {"result": "blocked"}):
            self.assertEqual(state.unproved(parse(BOOK), [rec(**kw)], "item-1", "windows", "q1", ["A"]), ["A"], kw)

    def test_a_changed_or_missing_definition_proves_nothing(self):
        for definitions in ({**DEFS, "A1": "x"}, {"A1": DEFS["A1"]}):
            self.assertEqual(state.unproved(parse(BOOK), [rec(definitions=definitions)], "item-1", "windows", "q1", ["A"]), ["A"])

    def test_a_record_that_cannot_be_read_is_an_error(self):
        for one in (rec(opaque=True), replace(rec(), body={"item": "item-1", "platform": "windows", "qualified": "q1"})):
            with self.assertRaises(ValueError):
                state.newest([one], "item-1", "windows", "q1")

    def test_a_builder_that_an_earlier_epoch_asked_for_builds_nothing(self):
        q = "f" * 64
        archive = {"item": "item-1", "epoch": 3, "head": "h", "qualified": q, "name": "n.tar.gz", "place": f"artifacts/{q[:16]}/n.tar.gz",
                   "sha256": "a" * 64, "size": 1}
        asked = {"item": "item-1", "qualified": q, "what": "wsl-archive", "host": "vadgr-linux-01"}
        rows = [Record(id="1", host="x", kind="assignment", at="2026-12-01T00:00:01Z", body={"item": "item-1", "epoch": 3, "host": HOST}),
                Record(id="2", host=HOST, kind="obligation", at="2026-12-01T00:00:02Z", body={**asked, "epoch": 3}),
                Record(id="3", host="vadgr-linux-01", kind="archive", at="2026-12-01T00:00:03Z", body=archive),
                Record(id="4", host="x", kind="assignment", at="2026-12-01T00:00:04Z", body={"item": "item-1", "epoch": 4, "host": HOST})]
        self.assertIsNone(state.archive(rows, "item-1", q))
        rows.append(Record(id="5", host=HOST, kind="obligation", at="2026-12-01T00:00:05Z", body={**asked, "epoch": 4}))
        self.assertEqual(state.archive(rows, "item-1", q).id, "3")

    def test_the_last_head_that_was_proved(self):
        rows = [rec(at="2026-12-01T00:00:01Z", q="q1", head="h1"), rec(at="2026-12-01T00:00:02Z", q="q1", head="h1b", part="CU"),
                rec(at="2026-12-01T00:00:03Z", q="q2", head="h2")]
        self.assertEqual(state.last_proved(rows[:2], "item-1", "windows"), ("h1b", DEFS))
        self.assertEqual(state.last_proved(rows, "item-1", "windows"), ("h2", {i: DEFS[i] for i in ("A1", "AW2")}))
        self.assertIsNone(state.last_proved(rows, "item-1", "macos"))

    def test_a_failure_takes_back_what_it_is_of(self):
        rows = [rec(at="2026-12-01T00:00:01Z"), rec(at="2026-12-01T00:00:02Z", part="CU"), rec(at="2026-12-01T00:00:03Z", part="CU", result="fail")]
        self.assertEqual(state.last_proved(rows, "item-1", "windows")[1], {i: DEFS[i] for i in ("A1", "AW2")})

    def test_a_failure_of_a_later_head_proves_no_head(self):
        rows = [rec(at="2026-12-01T00:00:01Z"), rec(at="2026-12-01T00:00:02Z", q="q2", head="h2", result="fail")]
        self.assertEqual(state.last_proved(rows, "item-1", "windows")[0], "h1")


class CellCase(RaiseCase):
    def setUp(self):
        super().setUp()
        self.folder = self.home / "evidence" / "item-1"
        self.folder.mkdir(parents=True)
        patch = mock.patch.object(cells, "host_platform", lambda: self.platform)
        patch.start()
        self.addCleanup(patch.stop)
        self.platform = "windows"

    def file(self, name="a1.txt", text="exit 0\n") -> str:
        (self.folder / name).write_text(text, newline="\n")
        return str(self.folder / name)

    def results(self, **each):
        body = {"A1": {"result": "pass", "observed": "it is there", "evidence": [self.file()]},
                "AW2": {"result": "elsewhere", "observed": "a WSL cell", "evidence": []}}
        body.update(each)
        path = self.tmp / "results.json"
        path.write_text(json.dumps({k: v for k, v in body.items() if v is not None}))
        return str(path)

    def ask_cells(self, what, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cells.main([what, *argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def record(self, results=None, part="A"):
        return self.ask_cells("record", "--key", self.key, "--part", part, "--results", results or self.results())

    def kept(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "cell"]


class RecordTests(CellCase):
    def test_a_part_of_this_platform_on_this_head(self):
        code, got = self.record()
        self.assertEqual((code, got["result"]), (0, "pass"), got)
        (one,) = self.kept()
        self.assertEqual((one["platform"], one["part"], one["head"], one["qualified"], one["result"]),
                         ("windows", "A", self.head, heads.qualified(self.path, self.head), "pass"))
        self.assertEqual(one["cells"]["A1"]["evidence"], [{"name": "a1.txt", "sha256": hashlib.sha256(b"exit 0\n").hexdigest()}])
        self.assertEqual(one["definitions"], {i: DEFS[i] for i in ("A1", "AW2")})

    def test_one_that_fails_or_is_blocked_makes_the_part_so(self):
        for end in ("fail", "blocked"):
            got = self.record(self.results(A1={"result": end, "observed": "it is not", "evidence": []}))[1]
            self.assertEqual((got["result"], self.kept()[-1]["result"]), (end, end))
        both = self.results(A1={"result": "blocked", "observed": "x", "evidence": []}, AW2={"result": "fail", "observed": "x", "evidence": []})
        self.assertEqual(self.record(both)[1]["result"], "fail")

    def test_every_cell_of_the_part_has_a_result_and_no_other_has(self):
        for each in ({"AW2": None}, {"CU-L1": {"result": "elsewhere", "observed": "x", "evidence": []}}):
            self.assertEqual(self.record(self.results(**each))[1]["result"], "error", each)
        self.assertEqual(self.kept(), [])

    def test_a_part_that_is_all_elsewhere_is_no_pass(self):
        got = self.record(self.results(A1={"result": "elsewhere", "observed": "x", "evidence": []}))[1]
        self.assertEqual(got["result"], "error")

    def test_a_pass_has_captured_output_that_is_there(self):
        empty = self.file("empty.txt", "")
        outside = self.tmp / "outside.txt"
        outside.write_text("x")
        for evidence in ([], ["no-such.txt"], [empty], [str(outside)], [5], "x", [str(self.folder / ".." / ".." / "host.json")]):
            got = self.record(self.results(A1={"result": "pass", "observed": "x", "evidence": evidence}))[1]
            self.assertEqual(got["result"], "error", evidence)
        self.assertEqual(self.kept(), [])

    def test_a_name_that_a_platform_cannot_write_is_not_evidence(self):
        each = {"result": "pass", "observed": "it is there", "evidence": [self.file(name="a b.txt")]}
        self.assertEqual(self.record(self.results(A1=each))[1]["result"], "error")

    def test_two_names_that_differ_only_in_case_are_not_evidence(self):
        self.file(name="a.txt")
        self.file(name="A.txt")
        each = {"result": "pass", "observed": "it is there", "evidence": [str(self.folder / "a.txt"), str(self.folder / "A.txt")]}
        self.assertEqual(self.record(self.results(A1=each))[1]["result"], "error")

    def test_a_credential_is_not_evidence(self):
        bad = self.file("bad.txt", "token " + "ghp_" + "A1" * 18 + "\n")
        got = self.record(self.results(A1={"result": "pass", "observed": "x", "evidence": [bad]}))[1]
        self.assertEqual((got["result"], "ghp_" in got["why"]), ("error", False))

    def test_every_result_says_what_was_observed(self):
        for bad in ({"result": "pass", "observed": " ", "evidence": [self.file()]}, {"result": "ok", "observed": "x", "evidence": []},
                    {"result": "fail", "observed": "x" * 3000, "evidence": []}, "pass", {"result": "elsewhere", "observed": "", "evidence": []}):
            self.assertEqual(self.record(self.results(A1=bad))[1]["result"], "error", bad)

    def test_a_part_that_the_matrix_excludes_or_that_is_not_there(self):
        self.platform = "wsl"
        whole = self.tmp / "cu.json"
        whole.write_text(json.dumps({i: {"result": "pass", "observed": "x", "evidence": [self.file()]} for i in ("CU-L1", "CU-L2a")}))
        self.assertEqual(self.record(str(whole), part="CU")[1]["result"], "error")
        self.platform = "macos"
        self.assertEqual(self.record(str(whole), part="CU")[1]["result"], "pass")
        self.assertEqual(self.record(part="Z")[1]["result"], "error")

    def test_an_unclean_worktree_records_nothing(self):
        results = self.results()
        (self.path / "src" / "a.rs").write_text("changed")
        self.assertEqual(self.record(results)[1]["result"], "error")

    def test_a_lost_epoch_records_nothing(self):
        results = self.results()
        self.assign(host="vadgr-linux-01", epoch=5)
        self.assertEqual(self.record(results)[1]["result"], "error")


class GateCase(CellCase):
    def gate(self, name, *argv):
        return self.ask_cells(name, "--key", self.key, *argv)[1]

    def prove(self, platform, part, q=None, ids=None, result="pass", definitions=None):
        book = parse((self.path / f"E2E/{self.minor}/e2e.md").read_text(encoding="utf-8"))
        each = {i: {"result": "pass" if ids is None or i in ids else "elsewhere", "observed": "x",
                    "evidence": [{"name": f"{i}.txt", "sha256": hashlib.sha256(f"{platform}{i}".encode()).hexdigest()}]} for i in book.parts()[part]}
        now = {c.id: c.definition for c in book.cells if c.part == part}
        q = q or heads.qualified(self.path, self.head)
        if platform == "wsl":
            # The holder asks the Linux host to build, and that host records what it built.
            self.mine.append("obligation", {"item": "item-1", "epoch": 4, "head": self.head, "qualified": q, "what": "wsl-archive",
                                            "host": "vadgr-linux-01", "platform": "linux", "parts": [], "why": "x"})
            builder = self.joined("vadgr-linux-01")
            builder.append("archive", {"item": "item-1", "epoch": 4, "head": self.head, "qualified": q, "name": "n.tar.gz",
                                       "place": f"artifacts/{q[:16]}/n.tar.gz", "sha256": "a" * 64, "size": 1})
            builder.push()
        self.mine.append("cell", {"artifact": "a" * 64 if platform == "wsl" else "","item": "item-1", "epoch": 4, "platform": platform, "head": self.head, "part": part, "result": result,
                                  "qualified": q, "cells": each,
                                  "definitions": definitions or now})
        self.mine.push()

    def approve(self, part="CU", platform="wsl", why=None):
        return self.ask_cells("approve", "--key", self.key, "--part", part, "--platform", platform)[1]


class OwnTests(GateCase):
    def raised(self):
        with contextlib.redirect_stdout(io.StringIO()):
            owed.main(["--key", self.key, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])

    def test_what_this_host_owes_on_this_head(self):
        self.raised()
        self.assertEqual(self.gate("own-cells")["result"], "refused")
        self.prove("linux", "A")
        self.assertEqual(self.gate("own-cells")["result"], "refused")
        self.prove("windows", "A")
        got = self.gate("own-cells")
        self.assertEqual((got["result"], got["head"]), ("pass", self.head))

    def test_nothing_was_raised_for_this_head(self):
        self.prove("windows", "A")
        self.assertIn("not raised", self.gate("own-cells")["why"])
        self.raised()
        self.head = self.write({"src/a.rs": "b"})
        self.assertIn("not raised", self.gate("own-cells")["why"])

    def test_what_another_platform_owes_is_not_this_hosts(self):
        q = heads.qualified(self.path, self.head)
        for platform, parts in (("windows", ["A"]), ("linux", [])):
            self.mine.append("obligation", {"item": "item-1", "epoch": 4, "head": self.head, "qualified": q, "what": "cells", "host": "x",
                                            "platform": platform, "parts": parts, "why": "x"})
        self.mine.push()
        self.assertEqual(self.gate("own-cells")["result"], "refused")

    def test_only_the_assignees_obligations_of_this_epoch_count(self):
        q = heads.qualified(self.path, self.head)
        self.mine.append("obligation", {"item": "item-1", "epoch": 4, "head": self.head, "qualified": q, "what": "cells", "host": HOST,
                                        "platform": "windows", "parts": ["A"], "why": "x"})
        self.mine.push()
        for writer, epoch in ((self.joined("vadgr-zzz-01"), 4), (self.mine, 3)):
            writer.append("obligation", {"item": "item-1", "epoch": epoch, "head": self.head, "qualified": q, "what": "cells", "host": HOST,
                                         "platform": "windows", "parts": [], "why": "x"})
            writer.push()
            self.assertEqual(self.gate("own-cells")["result"], "refused")

    def test_owing_nothing_is_a_pass(self):
        q = heads.qualified(self.path, self.head)
        self.mine.append("obligation", {"item": "item-1", "epoch": 4, "head": self.head, "qualified": q, "what": "cells", "host": HOST,
                                        "platform": "windows", "parts": [], "why": "x"})
        self.mine.push()
        self.assertEqual(self.gate("own-cells")["result"], "pass")


class EveryTests(GateCase):
    def all(self, skip=()):
        for platform in PLATFORMS:
            for part in parse(BOOK).owed(platform):
                if (platform, part) not in skip:
                    self.prove(platform, part)
        for (part, platform) in parse(BOOK).excluded:
            self.approve(part, platform)

    def test_every_platform_passed_every_part_of_its_matrix(self):
        self.all()
        self.assertEqual(self.gate("every-platform")["result"], "pass", self.gate("every-platform"))

    def test_one_part_of_one_platform_is_missing(self):
        self.all(skip={("macos", "CU")})
        got = self.gate("every-platform")
        self.assertEqual((got["result"], "macos CU" in got["why"]), ("refused", True))

    def test_the_obligations_never_replace_it(self):
        q = heads.qualified(self.path, self.head)
        for platform in PLATFORMS:
            self.mine.append("obligation", {"item": "item-1", "epoch": 4, "head": self.head, "qualified": q, "what": "cells", "host": "x",
                                            "platform": platform, "parts": [], "why": "x"})
        self.mine.push()
        self.assertEqual(self.gate("every-platform")["result"], "refused")

    def test_evidence_that_is_committed_after_keeps_it(self):
        self.all()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK.replace("| it is there | pass |", "| it is there | pass again |")})
        self.assertEqual(self.gate("every-platform")["result"], "pass")

    def test_a_code_change_voids_it(self):
        self.all()
        self.head = self.write({"src/a.rs": "b"})
        self.assertEqual(self.gate("every-platform")["result"], "refused")

    def test_a_changed_cell_voids_its_part(self):
        self.all()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK.replace("| CU-L1 | use it |", "| CU-L1 | use it twice |")})
        got = self.gate("every-platform")
        self.assertEqual((got["result"], "macos CU" in got["why"], "windows A" in got["why"]), ("refused", True, False))

    def test_a_cell_that_everybody_calls_elsewhere_was_run_by_nobody(self):
        self.all(skip={(p, "A") for p in PLATFORMS})
        for platform in PLATFORMS:
            self.prove(platform, "A", ids=["A1"])
        got = self.gate("every-platform")
        self.assertEqual((got["result"], "AW2" in got["why"]), ("refused", True))

    def test_an_exclusion_is_approved_by_the_conductor_for_its_reason(self):
        self.all()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK.replace("Not-Needed: it has no window", "Not-Needed: another reason")})
        got = self.gate("every-platform")
        self.assertEqual((got["result"], "wsl CU" in got["why"]), ("refused", True))
        self.assertEqual(self.approve("CU", "wsl")["result"], "done")
        self.assertEqual(self.gate("every-platform")["result"], "pass")

    def test_only_the_conductor_approves_and_only_what_is_excluded(self):
        self.assertEqual(self.approve("A", "wsl")["result"], "error")
        with mock.patch.object(cells, "conducts", lambda desk: False):
            self.assertEqual(self.approve()["result"], "error")


class EvidenceTests(GateCase):
    def setUp(self):
        super().setUp()
        self.docs_key = self.open(repo="vadgr-docs", branch="ev", epoch="4")[1]["key"]
        self.docs_path = next(w.path for w in self.registered() if w.key == self.docs_key)
        self.prove("windows", "A", ids=["A1"])
        self.prove("linux", "A", ids=["A1"])

    def file_it(self, files):
        was, self.path = self.path, self.docs_path
        try:
            return self.write({f"e2e_evidence/vadgr-{self.minor}/{n}": t for n, t in files.items()})
        finally:
            self.path = was

    def evidence(self):
        return self.gate("evidence", "--docs-key", self.docs_key)

    def test_every_file_that_a_pass_names_is_committed(self):
        self.file_it({"w/a.txt": "windowsA1", "l/a.txt": "linuxA1", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"})
        self.assertEqual(self.evidence()["result"], "pass", self.evidence())

    def test_one_that_is_missing_or_changed(self):
        self.file_it({"w/a.txt": "windowsA1", "l/a.txt": "changed", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"})
        got = self.evidence()
        self.assertEqual((got["result"], "linux A1" in got["why"]), ("refused", True))

    def test_another_folder_is_not_this_minors(self):
        was, self.path = self.path, self.docs_path
        self.write({"e2e_evidence/vadgr-0.1.0/a": "windowsA1", "e2e_evidence/vadgr-0.1.0/b": "linuxA1", "e2e_evidence/vadgr-0.1.0/c": "windowsAW2",
                    "e2e_evidence/vadgr-0.1.0/d": "linuxAW2"})
        self.path = was
        self.assertEqual(self.evidence()["result"], "refused")

    def test_no_result_at_all_is_no_pass(self):
        self.head = self.write({"src/a.rs": "c"})
        self.assertEqual(self.evidence()["result"], "refused")

    def test_the_documents_of_another_item(self):
        self.assertEqual(self.gate("evidence", "--docs-key", self.key)["result"], "error")


class NameTests(unittest.TestCase):
    def test_the_gates_that_it_runs(self):
        every = {n for names in REQUIRED.values() for n in names}
        self.assertLessEqual({"own-cells", "every-platform", "evidence"}, every)


if __name__ == "__main__":
    unittest.main()
