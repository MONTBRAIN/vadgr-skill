"""The live driver of the comparison counts the cells of a runbook its own way. Where its way differs
from the code's, a live run fails although the code is right, so the two must mark a table the same."""

import unittest

from tests import support  # noqa: F401  puts the skill on the path

from tests.e2e_compare import own_cells
from verify import runbooks

TABLE = "| {first} | Expected |\n|---|---|\n| {id} | it holds |\n\n"


class MarkTests(unittest.TestCase):
    def test_the_driver_reads_a_marked_table_as_the_code_does(self):
        for first, ident in (("**id**", "A1"), ("id", "**A1**"), ("`id`", "A1"), ("*cell*", "A1"), ("cell", "A 1"),
                             ("**#**", "**B2**")):
            with self.subTest(first=first, ident=ident):
                body = "## Part A: x\n\n" + TABLE.format(first=first, id=ident)
                own, _ = own_cells(body)
                self.assertEqual(sorted((i, n) for i, n, _ in own), sorted(runbooks.read(body).cells))


if __name__ == "__main__":
    unittest.main()
