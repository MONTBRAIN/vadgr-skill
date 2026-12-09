"""The names of the branches of an iteration, made and read in one place."""

import ast
import inspect
import unittest

from tests import support  # noqa: F401  puts the skill on the path

from effects import branches
from oracle import signals
from verify import fetch, mode


class NameTests(unittest.TestCase):
    def test_a_name_reads_back_as_what_made_it(self):
        for phase, iteration, item in ((1, 14, "item-1"), (0, 1, "patch-1.2.3"), (12, 340, "a.b_c-d")):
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
        for item in ("design", "patch-x", "patch-1.2", "patch-1.2.3.4", "patch-", "patch-1.2.\u0663", "patch-1.2.3\n"):
            self.assertIsInstance(branches.item_id_problem(item), str, item)
        for item in ("patch-1.2.3", "patch-10.20.30", "item-1", "designs", "a-design", "patches-1"):
            self.assertIsNone(branches.item_id_problem(item), item)


class OnePatternTests(unittest.TestCase):
    def test_it_is_the_pattern_of_the_oracle_the_mode_and_the_fetch_job(self):
        self.assertEqual({branches.ITERATION.pattern}, {fetch.ITEM.pattern, signals._BRANCH.pattern, mode._BRANCH.pattern})

    def test_it_needs_the_standard_library_alone(self):
        tree = ast.parse(inspect.getsource(branches))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"__future__", "re"})


if __name__ == "__main__":
    unittest.main()
