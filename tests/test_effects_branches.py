"""The names of the branches of an iteration, made and read in one place."""

import ast
import inspect
import unittest
from pathlib import Path

from tests import support  # noqa: F401  puts the skill on the path

from effects import branches
from oracle import plans, signals
from verify import fetch, mode


class NameTests(unittest.TestCase):
    def test_a_name_reads_back_as_what_made_it(self):
        for phase, iteration, item in ((1, 14, "item-1"), (0, 1, "patch-vadgr-1.2.3"), (12, 340, "a.b_c-d")):
            ref = branches.item_branch(phase, iteration, item)
            self.assertEqual(ref, f"vadgr/{phase}.{iteration}/{item}")
            self.assertEqual(branches.parsed(ref), (phase, iteration, item))
        self.assertEqual(branches.design_branch(1, 14), "vadgr/1.14/design")
        self.assertEqual(branches.parsed(branches.design_branch(1, 14)), (1, 14, branches.DESIGN))

    def test_what_is_no_branch_of_an_iteration(self):
        for ref in ("", "feat/x", "vadgr/1.14/", "vadgr/1/item-1", "vadgr/1.14", "xvadgr/1.14/item-1", "vadgr/1.14/item-1\n",
                    "vadgr/-1.14/item-1", "vadgr/1.1a/item-1"):
            self.assertIsNone(branches.parsed(ref), ref)

    def test_a_digit_outside_ascii_is_no_digit(self):
        for digit in ("\u0661", "\uff13", "\u09e9"):
            for ref in (f"vadgr/{digit}.14/item-1", f"vadgr/1.{digit}/item-1", f"vadgr/1{digit}.14/item-1"):
                self.assertIsNone(branches.parsed(ref), ref)
                self.assertIsNone(branches.ITERATION.match(ref), ref)


class ReservedIdTests(unittest.TestCase):
    def test_an_id_that_a_branch_of_its_own_would_be_mistaken_for(self):
        for item in ("design", "patch-x", "patch-1.2", "patch-1.2.3", "patch-vadgr-1.2", "patch-vadgr-1.2.3.4", "patch-", "patch-vadgr-1.2.\u0663",
                     "patch-vadgr-1.2.3\n", "patch-vadgr-1.2.0", "patch-vadgr-01.2.3", "patch-vadgr-1.2.03", "patch--1.2.3", "patch-a/b-1.2.3"):
            self.assertIsInstance(branches.item_id_problem(item), str, item)
        for item in ("patch-vadgr-1.2.3", "patch-vadgr-computer-use-10.20.30", "item-1", "designs", "a-design", "patches-1"):
            self.assertIsNone(branches.item_id_problem(item), item)


class ArchiveRefTests(unittest.TestCase):
    def test_the_names_of_the_archives(self):
        names = {
            ("vadgr", "item-1", "vadgr-win-01/fix", 3, "pushed", "vadgr-win-01"):
                "refs/vadgr/archive/vadgr/item-1/vadgr-win-01/fix/3/pushed/vadgr-win-01",
            ("vadgr-docs", "item-1", "vadgr/1.14/item-1", 1, "pushed", "vadgr-mac-01"):
                "refs/vadgr/archive/vadgr-docs/item-1/vadgr/1.14/item-1/1/pushed/vadgr-mac-01",
            ("vadgr", "patch-1.2.3", "vadgr-win-01/fix", 2, "vadgr-win-01"):
                "refs/vadgr/archive/vadgr/patch-1.2.3/vadgr-win-01/fix/2/vadgr-win-01",
        }
        for parts, ref in names.items():
            self.assertEqual(branches.archive_ref(*parts), ref)

    def test_a_part_that_makes_no_ref_name_is_refused(self):
        good = ["vadgr", "item-1", "vadgr-win-01/fix", 3, "pushed", "vadgr-win-01"]
        for bad in ("", "a..b", "a.", "a.lock", "a.lock/b", "-x", "a//b", "/a", "a/", "--upload-pack=x", "a b", "a\n", ".a"):
            for at in (0, 1, 2, 4, 5):
                parts = [*good[:at], bad, *good[at + 1:]]
                with self.assertRaises(ValueError, msg=(bad, at)):
                    branches.archive_ref(*parts)

    def test_the_conductor_and_the_worktree_command_name_archives_with_it(self):
        from fleet import keep
        from supervisor import work
        self.assertIs(keep.archive_ref, branches.archive_ref)
        self.assertIs(work.archive_ref, branches.archive_ref)

    def test_no_module_of_the_effects_imports_the_fleet(self):
        for path in sorted(Path(branches.__file__).parent.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            names |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            self.assertEqual([n for n in names if n == "fleet" or n.startswith("fleet.")], [], path.name)


class OnePatternTests(unittest.TestCase):
    def test_it_is_the_pattern_of_the_oracle_the_mode_and_the_fetch_job(self):
        self.assertEqual({branches.ITERATION.pattern}, {fetch.ITEM.pattern, signals._BRANCH.pattern, mode._BRANCH.pattern})
        self.assertEqual(branches._PATCH.pattern, plans.PATCH.pattern)

    def test_it_needs_the_standard_library_alone(self):
        tree = ast.parse(inspect.getsource(branches))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"__future__", "re"})


if __name__ == "__main__":
    unittest.main()
