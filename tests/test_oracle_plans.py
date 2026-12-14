"""The iterations of the plan, read by the oracle and by the gates with one reader."""

import unittest
from unittest import mock

from tests.test_mode import PLANS

from gates import mode as M
from oracle import plans as P


class PlansTests(unittest.TestCase):
    def test_the_iterations_in_their_order(self):
        got = P.iterations(PLANS)
        self.assertEqual([(i.phase, i.number) for i in got], [(0, 1), (0, 2), (1, 1)])
        self.assertEqual(got[0].versions, {"vadgr": ("1.1.0",), "vadgr-mobile": ("1.2.0",)})
        self.assertEqual(got[1].versions, {"vadgr": ("1.3.0", "1.3.1")})
        self.assertEqual(got[2].name, "1.1")

    def test_a_plan_with_no_iteration_is_refused(self):
        with self.assertRaises(ValueError):
            P.iterations("# Plan\n")

    def test_another_table_of_a_phase_is_not_read(self):
        # The plan's second phase has another table first; give it a header row of its own.
        header = "| # | iteration | `vadgr` | `vadgr-mobile` | `vadgr-computer-use` | how it ends |\n|---|---|---|---|---|---|\n"
        plan = PLANS.replace("### Not the table\n\n", "### Not the table\n\n" + header)
        self.assertNotEqual(plan, PLANS)
        self.assertEqual([i.versions for i in P.iterations(plan)], [i.versions for i in P.iterations(PLANS)])

    def test_the_rows_of_each_iteration_table_with_its_phase(self):
        header = ("#", "iteration", "`vadgr`", "`vadgr-mobile`", "`vadgr-computer-use`", "how it ends")
        delimiter = ("---",) * 6
        self.assertEqual(P.rows(PLANS), [
            P.Row(0, 1, header), P.Row(0, 1, delimiter),
            P.Row(0, 1, ("1", "first", "`1.1.0`", "`1.2.0`", "frozen", "x")),
            P.Row(0, 1, ("2", "second", "`1.3.0` (first), then `1.3.1` (fix)", "-", "-", "y")),
            P.Row(1, 2, header), P.Row(1, 2, delimiter),
            P.Row(1, 2, ("1", "third", "`2.1.0`", "`2.2.0`", "`2.3.0`", "v")),
        ])
        self.assertEqual(P.rows("# Plan\n"), [])
        self.assertEqual(P.rows("## Notes\n\n### The iterations in this phase\n\n| # | x |\n|---|---|\n"), [])

    def test_a_table_with_no_header_in_a_later_phase_names_no_iteration(self):
        plan = PLANS + "\n## Phase 2: Third\n\n### The iterations in this phase\n\n| 1 | fourth | `3.0.0` | - | - | u |\n"
        self.assertEqual([i.name for i in P.iterations(plan)], [i.name for i in P.iterations(PLANS)])

    def test_the_iterations_are_read_from_the_rows(self):
        given = [P.Row(2, 1, ("#", "iteration", "`vadgr`")), P.Row(2, 1, ("4", "x", "`3.0.0`"))]
        with mock.patch.object(P, "rows", return_value=given):
            got = P.iterations("ignored")
        self.assertEqual([(i.phase, i.number, i.versions) for i in got], [(2, 4, {"vadgr": ("3.0.0",)})])

    def test_a_second_section_of_a_phase_reads_its_own_header(self):
        second = "\n### Notes\n\n### The iterations in this phase\n\n| 3 | b | `1.4.0` | - | - | y |\n"
        plan = PLANS.replace("\n## Phase 1: Second", second + "\n## Phase 1: Second")
        self.assertEqual([i.name for i in P.iterations(plan)], ["0.1", "0.2", "1.1"])
        self.assertEqual({r.section for r in P.rows(plan) if r.phase == 0}, {1, 2})

    def test_fences_as_every_document_finds_them(self):
        indented = PLANS.replace("```\n| 9 |", " ```\n| 9 |").replace("| z |\n```", "| z |\n   ```")
        self.assertEqual(P.rows(indented), P.rows(PLANS))
        unclosed = PLANS.replace("### The iterations in this phase\n\n| # | iteration | `vadgr` | `vadgr-mobile` | `vadgr-computer-use` | how it ends |\n|---|---|---|---|---|---|\n| 1 | third",
                                 "```\n### The iterations in this phase\n\n| # | iteration | `vadgr` | `vadgr-mobile` | `vadgr-computer-use` | how it ends |\n|---|---|---|---|---|---|\n| 1 | third")
        self.assertEqual({r.phase for r in P.rows(unclosed)}, {0})

    def test_an_indented_line_and_a_deeper_heading_end_nothing_and_are_not_rows(self):
        plan = PLANS.replace("| 2 | second |", "  | 2 | second |").replace("| 1 | third |", "#### deeper\n| 1 | third |")
        got = P.rows(plan)
        self.assertNotIn("second", [r.cells[1] for r in got])
        self.assertNotIn("third", [r.cells[1] for r in got])

    def test_lines_are_split_at_line_feeds_only(self):
        plan = PLANS.replace("Not the table\n", "Not the table \x0c```\n")
        self.assertEqual(P.rows(plan), P.rows(PLANS))
        self.assertEqual(P.rows(PLANS.replace("\n", "\r\n")), P.rows(PLANS))

    def test_an_iteration_number_in_other_digits_is_no_iteration(self):
        plan = PLANS.replace("| 2 | second |", "| \u00b2 | second |").replace("## Phase 1: Second", "## Phase \u0661: Second")
        self.assertEqual([i.name for i in P.iterations(plan)], ["0.1"])

    def test_a_long_iteration_number_is_no_iteration(self):
        long = "9" * 4301
        plan = PLANS.replace("| 2 | second |", f"| {long} | second |")
        self.assertEqual([i.name for i in P.iterations(plan)], ["0.1", "1.1"])

    def test_the_gates_read_the_plan_with_the_same_objects(self):
        self.assertIs(M.iterations, P.iterations)
        self.assertIs(M.Iteration, P.Iteration)
        self.assertIs(M.RULING, P.RULING)


class PatchNameTests(unittest.TestCase):
    def test_the_repository_and_the_version_that_it_ships(self):
        for item, want in (("patch-vadgr-0.4.13", ("vadgr", "0.4.13")), ("patch-vadgr-computer-use-10.20.30", ("vadgr-computer-use", "10.20.30")),
                           ("patch-vadgr-mobile-0.0.1", ("vadgr-mobile", "0.0.1")), ("patch-v2-1.2.3", ("v2", "1.2.3"))):
            self.assertEqual(P.patch_named(item), want)

    def test_every_other_id_names_none(self):
        for item in ("patch-1.2.3", "patch-vadgr-1.2", "patch-vadgr-1.2.0", "patch-vadgr-01.2.3", "patch-vadgr-1.02.3", "patch-vadgr-1.2.03",
                     "patch-vadgr-1.2.3\n", "patch-vadgr-1.2.\u0663", "patch-vadgr-1.2.3-rc1", "patch--1.2.3", "vadgr-1.2.3", "patch-a/b-1.2.3",
                     "patch-vadgr-1.2." + "9" * 19, "", "design"):
            self.assertIsNone(P.patch_named(item), item)


class NextPatchTests(unittest.TestCase):
    def test_the_highest_by_number_with_its_third_digit_one_higher(self):
        self.assertEqual(P.next_patch(["v0.9.9", "v0.10.2", "v0.10.1"]), "0.10.3")
        self.assertEqual(P.next_patch(["v0.4.9"]), "0.4.10")

    def test_a_tag_of_another_form_is_none(self):
        self.assertEqual(P.next_patch(["v0.4.1", "v0.9.0-rc1", "0.9.0", "v01.0.0", "v1.0", "nightly", None, "v9.9." + "9" * 5000]), "0.4.2")

    def test_no_tag_gives_none(self):
        for tags in ([], ["nightly"]):
            self.assertIsNone(P.next_patch(tags))


class PatchedTests(unittest.TestCase):
    ORDER = [P.Iteration(4, 1, {"vadgr": ("0.6.0", "0.6.2")}), P.Iteration(4, 2, {"vadgr": ("0.7.0",), "vadgr-mobile": ("0.6.3",)}),
             P.Iteration(5, 1, {"vadgr": ("0.6.9", "0.10.0")})]

    def test_the_highest_version_below_it_on_its_line(self):
        for version, want in (("0.7.1", ("4.2", "0.7.0")), ("0.6.3", ("4.1", "0.6.2")), ("0.6.2", ("4.1", "0.6.0")), ("0.6.10", ("5.1", "0.6.9"))):
            it, below = P.patched(self.ORDER, "vadgr", version)
            self.assertEqual((it.name, below), want, version)

    def test_over_a_patch_that_no_row_names(self):
        self.assertEqual(P.patched(self.ORDER, "vadgr", "0.7.5")[1], "0.7.0")

    def test_none_for_a_line_that_no_row_has(self):
        for name, version in (("vadgr", "0.8.1"), ("vadgr", "1.6.1"), ("vadgr", "0.10.0"), ("vadgr-computer-use", "0.6.1"), ("vadgr-mobile", "0.6.3")):
            self.assertIsNone(P.patched(self.ORDER, name, version), (name, version))


if __name__ == "__main__":
    unittest.main()
