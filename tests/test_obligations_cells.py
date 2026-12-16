import contextlib
import hashlib
import io
import json
import unittest
from unittest import mock

from tests.support import git
from tests.test_effects_run import HOST
from tests.test_gates_plan import TOKEN
from tests.test_obligations_owed import RaiseCase
from tests.test_verify_parts import BOOK, NAMED

from gates.items import REQUIRED
from ledger import lease as L
from obligations import cells, handoff, heads, owed
from verify.parts import PLATFORMS, parse

DEFS = {c.id: c.definition for c in parse(BOOK).cells}


def blob(data: bytes) -> str:
    """The git blob id of those bytes, as git derives it."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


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
                "AW2": {"result": "pass", "observed": "it runs", "evidence": [self.file()]}}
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
        named = git(self.folder, "hash-object", "--no-filters", "a1.txt").stdout.strip()
        self.assertEqual(one["cells"]["A1"]["evidence"], [{"name": "a1.txt", "sha256": hashlib.sha256(b"exit 0\n").hexdigest(), "blob": named}])
        self.assertEqual(named, blob(b"exit 0\n"))
        self.assertEqual(one["definitions"], {i: DEFS[i] for i in ("A1", "AW2")})

    def test_its_evidence_is_in_the_store_for_whoever_takes_the_item_over(self):
        self.record()
        refs = git(self.tmp, "ls-remote", self.storage.as_uri()).stdout
        self.assertIn(f"refs/vadgr/evidence/item-1/{HOST}/A", refs)
        self.storage.rename(self.tmp / "away.git")
        self.assertEqual((self.record()[1]["result"], len(self.kept())), ("error", 1))

    def test_a_part_with_no_evidence_sends_nothing_to_the_store(self):
        nothing = self.results(**{i: {"result": "blocked", "observed": "x", "evidence": []} for i in ("A1", "AW2")})
        self.assertEqual(self.record(nothing)[1]["result"], "blocked")
        self.assertEqual(git(self.tmp, "ls-remote", self.storage.as_uri()).stdout, "")

    def test_one_that_fails_or_is_blocked_makes_the_part_so(self):
        for end in ("fail", "blocked"):
            got = self.record(self.results(A1={"result": end, "observed": "it is not", "evidence": []}))[1]
            self.assertEqual((got["result"], self.kept()[-1]["result"]), (end, end))
        both = self.results(A1={"result": "blocked", "observed": "x", "evidence": []}, AW2={"result": "fail", "observed": "x", "evidence": []})
        self.assertEqual(self.record(both)[1]["result"], "fail")

    def test_every_cell_of_the_part_has_a_result_and_no_other_has(self):
        for each in ({"AW2": None}, {"CU-L1": {"result": "blocked", "observed": "x", "evidence": []}}):
            self.assertEqual(self.record(self.results(**each))[1]["result"], "error", each)
        self.assertEqual(self.kept(), [])

    def test_this_platform_answers_for_the_cells_that_it_has(self):
        self.head = self.write({f"E2E/{self.minor}/e2e.md": NAMED})
        self.assertEqual(self.record()[1]["why"], "give one result for each of A1, and no other")
        self.assertEqual(self.record(self.results(AW2=None))[1]["result"], "pass")
        (one,) = self.kept()
        self.assertEqual((set(one["cells"]), set(one["definitions"])), ({"A1"}, {"A1"}))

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

    def test_a_machine_of_a_tailnet_is_not_evidence_unless_the_code_under_test_names_it(self):
        one = "100." + "101.102.103"                     # in parts, so that no check of this repository reads one here
        for data in (f"left: {one}\n".encode(), f"left: {one}\n".encode("utf-16")):
            (self.folder / "seen.txt").write_bytes(data)
            each = {"result": "pass", "observed": "x", "evidence": ["seen.txt"]}
            got = self.record(self.results(A1=each))[1]
            self.assertEqual((got["result"], "seen.txt" in got["why"], one in got["why"]), ("error", True, False), got)
        self.assertEqual(self.kept(), [])
        self.head = self.write({"tests/pair.rs": one})
        self.assertEqual(self.record(self.results(A1=each))[1]["result"], "pass")

    def test_a_credential_is_not_evidence(self):
        bad = self.file("bad.txt", "token " + "ghp_" + "A1" * 18 + "\n")
        got = self.record(self.results(A1={"result": "pass", "observed": "x", "evidence": [bad]}))[1]
        self.assertEqual((got["result"], "ghp_" in got["why"]), ("error", False))

    def test_every_result_says_what_was_observed(self):
        for bad in ({"result": "pass", "observed": " ", "evidence": [self.file()]}, {"result": "ok", "observed": "x", "evidence": []},
                    {"result": "fail", "observed": "x" * 3000, "evidence": []}, "pass", {"result": "elsewhere", "observed": "x", "evidence": []}):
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

    def prove(self, platform, part, q=None, result="pass", definitions=None, named=True):
        """Each cell names one file whose bytes are the platform and the cell; with named
        False, as a host recorded it before a row named its blob id."""
        book = parse((self.path / f"E2E/{self.minor}/e2e.md").read_text(encoding="utf-8"))
        data = {i: f"{platform}{i}".encode() for i in book.parts()[part]}
        each = {i: {"result": "pass", "observed": "x",
                    "evidence": [{"name": f"{i}.txt", "sha256": hashlib.sha256(d).hexdigest(), **({"blob": blob(d)} if named else {})}]}
                for i, d in data.items()}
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
        git(self.path, "push", "-q", "origin", f"HEAD:refs/heads/{HOST}/p")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            handoff.main(["request", "--key", self.key, "--what", "approval", "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
            handoff.main(["list", "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        rows = [r for r in json.loads(out.getvalue().splitlines()[-1])["open"] if r["what"] == "approval"]
        return self.ask_cells("approve", "--id", rows[0]["id"] if rows else "none", "--part", part, "--platform", platform)[1]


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

    def test_a_changed_cell_is_owed_also_under_an_older_obligation_of_the_same_qualified_head(self):
        # The runbook is outside the qualified head, so an obligation that owed nothing still matches after a cell changed.
        self.raised()
        self.prove("windows", "A")
        self.head = self.write({"README.md": "only words"})
        self.raised()
        self.assertEqual(self.gate("own-cells")["result"], "pass")
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK.replace("| A1 | fresh | install it | it is there | pass |",
                                                                         "| A1 | fresh | install it twice | it is there | pass |")})
        got = self.gate("own-cells")
        self.assertEqual(got["result"], "refused", got)
        self.assertIn("A", got["why"])

    def test_the_parts_of_a_final_obligation_are_owed_where_the_rules_owe_none(self):
        self.raised()
        self.prove("windows", "A")
        self.head = self.write({"README.md": "only words"})
        with contextlib.redirect_stdout(io.StringIO()):
            owed.main(["--key", self.key, "--final", "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        got = self.gate("own-cells")
        self.assertEqual(got["result"], "refused", got)
        self.assertIn("A", got["why"])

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
        # Nothing is owed when the obligation and the rules now both owe nothing: here Windows proved its part.
        self.prove("windows", "A")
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

    def test_a_platform_that_no_host_has_any_more_is_named(self):
        self.all(skip={("macos", "CU")})
        self.assertNotIn("no host", self.gate("every-platform")["why"])
        for lines, want in ((["no host for macos: item-1", "no host for linux: item-2", "no host for wsl: item-1"], "; no host for macos, wsl"),
                            (["machine m2 is gone"], "CU")):
            L.conductor_record(self.mine, "judgement", {"what": "needs-you", "lines": lines})
            self.assertTrue(self.gate("every-platform")["why"].endswith(want), self.gate("every-platform")["why"])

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
        self.prove("windows", "A")
        self.prove("linux", "A")

    def file_it(self, files, attributes=".gitattributes"):
        """Commits those files in the evidence folder of the minor, with its attribute file at that
        place in it, or none."""
        files = {**files, attributes: "* -text\n"} if attributes else files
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

    def test_the_record_of_the_gate_names_the_qualified_tree_of_its_head(self):
        self.evidence()
        said = [r.body for r in self.mine.records(HOST) if r.kind == "gate"][-1]
        self.assertEqual((said["gate"], said["head"], said["qualified"]), ("evidence", self.head, heads.qualified(self.path, self.head)))

    def test_the_evidence_of_a_patch_needs_its_row_of_the_log(self):
        self.file_it({"w/a.txt": "windowsA1", "l/a.txt": "linuxA1", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"})
        with mock.patch.object(cells, "patch_named", lambda item: ("vadgr", "0.4.13")):
            self.assertIn("general/PATCHES.md has no row of vadgr 0.4.13", self.evidence()["why"])
            was, self.path = self.path, self.docs_path
            self.write({"general/PATCHES.md": "| `0.4.13` | `vadgr` | 4 | `A1` | x |\n"})
            self.path = was
            self.assertEqual(self.evidence()["result"], "pass", self.evidence())

    def test_one_that_is_missing_or_changed(self):
        self.file_it({"w/a.txt": "windowsA1", "l/a.txt": "changed", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"})
        got = self.evidence()
        self.assertEqual((got["result"], "linux A1" in got["why"]), ("refused", True))
        with mock.patch.object(cells, "patch_named", lambda item: ("vadgr", "0.4.13")):
            self.assertIn("linux A1", self.evidence()["why"])        # and not only its row of the log

    def test_the_folder_holds_its_attribute_file_at_its_top(self):
        every = {"w/a.txt": "windowsA1", "l/a.txt": "linuxA1", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"}
        for attributes in (None, "w/.gitattributes"):
            with self.subTest(attributes=attributes):
                self.file_it(every, attributes=attributes)
                got = self.evidence()
                self.assertEqual((got["result"], "line conversion" in got["why"]), ("refused", True), got)
                self.file_it({}, attributes=".gitattributes")
                self.assertEqual(self.evidence()["result"], "pass", self.evidence())
                was, self.path = self.path, self.docs_path
                git(self.path, "rm", "-q", "-r", "--", f"e2e_evidence/vadgr-{self.minor}")
                git(self.path, "commit", "-q", "-m", "docs: none")
                self.path = was

    def test_an_attribute_file_of_other_bytes_is_refused(self):
        git(self.docs_path, "config", "core.autocrlf", "false")
        every = {"w/a.txt": "windowsA1", "l/a.txt": "linuxA1", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"}
        for text in ("* -text\r\n", "* text\n", "* -text"):
            with self.subTest(text=text):
                self.file_it({**every, ".gitattributes": text}, attributes=None)
                got = self.evidence()
                self.assertEqual((got["result"], "line conversion" in got["why"]), ("refused", True), got)

    def test_another_folder_is_not_this_minors(self):
        was, self.path = self.path, self.docs_path
        self.write({"e2e_evidence/vadgr-0.1.0/a": "windowsA1", "e2e_evidence/vadgr-0.1.0/b": "linuxA1", "e2e_evidence/vadgr-0.1.0/c": "windowsAW2",
                    "e2e_evidence/vadgr-0.1.0/d": "linuxAW2"})
        self.path = was
        self.file_it({})
        got = self.evidence()
        self.assertEqual((got["result"], got["why"].startswith("not committed: ")), ("refused", True), got)

    def test_a_row_with_no_blob_id_is_refused_until_its_host_records_again(self):
        self.file_it({"w/a.txt": "windowsA1", "l/a.txt": "linuxA1", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"})
        self.prove("linux", "A", named=False)
        got = self.evidence()
        self.assertEqual((got["result"], "records it again: linux A1, linux AW2" in got["why"]), ("refused", True), got)
        self.prove("linux", "A")
        self.assertEqual(self.evidence()["result"], "pass", self.evidence())

    def test_the_tree_at_the_head_of_the_documents_counts(self):
        self.file_it({"w/a.txt": "windowsA1", "l/a.txt": "linuxA1", "w/b.txt": "windowsAW2", "l/b.txt": "linuxAW2"})
        (self.docs_path / f"e2e_evidence/vadgr-{self.minor}/l/a.txt").write_text("changed", encoding="utf-8")
        self.assertEqual(self.evidence()["result"], "pass", self.evidence())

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
