import contextlib
import io
import json
import re
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import VERSION_ONE
from tests.support import git
from tests.test_effects_run import HOST, REPO
from tests.test_gates_plan import TOKEN, PlanCase
from tests.test_verify_parts import BOOK, NAMED

from commands.view import LedgerView
from gates import items
from ledger import lease as L
from obligations import heads, owed
from verify.parts import PLATFORMS, parse

RULES = {"schema": 1, "repos": {"vadgr": [
    {"path": "^docs/.*\\.md$", "owes": [], "why": "no code"},
    {"path": "^src/win/", "owes": ["windows"], "why": "compiled for Windows alone"},
    {"path": "^src/mac/", "owes": ["macos"], "why": "compiled for macOS alone"}]}}
NOW = {c.id: c.definition for c in parse(BOOK).cells}


class RuleTests(unittest.TestCase):
    def owes(self, *paths, repo="vadgr"):
        return owed.platforms_of(RULES, repo, list(paths))

    def test_a_path_of_a_rule(self):
        self.assertEqual(self.owes("docs/x.md")[0], set())
        self.assertEqual(self.owes("src/win/a.rs")[0], {"windows"})
        self.assertEqual(self.owes("src/win/a.rs", "src/mac/b.rs", "docs/x.md")[0], {"windows", "macos"})

    def test_a_path_of_no_rule_is_everybodys(self):
        for paths in (("src/a.rs",), ("src/win/a.rs", "src/a.rs"), ("xdocs/x.md",), ("docs/x.md.rs",)):
            got, why = self.owes(*paths)
            self.assertEqual((got, "src" in why or "docs" in why), (set(PLATFORMS), True), paths)

    def test_a_repository_of_no_rules(self):
        self.assertEqual(self.owes("docs/x.md", repo="vadgr-mobile")[0], set(PLATFORMS))

    def test_what_is_everybodys_whatever_a_rule_says(self):
        rules = {"schema": 1, "repos": {"vadgr": [{"path": ".", "owes": [], "why": "all"}]}}
        for path in ("Cargo.toml", "Cargo.lock", "sub/Cargo.toml", "pyproject.toml", "requirements.txt", "requirements-dev.txt", "pubspec.yaml",
                     "pubspec.lock", "package.json", "package-lock.json", "uv.lock", "go.mod", "go.sum", "rust-toolchain.toml",
                     ".github/workflows/ci.yml", "packaging/x.wxs", "install.sh", "install.ps1", "build.rs", "a/Dockerfile", ".tool-versions",
                     ".cargo/config.toml", "src/legal/TERMS.rtf"):
            self.assertEqual(owed.platforms_of(rules, "vadgr", [path])[0], set(PLATFORMS), path)
        self.assertEqual(owed.platforms_of(rules, "vadgr", ["src/a.rs"])[0], set())

    def test_the_file_that_ships_is_whole(self):
        rules = owed.read_rules()
        for repo, rows in rules["repos"].items():
            for row in rows:
                re.compile(row["path"])
                self.assertTrue(row["path"].startswith("^") and row["why"] and set(row["owes"]) <= set(PLATFORMS), (repo, row))

    def test_a_file_that_is_not_whole_is_an_error(self):
        for bad in ({}, {"schema": 2, "repos": {}}, {"schema": 1, "repos": []}, {"schema": 1, "repos": {"v": [{"path": "("}]}},
                    {"schema": 1, "repos": {"v": [{"path": "^x", "owes": ["bsd"], "why": "w"}]}},
                    {"schema": 1, "repos": {"v": [{"path": "x", "owes": [], "why": "w"}]}},
                    {"schema": 1, "repos": {"v": [{"path": "^x", "owes": [], "why": ""}]}}):
            with self.assertRaises(ValueError):
                owed.checked(bad)


class OwedTests(unittest.TestCase):
    def of(self, platform, changed, was=None, book=BOOK):
        return owed.parts_of(parse(book), RULES, "vadgr", platform, changed, NOW if was is None else was)

    def test_a_platform_that_never_passed_owes_all_of_its_matrix(self):
        self.assertEqual(owed.parts_of(parse(BOOK), RULES, "vadgr", "macos", None, {})[0], ["A", "CU"])
        self.assertEqual(owed.parts_of(parse(BOOK), RULES, "vadgr", "wsl", None, {})[0], ["A"])

    def test_by_the_changes_since(self):
        self.assertEqual(self.of("macos", ["src/win/a.rs"])[0], [])
        self.assertEqual(self.of("windows", ["src/win/a.rs"])[0], ["A"])
        self.assertEqual(self.of("macos", ["src/a.rs"])[0], ["A", "CU"])

    def test_nothing_changed(self):
        self.assertEqual(self.of("macos", [])[0], [])

    def test_a_cell_whose_definition_changed_is_owed_with_its_part(self):
        book = BOOK.replace("| CU-L1 | use it |", "| CU-L1 | use it twice |")
        self.assertEqual(self.of("macos", ["docs/x.md"], book=book)[0], ["CU"])
        self.assertEqual(self.of("windows", ["docs/x.md"], book=book)[0], [])

    def test_a_change_of_a_cell_that_it_does_not_have_is_not_its_own(self):
        was = {c.id: c.definition for c in parse(NAMED).cells}
        book = NAMED.replace("| start it |", "| start it twice |")
        self.assertEqual([self.of(p, [], was=was, book=book)[0] for p in ("windows", "linux", "macos", "wsl")], [[], [], ["A"], ["A"]])

    def test_a_new_cell_is_owed_and_one_that_is_gone_is_not(self):
        book = BOOK.replace("| **AW2** |", "| A3 | x | y | z | |\n| **AW2** |")
        self.assertEqual(self.of("windows", [], book=book)[0], ["A"])
        self.assertEqual(self.of("windows", [], was={**NOW, "A9": "x"})[0], [])

    def test_the_reason_is_said(self):
        for got in (self.of("macos", ["src/a.rs"]), self.of("macos", []), owed.parts_of(parse(BOOK), RULES, "vadgr", "wsl", None, {})):
            self.assertTrue(got[1])


class HeadTests(PlanCase):
    def setUp(self):
        super().setUp()
        self.key = self.open(branch="p", epoch="4")[1]["key"]
        self.path = next(w.path for w in self.registered() if w.key == self.key)

    def test_evidence_and_runbooks_do_not_move_it(self):
        one = self.write({"src/a.rs": "a", "E2E/0.9.9/e2e.md": "x"})
        was = heads.qualified(self.path, one)
        self.assertRegex(was, r"\A[0-9a-f]{64}\Z")
        two = self.write({"E2E/0.9.9/e2e.md": "y", "e2e_evidence/z.json": "{}", "E2E/README.md": "r", "E2E/0.9.9/harness/README.md": "h"})
        self.assertEqual(heads.qualified(self.path, two), was)
        self.assertEqual(heads.changed(self.path, one, two), [])

    def test_a_harness_is_code_and_moves_it(self):
        # A harness judges cells: a fix of it voids what it judged.
        one = self.write({"src/a.rs": "a", "E2E/0.9.9/harness/compare.py": "x = 1"})
        two = self.write({"E2E/0.9.9/harness/compare.py": "x = 2"})
        self.assertNotEqual(heads.qualified(self.path, two), heads.qualified(self.path, one))
        self.assertEqual(heads.changed(self.path, one, two), ["E2E/0.9.9/harness/compare.py"])

    def test_anything_else_does(self):
        one = self.write({"src/a.rs": "a"})
        for files in ({"src/a.rs": "b"}, {"src/E2E/x.md": "x"}, {"E2E.md": "x"}, {"README.md": "x"}):
            was, one = heads.qualified(self.path, one), self.write(files)
            self.assertNotEqual(heads.qualified(self.path, one), was, files)

    def test_a_commit_that_is_not_there_is_an_error(self):
        with self.assertRaises(Exception):
            heads.qualified(self.path, "f" * 40)


class RaiseCase(PlanCase):
    def setUp(self):
        super().setUp()
        self.plan_item()
        self.key = self.open(branch="p", epoch="4")[1]["key"]
        self.path = next(w.path for w in self.registered() if w.key == self.key)
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK, "src/a.rs": "a"})

    def owes(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = owed.main(["--key", self.key, *argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def recorded(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "obligation"]


class RaiseTests(RaiseCase):
    def test_one_for_each_platform_to_its_primary_host(self):
        code, got = self.owes()
        self.assertEqual((code, got["result"]), (0, "done"), got)
        rows = {r["platform"]: r for r in self.recorded() if r["what"] == "cells"}
        self.assertEqual({p: r["host"] for p, r in rows.items()},
                         {"windows": "vadgr-win-01", "linux": "vadgr-linux-01", "macos": "vadgr-macos-01", "wsl": "vadgr-wsl-01"})
        self.assertEqual({p: r["parts"] for p, r in rows.items()}, {"windows": ["A"], "linux": ["A"], "macos": ["A", "CU"], "wsl": ["A"]})
        self.assertEqual({r["head"] for r in rows.values()}, {self.head})
        self.assertEqual({r["qualified"] for r in rows.values()}, {heads.qualified(self.path, self.head)})

    def test_each_obligation_names_the_definitions_of_what_it_owes(self):
        from verify.parts import parse
        self.owes()
        book = parse(BOOK)
        for row in (r for r in self.recorded() if r["what"] == "cells"):
            want = {p: {c.id: c.definition for c in book.cells if c.part == p} for p in row["parts"]}
            self.assertEqual(row["definitions"], want, row["platform"])

    def test_it_names_no_cell_that_the_platform_does_not_have(self):
        self.head = self.write({f"E2E/{self.minor}/e2e.md": NAMED})
        self.owes()
        rows = {r["platform"]: r["definitions"] for r in self.recorded() if r["what"] == "cells"}
        self.assertEqual({p: set(d["A"]) for p, d in rows.items()},
                         {"windows": {"A1"}, "linux": {"A1"}, "macos": {"A1", "AW2"}, "wsl": {"A1", "AW2"}})

    def test_a_backup_host_owes_nothing(self):
        spare = {**VERSION_ONE["hosts"][3], "host_id": "vadgr-macos-02", "machine_id": "m3", "hostname": "M3", "role": "backup"}
        self.owner_writes("hosts.json", json.dumps({**VERSION_ONE, "machines": [*VERSION_ONE["machines"], {"machine_id": "m3"}],
                                                    "hosts": [*VERSION_ONE["hosts"], spare]}), "spare")
        self.owes()
        self.assertEqual({r["host"] for r in self.recorded() if r["platform"] == "macos"}, {"vadgr-macos-01"})

    def test_the_archive_is_owed_by_linux_when_wsl_owes_a_cell(self):
        self.owes()
        (one,) = [r for r in self.recorded() if r["what"] == "wsl-archive"]
        self.assertEqual((one["host"], one["platform"], one["head"]), ("vadgr-linux-01", "linux", self.head))

    def test_no_archive_when_wsl_owes_none(self):
        book = re.sub(r"\| A: the install \| pass \|", "| A: the install | Not-Needed: none |", BOOK)
        self.head = self.write({f"E2E/{self.minor}/e2e.md": book})
        self.owes()
        self.assertEqual([r for r in self.recorded() if r["what"] == "wsl-archive"], [])

    def test_the_negative_is_recorded_too(self):
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK.replace("| A: the install | pass | not run |", "| A: the install | pass | Not-Needed: x |")})
        self.owes()
        (linux,) = [r for r in self.recorded() if r["platform"] == "linux" and r["what"] == "cells"]
        self.assertEqual((linux["parts"], bool(linux["why"])), ([], True))

    def test_asked_twice_records_once(self):
        self.owes()
        n = len(self.recorded())
        self.assertEqual(self.owes()[1]["result"], "done")
        self.assertEqual(len(self.recorded()), n)

    def test_a_platform_with_no_host_is_owed_to_nobody_and_stops_no_other(self):
        self.owner_writes("hosts.json", json.dumps({**VERSION_ONE, "hosts": [h for h in VERSION_ONE["hosts"] if h["platform"] != "macos"]}), "less")
        self.assertEqual(self.owes()[1]["result"], "done")
        self.assertEqual({r["platform"]: r["host"] for r in self.recorded() if r["what"] == "cells"},
                         {"windows": HOST, "wsl": "vadgr-wsl-01", "linux": "vadgr-linux-01", "macos": ""})

    def test_with_no_host_map_nothing_is_owed(self):
        with mock.patch.object(LedgerView, "host_map", lambda view: None):
            self.assertIn("host map", self.owes()[1]["why"])
        self.assertEqual(self.recorded(), [])

    def test_a_runbook_that_cannot_be_read_owes_nothing_away(self):
        for text in ("# none\n", None):
            if text is None:
                git(self.path, "rm", "-q", f"E2E/{self.minor}/e2e.md")
                git(self.path, "commit", "-q", "-m", "gone")
            else:
                self.write({f"E2E/{self.minor}/e2e.md": text})
            self.assertEqual(self.owes()[1]["result"], "error")
        self.assertEqual(self.recorded(), [])

    def test_a_worktree_that_is_not_the_items_product_is_an_error(self):
        self.key = self.open(repo="vadgr-docs", branch="d", epoch="4")[1]["key"]
        self.assertIn("no worktree of", self.owes()[1]["why"])

    def test_a_lost_epoch(self):
        self.assign(host="vadgr-linux-01", epoch=5)
        self.assertEqual(self.owes()[1]["result"], "error")

    def test_what_a_platform_proved_is_not_asked_again(self):
        q = heads.qualified(self.path, self.head)
        self.mine.append("cell", {"item": "item-1", "epoch": 4, "platform": "windows", "head": self.head, "qualified": q, "part": "A",
                                  "cells": {"A1": {"result": "pass"}, "AW2": {"result": "pass"}},
                                  "definitions": {c: NOW[c] for c in ("A1", "AW2")}, "result": "pass"})
        self.mine.push()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.owes()
        rows = {r["platform"]: r["parts"] for r in self.recorded() if r["what"] == "cells"}
        self.assertEqual((rows["windows"], rows["linux"]), ([], ["A"]))
        self.head = self.write({"src/a.rs": "b"})
        self.owes()
        rows = {r["platform"]: r["parts"] for r in self.recorded() if r["what"] == "cells" and r["head"] == self.head}
        self.assertEqual(rows["windows"], ["A"])


    def test_the_final_pass_is_owed_whatever_was_proved(self):
        q = heads.qualified(self.path, self.head)
        self.mine.append("cell", {"item": "item-1", "epoch": 4, "platform": "windows", "head": self.head, "qualified": q, "part": "A",
                                  "cells": {"A1": {"result": "pass"}, "AW2": {"result": "pass"}},
                                  "definitions": {c: NOW[c] for c in ("A1", "AW2")}, "result": "pass"})
        self.mine.push()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        code, got = self.owes("--final")
        self.assertEqual((code, got["result"]), (0, "done"), got)
        rows = {r["platform"]: r for r in self.recorded() if r["what"] == "cells" and r["head"] == self.head}
        self.assertEqual({p: r["parts"] for p, r in rows.items()}, {"windows": ["A"], "linux": ["A"], "macos": ["A", "CU"], "wsl": ["A"]})
        self.assertIn("final", rows["windows"]["why"])

    def test_a_proved_head_that_is_not_here_owes_everything(self):
        self.mine.append("cell", {"item": "item-1", "epoch": 4, "platform": "windows", "head": "f" * 40, "qualified": "other", "part": "A",
                                  "cells": {"A1": {"result": "pass"}, "AW2": {"result": "pass"}},
                                  "definitions": {c: NOW[c] for c in ("A1", "AW2")}, "result": "pass"})
        self.mine.push()
        code, got = self.owes()
        self.assertEqual((code, got["result"]), (0, "done"), got)
        self.assertEqual({r["platform"]: r["parts"] for r in self.recorded() if r["what"] == "cells"}["windows"], ["A"])


class OwnerAskedTests(RaiseCase):
    """A platform that the owner named owes its parts until it proves a head that holds the fix."""

    def proved_windows(self):
        q = heads.qualified(self.path, self.head)
        self.mine.append("cell", {"item": "item-1", "epoch": 4, "platform": "windows", "head": self.head, "qualified": q, "part": "A",
                                  "cells": {"A1": {"result": "pass"}, "AW2": {"result": "pass"}},
                                  "definitions": {c: NOW[c] for c in ("A1", "AW2")}, "result": "pass"})
        self.mine.push()

    def asked(self, platforms, fix=None, reply=""):
        L.conductor_record(self.mine, "owner-finding", {
            "item": "item-1", "epoch": 4, "finding": "owner-x", "gate": "owner-request", "head": "", "kind": "owner",
            "title": "the owner's request", "where": "ORG/vadgr#7", "detail": "on Windows too", "observed": 0, "on_demand": False,
            "platforms": platforms, "from": "github"})
        if fix is not None or reply:
            self.mine.append("closure", {"item": "item-1", "epoch": 4, "finding": "owner-x", "fix": fix or "", "reply": reply})
            self.mine.push()

    def windows(self):
        rows = [r for r in self.recorded() if r["what"] == "cells" and r["platform"] == "windows" and r["head"] == self.head]
        return rows[-1]["parts"], rows[-1]["why"]

    def test_a_fix_that_the_proved_head_does_not_hold(self):
        self.proved_windows()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.asked(["windows"], fix=self.head)
        self.owes()
        parts, why = self.windows()
        self.assertEqual(parts, ["A"])
        self.assertIn("the owner asked", why)

    def test_a_proved_head_that_holds_the_fix_owes_by_the_rules(self):
        fix = self.head
        self.proved_windows()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.asked(["windows"], fix=fix)
        self.owes()
        self.assertEqual(self.windows()[0], [])

    def test_an_open_request_owes(self):
        self.proved_windows()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.asked(["windows"])
        self.owes()
        self.assertEqual(self.windows()[0], ["A"])

    def test_a_reply_with_no_fix_or_another_platform_owes_nothing_more(self):
        self.proved_windows()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.asked(["windows"], reply="nothing to change")
        self.owes()
        self.assertEqual(self.windows()[0], [])

    def test_a_request_closed_by_a_reply_is_still_run_on_the_final_head(self):
        self.proved_windows()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.asked(["windows"], reply="nothing to change")
        self.owes("--final")
        self.assertEqual(self.windows()[0], ["A"])

    def test_a_platform_the_owner_did_not_name(self):
        self.proved_windows()
        self.head = self.write({f"E2E/{self.minor}/e2e.md": BOOK + "\nmore prose\n"})
        self.asked(["macos"], fix=self.head)
        self.owes()
        self.assertEqual(self.windows()[0], [])


if __name__ == "__main__":
    unittest.main()
