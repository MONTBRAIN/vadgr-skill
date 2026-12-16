import time
import unittest

from tests.test_verify_parts import BOOK

from verify import parts
from verify.documents import Unreadable
from verify.parts import PLATFORMS as OWNERS
from verify.runbooks import PATH, adds_to, compare, complete, doubled, read

P = "E2E/1.2.3/e2e.md"

ROWS = """# Runbook

| id | action | Expected observable and oracle | machine oracle | WSL | macOS |
|---|---|---|---|---|---|
| A1 | run it | it prints ok. | the log says ok | pass | Not-Needed: no desktop |
| A2 | stop it | it stops. | exit 0 | not run | pass |

## Per-OS results

| Part | WSL | Linux |
|---|---|---|
| cells | pass | not run |
"""

BLOCK = """# Phone

**Cell 1 - The hub shows one card,
which says the machine is paired**

Precondition: a paired phone.

Expected: one card. It names the machine.
A second line of the same paragraph.

Machine: the device row exists.

```
GET /api/devices -> 200
```

Cleanup: unpair.

**Result:** pass.

**Cell 2 - Neither row shows a number**

Expected after step 2: no digit.

## Results

| platform | Android |
|---|---|
| cell 1 | pass |
"""

HEADINGS = """# Runbook

### T01: the first

**Expected result:** it works.

**Verdict from the JSON:**

```
{"ok": true}
```

**Evidence boundary:** the log.

### F1: a finding

It broke once.

### T02: the second

**Expected result:** it works too.

## Results

| part | Linux |
|---|---|
| all | pass |
"""


def cells_of(text):
    return read(text).cells


class CellTests(unittest.TestCase):
    def test_a_row_by_hash_and_by_id_with_each_kind(self):
        got = cells_of(ROWS)
        self.assertEqual(got[("A1", 1)], {"expected": "it prints ok.", "oracle": "the log says ok"})
        hashed = cells_of(ROWS.replace("| id |", "| # |"))
        self.assertEqual(set(hashed), {("A1", 1), ("A2", 1)})
        self.assertEqual(set(cells_of(ROWS.replace("| id |", "| ID |"))), {("A1", 1), ("A2", 1)})

    def test_each_header_variant_has_its_kind_and_two_columns_of_one_kind_join(self):
        for header in ("Expected", "expected", "Expected boundary", "Expected observable and independent oracle",
                       "expected observable and machine oracle"):
            with self.subTest(header=header):
                text = f"| # | {header} |\n|---|---|\n| 1 | x |\n"
                self.assertEqual(cells_of(text)[("1", 1)]["expected"], "x")
        text = "| # | Expected | expected after | Verdict | oracle |\n|---|---|---|---|---|\n| 1 | a | b | c | d |\n"
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "a b", "oracle": "c d"})

    def test_the_rows_of_a_table_with_no_kind_column_are_record_cells(self):
        text = "| id | endpoint | response, as returned |\n|---|---|---|\n| H01 | GET /x | 200 |\n"
        self.assertEqual(cells_of(text), {("H01", 1): {}})

    def test_a_block_with_expected_and_machine_and_a_title_over_two_lines(self):
        got = cells_of(BLOCK)
        self.assertEqual(got[("1", 1)]["expected"], "Expected: one card. It names the machine. A second line of the same paragraph.")
        self.assertEqual(got[("1", 1)]["oracle"], "Machine: the device row exists. ``` GET /api/devices -> 200 ```")
        self.assertEqual(got[("2", 1)], {"expected": "Expected after step 2: no digit."})

    def test_a_heading_with_expected_result_and_verdict_and_a_finding_heading_that_is_none(self):
        got = cells_of(HEADINGS)
        self.assertEqual(set(got), {("T01", 1), ("T02", 1)})
        self.assertEqual(got[("T01", 1)], {"expected": "**Expected result:** it works.",
                                           "oracle": '**Verdict from the JSON:** ``` {"ok": true} ```'})

    def test_bold_text_that_starts_cell_is_no_block(self):
        self.assertEqual(cells_of("**Cell 13 is the one that proves the cap**\n\nExpected: x.\n"), {})

    def test_an_id_twice_is_numbered_1_and_2_across_two_forms(self):
        text = "**Cell P1 - a block**\n\nExpected: one.\n\n## Table\n\n| id | Expected |\n|---|---|\n| P1 | two |\n"
        got = cells_of(text)
        self.assertEqual(got[("P1", 1)], {"expected": "Expected: one."})
        self.assertEqual(got[("P1", 2)], {"expected": "two"})

    def test_a_table_inside_a_fence_is_not_read_and_a_fence_that_does_not_close_is_refused(self):
        self.assertEqual(cells_of("```\n| id | Expected |\n|---|---|\n| 1 | x |\n```\n"), {})
        with self.assertRaises(Unreadable):
            read("```\n| id | Expected |\n")

    def test_an_escaped_bar_stays_in_its_cell(self):
        self.assertEqual(cells_of("| id | Expected |\n|---|---|\n| 1 | a \\| b |\n")[("1", 1)], {"expected": "a \\| b"})

    def test_a_kind_runs_to_the_next_label(self):
        text = ("**Cell 1 - x**\n\nExpected: one.\n\nWhy it would fail.\n\n```\nExpected: not a label\n```\n\n"
                "Cleanup: undo.\n\nMore cleanup text.\n\n**Result:** pass.\n")
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "Expected: one. Why it would fail. ``` Expected: not a label ```"})

    def test_a_label_of_seven_words_is_no_label(self):
        text = "**Cell 1 - x**\n\nExpected: one.\n\nThen judge the screen which is the part: here.\n"
        self.assertEqual(cells_of(text)[("1", 1)]["expected"],
                         "Expected: one. Then judge the screen which is the part: here.")
        self.assertEqual(cells_of("**Cell 1 - x**\n\nExpected, in order: one.\n"), {("1", 1): {}})

    def test_where_a_block_and_a_heading_cell_end(self):
        text = "**Cell 1 - x**\n\nExpected: one.\n\n| id | Expected |\n|---|---|\n| 2 | two |\n\nExpected: after.\n"
        got = cells_of(text)
        self.assertEqual(got[("1", 1)], {"expected": "Expected: one."})
        text = "### T1: a\n\nExpected: one.\n\n#### X9: deeper\n\nExpected: its own.\n"
        self.assertEqual(cells_of(text), {("T1", 1): {"expected": "Expected: one."}, ("X9", 1): {"expected": "Expected: its own."}})
        text = "### T1: a\n\nExpected: one.\n\n#### X9: no paragraph\n\nplain\n\n### T2: b\n\nExpected: two.\n"
        self.assertEqual(cells_of(text), {("T1", 1): {"expected": "Expected: one."}, ("T2", 1): {"expected": "Expected: two."}})
        text = "**Cell 1 - x**\n\nExpected: one.\n\n**Cell 2 - y**\n\nExpected: two.\n"
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "Expected: one."})

    def test_an_expected_paragraph_after_an_id_table_inside_a_block_is_a_sign(self):
        text = ("**Cell 1 - x**\n\nExpected: one.\n\n| id | Expected | WSL |\n|---|---|---|\n| 2 | two | pass |\n\n"
                "Expected: after.\n")
        self.assertIn("line 9: an expected or oracle paragraph outside every cell", complete(read(text), text))

    def test_a_heading_ends_the_paragraph_before_it(self):
        text = "| id | Expected | WSL |\n|---|---|---|\n| 1 | x | pass |\n\n## Notes\nExpected: under a heading.\n"
        self.assertIn("line 6: an expected or oracle paragraph outside every cell", complete(read(text), text))
        text = "### T1: a\nExpected: right under the heading.\n"
        self.assertEqual(cells_of(text), {("T1", 1): {"expected": "Expected: right under the heading."}})

    def test_a_heading_without_a_digit_in_its_id_is_no_cell_and_no_start(self):
        self.assertEqual(cells_of("### Scope: what this runs\n\nExpected: no cell.\n"), {})
        text = "### T1: a\n\nExpected: one.\n\n#### Scope: more\n\nstill one.\n"
        self.assertEqual(cells_of(text)[("T1", 1)], {"expected": "Expected: one. #### Scope: more still one."})

    def test_a_heading_cell_runs_over_deeper_headings_that_start_no_cell(self):
        text = "### T1: a\n\nExpected: one.\n\n#### Notes\n\nmore text.\n\n### T2: b\n\nExpected: two.\n"
        self.assertEqual(cells_of(text)[("T1", 1)], {"expected": "Expected: one. #### Notes more text."})

    def test_a_heading_or_a_block_inside_a_fence_is_neither_a_cell_nor_an_end(self):
        text = "### T1: a\n\nExpected: one.\n\n```\n## inside\n**Cell 9 - inside**\n```\n\nstill one.\n"
        self.assertEqual(cells_of(text), {("T1", 1): {"expected": "Expected: one. ``` ## inside **Cell 9 - inside** ``` still one."}})
        self.assertEqual(complete(read(text), text), ["it has no required platform entry"])

    def test_a_label_of_exactly_six_words_and_one_of_seven(self):
        six = "**Cell 1 - x**\n\nExpected: one.\n\nThen judge it which is: here.\n"
        self.assertEqual(cells_of(six)[("1", 1)], {"expected": "Expected: one."})
        seven = "**Cell 1 - x**\n\nExpected: one.\n\nThen judge the screen which is it: here.\n"
        self.assertEqual(cells_of(seven)[("1", 1)], {"expected": "Expected: one. Then judge the screen which is it: here."})

    def test_a_bold_label_needs_its_closing_stars(self):
        text = "**Cell 1 - x**\n\nExpected: one.\n\n**Cleanup: not closed.\n"
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "Expected: one. **Cleanup: not closed."})
        text = "**Cell 1 - x**\n\nExpected: one.\n\n**Cleanup**: closed before.\n"
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "Expected: one."})

    def test_a_paragraph_that_opens_inside_a_fence_opens_no_label(self):
        text = "**Cell 1 - x**\n\nExpected: one.\n\n```\n\nCleanup: in a fence\n```\n"
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "Expected: one. ``` Cleanup: in a fence ```"})

    def test_another_label_outside_every_cell_is_no_sign(self):
        text = ROWS + "\nCleanup: nothing to undo.\n\n**Evidence boundary:** the log.\n"
        self.assertEqual(complete(read(text), text), [])

    def test_a_label_right_under_a_table_or_a_closing_fence_is_a_label(self):
        text = ROWS + "| x | y |\n|---|---|\n| 1 | 2 |\nExpected: right under a table.\n"
        self.assertTrue(any("an expected or oracle paragraph outside" in r for r in complete(read(text), text)))
        text = ROWS + "\n```\ncode\n```\nExpected: right under a fence.\n"
        self.assertTrue(any("an expected or oracle paragraph outside" in r for r in complete(read(text), text)))
        text = "**Cell 1 - x**\n\nExpected: one.\n\n```\ncode\n```\nCleanup: under a fence.\n"
        self.assertEqual(cells_of(text)[("1", 1)], {"expected": "Expected: one. ``` code ```"})

    def test_a_label_may_follow_spaces_but_not_a_tab(self):
        self.assertEqual(cells_of("**Cell 1 - x**\n\n   Expected: indented.\n")[("1", 1)], {"expected": "Expected: indented."})
        self.assertEqual(cells_of("**Cell 1 - x**\n\n\tExpected: tabbed.\n")[("1", 1)], {})

    def test_the_characters_of_an_id(self):
        self.assertEqual(set(cells_of("**Cell A.1_b-2 - x**\n\nExpected: one.\n")), {("A.1_b-2", 1)})
        self.assertEqual(set(cells_of("### T1.a_b-c: x\n\nExpected: one.\n")), {("T1.a_b-c", 1)})
        self.assertEqual(cells_of("### 1T: x\n\nExpected: one.\n"), {})

    def test_an_oracle_label_and_an_oracle_header(self):
        self.assertEqual(cells_of("**Cell 1 - x**\n\nExpected: one.\n\nOracle: the log.\n")[("1", 1)],
                         {"expected": "Expected: one.", "oracle": "Oracle: the log."})
        self.assertEqual(cells_of("| # | Expected | Oracle |\n|---|---|---|\n| 1 | a | b |\n")[("1", 1)],
                         {"expected": "a", "oracle": "b"})

    def test_a_heading_cell_ends_at_a_heading_of_its_level_with_no_id(self):
        text = "### T1: a\n\nExpected: x.\n\n### Notes\n\nmore\n"
        self.assertEqual(cells_of(text)[("T1", 1)], {"expected": "Expected: x."})

    def test_a_pipe_run_that_makes_no_table_is_one_sign(self):
        sign = "line 14: a run of lines that start with | and make no table"
        for tail in ("\n| A3 | cut off | it stops. |\n| A4 | and more | it stops. |\n",
                     "\n| id | Expected | WSL |\n|---|---|\n| B1 | x | pass |\n",
                     "\n  | A5 | indented and cut off | it stops. |\n"):
            text = ROWS + tail
            self.assertEqual([x for x in complete(read(text), text) if "make no table" in x], [sign], tail)
        for tail in ("\n```\n| a |\n```\n", "\n  | a |\n  |---|\n  | b |\n"):
            text = ROWS + tail
            self.assertEqual(complete(read(text), text), [], tail)
        text = "| first |\n\n" + ROWS + "\n| last |\n"
        self.assertEqual([x for x in complete(read(text), text) if "make no table" in x],
                         ["line 1: a run of lines that start with | and make no table",
                          "line 16: a run of lines that start with | and make no table"])

    def test_a_block_with_no_expected_paragraph_is_refused(self):
        text = "**Cell 1 - x**\n\nExpected, in order: one.\n\n## Results\n\n| a | WSL |\n|---|---|\n| b | pass |\n"
        self.assertIn("cell 1 (1) has no expected text", complete(read(text), text))

    def test_an_empty_header_in_a_results_section_is_no_table(self):
        text = "## Results\n\n|\n|---|\n| a |\n"
        self.assertEqual(read(text).matrix, {})
        self.assertEqual(compare(P, text, text), [])
        self.assertEqual(compare(P, ROWS, text)[0][0], "cell")

    def test_many_cells_read_in_a_moment(self):
        import time
        for text in ("".join(f"### T{i}: a\n\n**Expected result:** ok.\n\n" for i in range(8000)),
                     "".join(f"**Cell {i} - a**\n\nExpected: ok.\n\nExpected: out.\n\n## H{i}\n\n" for i in range(8000)),
                     "".join(f"## Results {i}\n\n| part | WSL |\n|---|---|\n| a | pass |\n\n" for i in range(8000))):
            start = time.monotonic()
            complete(read(text), text)
            self.assertLess(time.monotonic() - start, 3.0)


class DoubledTests(unittest.TestCase):
    """A second row with the id of a cell of the gates: nobody can say which of them is the old one."""

    TABLE = BOOK[BOOK.index("| # | Pre"):BOOK.index("Measured:")]

    def test_a_copy_of_the_old_row_elsewhere_is_told(self):
        weak = BOOK.replace("it is there", "anything at all")
        head = weak.replace("## Part A: the install", self.TABLE + "## Part A: the install")
        self.assertEqual(compare(P, BOOK, head), [])
        self.assertEqual(doubled(head), ["cell A1 is there 2 times", "cell AW2 is there 2 times"])

    def test_a_head_that_the_gates_cannot_read_hides_no_copy(self):
        weak = BOOK.replace("it is there", "anything at all")
        head = weak.replace("## Part A: the install", self.TABLE + "## Part A: the install") + "\n| a | b |\nno table\n"
        with self.assertRaises(parts.Unreadable):
            parts.parse(head)
        self.assertIn("cell A1 is there 2 times", doubled(head))

    def test_many_tables_are_read_in_a_moment(self):
        start = time.monotonic()
        read("| # | Expected |\n|---|---|\n| A1 | x |\n\n" * 10_000)
        self.assertLess(time.monotonic() - start, 3)

    def test_a_new_runbook_and_one_that_had_both(self):
        twice = BOOK.replace("## Part A: the install", self.TABLE + "## Part A: the install")
        self.assertEqual(len(doubled(twice)), 2)
        # Twice on the base too: rows of one id can trade places, so the gates' row is not known either.
        self.assertEqual(len(doubled(twice + "\nmore\n")), 2)
        self.assertEqual(doubled(BOOK), [])

    def test_an_id_that_is_no_cell_of_the_gates_may_repeat(self):
        self.assertEqual(doubled(BOOK + "\n| # | file |\n|---|---|\n| Z9 | again |\n"), [])


class KeysTests(unittest.TestCase):
    BASE = ("# 1.0.0\n\n## Part A: it runs\n\n| {first} | action | Expected | WSL |\n|---|---|---|---|\n"
            "| A1 | run it | it prints ok. | pass |\n\n## Per-OS results\n\n| cell | WSL | Linux |\n|---|---|---|\n"
            "| A1 | {wsl} | pass |\n\n| Part | WSL | Linux | Windows | macOS |\n|---|---|---|---|---|\n"
            "| A | pass | pass | pass | pass |\n")
    P = "E2E/1.0.0/e2e.md"

    def lost(self, first: str, wsl: str) -> list:
        base = self.BASE.format(first=first, wsl="pass")
        return [x for x in compare(self.P, base, self.BASE.format(first=first, wsl=wsl)) if x[0] == "matrix"]

    def test_a_table_of_cells_headed_cell_does_not_hide_the_results(self):
        for first in ("cell", "id"):
            with self.subTest(first=first):
                self.assertTrue(self.lost(first, "Not-Needed: nobody runs it there"))

    def test_not_needed_is_read_as_the_gates_read_it(self):
        for said in ("not-needed: nobody has it", "NOT-NEEDED: nobody has it", "\tNot-Needed: nobody has it",
                     "**Not-Needed:** nobody has it"):
            with self.subTest(said=said):
                self.assertTrue(self.lost("id", said))
        for said in ("`Not-Needed`: nobody has it", "*Not-Needed*: nobody has it"):
            with self.subTest(said=said):
                self.assertEqual(self.lost("id", said), [])


class AddsToTests(unittest.TestCase):
    def test_equal_texts_and_an_empty_base(self):
        self.assertTrue(adds_to("a b.", "a b."))
        self.assertTrue(adds_to("", "anything"))

    def test_a_sentence_appended(self):
        self.assertTrue(adds_to("It works.", "It works. It also logs."))
        self.assertTrue(adds_to("Does it work?", "Does it work? Yes."))
        self.assertTrue(adds_to("It works!", "It works! It logs."))
        self.assertFalse(adds_to("It works!", "It works!. It logs."))
        self.assertTrue(adds_to("it works", "it works. It logs."))

    def test_what_is_not_an_addition(self):
        for base, head in (("it works.", "it works.It logs."), ("it works", "it works and logs"),
                           ("appears once", "appears once or twice"), ("appears once", "never appears once"),
                           ("it works.", "it fails."), ("One. Two.", "One."), ("One. Two.", "Two. One."),
                           ("it works.", ""), ("it works.", "it works. ")):
            with self.subTest(base=base, head=head):
                self.assertFalse(adds_to(base, head))

    def test_spaces_and_line_breaks_alone_are_no_change(self):
        a = cells_of("**Cell 1 - x**\n\nExpected: one   two.\n")[("1", 1)]["expected"]
        b = cells_of("**Cell 1 - x**\n\nExpected: one\ntwo.\n")[("1", 1)]["expected"]
        self.assertTrue(adds_to(a, b))


class MatrixTests(unittest.TestCase):
    def test_a_results_table_headed_id_with_no_platform_column_gives_no_entry(self):
        text = "## Results\n\n| # | Expected | result |\n|---|---|---|\n| 1 | a | pass |\n"
        self.assertEqual(read(text).matrix, {})
        lost = compare(P, text, "## Results\n")
        self.assertIn(["cell", P, "1", 1], lost)
        self.assertEqual([x for x in lost if x[0] != "cell"], [])

    def test_a_results_section_to_the_next_heading_of_its_level(self):
        text = ("## Results\n\n| Part | WSL |\n|---|---|\n| a | pass |\n\n### deeper\n\n| Part | Linux |\n|---|---|\n"
                "| a | pass |\n\n## Next\n\n| Part | macOS |\n|---|---|\n| a | pass |\n")
        self.assertEqual(read(text).matrix, {("Part", "a", 1, "WSL"): "pass", ("Part", "a", 2, "Linux"): "pass"})

    def test_platforms_as_rows_and_columns_of_a_table_of_cells_and_of_record_cells(self):
        text = "## Per-OS results\n\n| platform | result |\n|---|---|\n| Android | pass |\n| iOS | planned 0.11.0 |\n"
        self.assertEqual(read(text).matrix, {("platform", "Android", 1, "result"): "pass",
                                             ("platform", "iOS", 1, "result"): "planned 0.11.0"})
        got = read(ROWS).matrix
        self.assertEqual(got[("id", "A1", 1, "WSL")], "pass")
        self.assertEqual(got[("id", "A2", 1, "macOS")], "pass")
        inside = "## Results\n\n| id | Expected | WSL |\n|---|---|---|\n| 1 | x | pass |\n"
        self.assertEqual(read(inside).matrix, {("id", "1", 1, "WSL"): "pass"})
        repeated = "## Results\n\n| part | WSL | WSL |\n|---|---|---|\n| a | pass | fail |\n"
        self.assertEqual(read(repeated).matrix, {("part", "a", 1, "WSL"): "pass", ("part", "a", 1, "WSL (2)"): "fail"})
        record = "| # | what | **Windows native** |\n|---|---|---|\n| 1 | x | pass |\n"
        for header in ("Native Windows", "native linux", "`iOS`", "Android", "Linux", "Windows", "WSL", "macOS"):
            text = f"| # | Expected | {header} |\n|---|---|---|\n| 1 | x | pass |\n"
            self.assertEqual(read(text).matrix, {("#", "1", 1, header): "pass"}, header)
        self.assertEqual(read(record).matrix, {("#", "1", 1, "**Windows native**"): "pass"})

    def test_a_value_from_not_run_to_pass_is_kept(self):
        self.assertEqual(compare(P, ROWS, ROWS.replace("| not run | pass |\n\n## Per", "| pass | pass |\n\n## Per")), [])

    def test_a_column_or_row_removed_and_an_entry_made_not_needed_are_lost(self):
        head = ROWS.replace("| Part | WSL | Linux |\n|---|---|---|\n| cells | pass | not run |",
                            "| Part | WSL |\n|---|---|\n| cells | pass |")
        self.assertEqual(compare(P, ROWS, head), [["matrix", P, "Part", "cells", 1, "Linux"]])
        head = ROWS.replace("| cells | pass | not run |", "| cells | pass | Not-Needed: no host |")
        self.assertEqual(compare(P, ROWS, head), [["matrix", P, "Part", "cells", 1, "Linux"]])
        head = ROWS.replace("| cells | pass | not run |\n", "")
        self.assertEqual(compare(P, ROWS, head), [["matrix", P, "Part", "cells", 1, "Linux"],
                                                  ["matrix", P, "Part", "cells", 1, "WSL"]])

    def test_a_cell_that_a_platform_owes_no_more_is_lost(self):
        # As the gates read it, whatever the change is: each of these passed the comparison of texts.
        # With the second header there is no expected text, and the runbook is compared by its lines.
        two = BOOK.replace("| cell | exact action | expected result |\n|---|---|---|\n| CU-L1 | use it |",
                           "| cell | Platform | expected result |\n|---|---|---|\n| CU-L1 | Windows, Linux, macOS, WSL |").replace("Not-Needed", "not run").replace("not-needed", "not run")
        for base in (two, two.replace("Expected", "Wanted").replace("expected result", "result")):
            for head, want in (
                    (base.replace("Windows, Linux, macOS, WSL", "macOS"), {("CU-L1", "windows"), ("CU-L1", "linux"), ("CU-L1", "wsl")}),
                    (base.replace("Windows, Linux, macOS, WSL", "every host except WSL"), set()),
                    (base.replace("| # | Precondition", "| row | Precondition"), None),
                    (base.replace("| A: the install | pass | not run |", "| A: the install | Not-Needed: x | not run |"), {("A1", "wsl"), ("AW2", "wsl")}),
                    (base.replace("Legend:", "| Part | WSL |\n|---|---|\n| A | Not-Needed: x |\n\nLegend:"), {("A1", "wsl"), ("AW2", "wsl")}),
                    (base + "\nmore prose\n", set()), (base, set())):
                self.assertEqual(head == base, (head, want) == (base, set()))            # each change is one
                lost = {(one[2], one[3]) for one in compare(P, base, head) if one[0] == "owed"}
                self.assertEqual(lost, want if want is not None else {(c, p) for c in ("A1", "AW2", "CU-L1", "CU-L2a") for p in OWNERS})
        self.assertEqual([one for one in compare(P, two, None) if one[:3] == ["owed", P, "A1"]], [["owed", P, "A1", p] for p in sorted(OWNERS)])
        self.assertEqual([one for one in compare(P, ROWS, two) if one[0] == "owed"], [])          # no gate could read that base

    def test_an_entry_not_needed_on_the_base_and_removed_is_no_loss(self):
        base = "| id | Expected | WSL | macOS |\n|---|---|---|---|\n| 1 | x | pass | Not-Needed: y |\n"
        self.assertEqual(compare(P, base, "| id | Expected | WSL |\n|---|---|---|\n| 1 | x | pass |\n"), [])


class TouchedRunbookTests(unittest.TestCase):
    def test_a_runbook_that_reads_in_full(self):
        for text in (ROWS, BLOCK, HEADINGS):
            self.assertEqual(complete(read(text), text), [])
        sweep = ROWS + "\n## Sweep\n\n| id | endpoint | response, as returned |\n|---|---|---|\n| H01 | GET /x | 200 |\n"
        self.assertEqual(complete(read(sweep), sweep), [])

    def test_each_fault_is_a_reason(self):
        cases = {
            "": "it holds no cell with expected text",
            "| id | what |\n|---|---|\n| 1 | x |\n\n## Results\n\n| a | WSL |\n|---|---|\n| b | pass |\n":
                "it holds no cell with expected text",
            "| id | Expected | Verdict | WSL |\n|---|---|---|---|\n| 1 | x | y | pass |\n| 2 |  | y | pass |\n":
                "cell 2 (1) has no expected text",
            "| id | Verdict | WSL |\n|---|---|---|\n| 1 | y | pass |\n": "cell 1 (1) has no expected text",
            "| id | Expected |\n|---|---|\n| 1 | x |\n": "it has no required platform entry",
            ROWS + "\n| item | Expected |\n|---|---|\n| a | b |\n": "line 14: a table of item holds an expected",
            ROWS + "\nExpected: a paragraph outside every cell.\n": "line 14: an expected or oracle paragraph outside",
            ROWS + "\n**Cell 3: x**\n": "line 14: a line that starts **Cell and is not the start of a cell",
        }
        for text, why in cases.items():
            with self.subTest(why=why):
                self.assertTrue(any(r.startswith(why) for r in complete(read(text), text)), complete(read(text), text))

    def test_a_not_needed_entry_is_not_required_as_the_gates_read_it(self):
        # The gates' reading: the shown text, bold removed, in any case, after any white space.
        for value in ("**Not-Needed**: y", "  Not-Needed: y", "\tNot-Needed: y", "not-needed: y"):
            text = f"| id | Expected | WSL |\n|---|---|---|\n| 1 | x | {value} |\n"
            self.assertIn("it has no required platform entry", complete(read(text), text), value)
        for value in ("`Not-Needed: y`", "*Not-Needed*: y"):
            text = f"| id | Expected | WSL |\n|---|---|---|\n| 1 | x | {value} |\n"
            self.assertNotIn("it has no required platform entry", complete(read(text), text), value)


class RunbookTests(unittest.TestCase):
    def test_the_path_of_a_runbook(self):
        for path in ("E2E/0.4.10/e2e.md", "E2E/1.2.3/e2e.md"):
            self.assertTrue(PATH.fullmatch(path), path)
        for path in ("E2E/TEMPLATE.md", "E2E/1.2/e2e.md", "E2E/1.2.3/run.py", "x/E2E/1.2.3/e2e.md", "E2E/1.2.3/E2E.md"):
            self.assertFalse(PATH.fullmatch(path), path)

    def test_a_cell_removed_a_record_cell_removed_and_an_oracle_reworded_are_lost(self):
        self.assertEqual(compare(P, ROWS, ROWS.replace("| A2 | stop it | it stops. | exit 0 | not run | pass |\n", "")),
                         [["cell", P, "A2", 1], ["cell", P, "A2", 1, "expected"], ["cell", P, "A2", 1, "oracle"],
                          ["matrix", P, "id", "A2", 1, "WSL"], ["matrix", P, "id", "A2", 1, "macOS"]])
        self.assertEqual(compare(P, ROWS, ROWS.replace("the log says ok", "the log says fine")),
                         [["cell", P, "A1", 1, "oracle"]])
        sweep = ROWS + "\n## Sweep\n\n| id | endpoint | response, as returned |\n|---|---|---|\n| H01 | GET /x | 200 |\n"
        self.assertEqual(compare(P, sweep, sweep.replace("| H01 | GET /x | 200 |\n", "")), [["cell", P, "H01", 1]])
        self.assertEqual(compare(P, sweep, sweep.replace("| 200 |", "| 404 |")), [])

    def test_an_expected_column_renamed_away_loses_each_rows_expected_text(self):
        head = ROWS.replace("Expected observable and oracle", "observable")
        self.assertEqual(compare(P, ROWS, head), [["cell", P, "A1", 1, "expected"], ["cell", P, "A2", 1, "expected"]])

    def test_a_file_deleted_loses_everything_and_a_new_runbook_or_cell_loses_nothing(self):
        lost = compare(P, ROWS, None)
        self.assertIn(["cell", P, "A1", 1], lost)
        self.assertIn(["matrix", P, "Part", "cells", 1, "WSL"], lost)
        self.assertEqual(compare(P, None, ROWS), [])
        self.assertEqual(compare(P, None, None), [])
        self.assertEqual(compare(P, "", None), [])
        head = ROWS.replace("| A2 |", "| A3 | new | it is new. | x | pass | pass |\n| A2 |")
        self.assertEqual(compare(P, ROWS, head), [])

    def test_a_sentence_added_to_an_expectation_loses_nothing(self):
        self.assertEqual(compare(P, ROWS, ROWS.replace("it prints ok.", "it prints ok. It exits 0.")), [])

    def test_a_base_with_no_cell_with_expected_text_is_compared_by_lines(self):
        base = "# Old\n\nline one\nline two\n"
        self.assertEqual(compare(P, base, "# Old\n\nline one\nadded\nline two\n"), [])
        self.assertEqual(compare(P, base, "# Old\n\nline one\nline 2\n"), [["line", P, 4, "line two"]])
        self.assertEqual(compare(P, base, None), [["line", P, 1, "# Old"]])
        record = "| id | what |\n|---|---|\n| 1 | x |\n| 2 | y |\n"
        self.assertEqual(compare(P, record, "| id | what |\n|---|---|\n| 1 | x |\n"), [["line", P, 4, "| 2 | y |"]])


if __name__ == "__main__":
    unittest.main()
