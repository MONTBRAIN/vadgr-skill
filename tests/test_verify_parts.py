import time
import unittest

from tests import support  # noqa: F401  puts the skill on the path

from verify.parts import PLATFORMS, Unreadable, parse
from verify.runbooks import read

BOOK = """# 0.9.9 - a probe: e2e runbook

## Coverage

| Part | Axes | Cells |
|---|---|---:|
| A: the install | 4 OS | 2 |

## Part A: the install

Some prose.

| # | Precondition | Goal | Expected | Status |
|---|---|---|---|---|
| A1 | fresh | install it | it is there | pass |
| **AW2** | A1 | start it | it runs | not run |

Measured:

| port | run |
|---|---|
| 8347 | x |

## Part CU: computer use

| cell | exact action | expected result |
|---|---|---|
| CU-L1 | use it | it works |

### More of it

| cell | exact action | expected result |
|---|---|---|
| CU-L2a | use `a \\| b` | it works |

## Evidence

| # | file |
|---|---|
| Z9 | not a cell, because this is no part |

## Per-OS results

Legend: pass / Not-Needed.

| Part | WSL | native Linux | Windows native | macOS | notes |
|---|---|---|---|---|---|
| automated gate | pass | pass | pass | pass | |
| A: the install | pass | not run | pass: Not-Needed is not said here | | |
| Part CU: computer use | Not-Needed: it has no window | **Not-Needed**: shared code | not-needed: the same | not run | |
| **Overall** | x | x | x | x | |

## Later
"""


class PartTests(unittest.TestCase):
    def test_the_parts_and_their_cells(self):
        self.assertEqual(parse(BOOK).parts(), {"A": ["A1", "AW2"], "CU": ["CU-L1", "CU-L2a"]})

    def test_a_part_with_no_cell(self):
        with self.assertRaisesRegex(Unreadable, "Part B"):
            parse(BOOK.replace("## Evidence", "## Part B: nothing\n\nIt says so.\n\n## Evidence"))

    def test_a_row_of_nothing_is_no_crash(self):
        for line in ("| # | Precondition", "| A1 "):
            at = BOOK.index(line)
            with self.assertRaises(Unreadable, msg=line):
                parse(BOOK[:at] + "|" + BOOK[BOOK.index("\n", at):])

    def test_a_part_twice_and_a_cell_twice(self):
        for old, new in (("## Part CU: computer use", "## Part A: again"), ("| CU-L1 |", "| A1 |")):
            with self.assertRaises(Unreadable):
                parse(BOOK.replace(old, new))

    def test_no_part_at_all(self):
        with self.assertRaises(Unreadable):
            parse("# nothing\n\n## Per-OS results\n\n| Part | WSL |\n|---|---|\n| x | y |\n")

    def test_a_row_whose_first_column_is_no_id(self):
        for bad in ("| remaining matrix |", "|  |"):
            with self.assertRaises(Unreadable):
                parse(BOOK.replace("| A1 |", bad, 1))

    def test_a_row_with_another_number_of_columns(self):
        with self.assertRaises(Unreadable):
            parse(BOOK.replace("| A1 | fresh |", "| A1 | fresh | more |"))


class CostTests(unittest.TestCase):
    def test_many_cells_are_read_in_a_moment(self):
        start = time.monotonic()
        parse("## Part A: x\n\n| # | Expected |\n|---|---|\n" + "".join(f"| A{n} | x |\n" for n in range(30_000))
                    + "\n## Per-OS results\n\n| Part | Linux |\n|---|---|\n| A | not run |\n")
        self.assertLess(time.monotonic() - start, 3)


class OneTableReaderTests(unittest.TestCase):
    """What is a table of cells is the same to the gates of an item and to the comparison."""

    def test_each_header_of_a_table_of_cells(self):
        for title in ("#", "id", "ID", "cell", "Cell"):
            text = BOOK.replace("| # | Precondition |", f"| {title} | Precondition |")
            self.assertEqual(parse(text).parts()["A"], ["A1", "AW2"], title)
            self.assertEqual([c for c, _ in read(text).cells if c.startswith("A")], ["A1", "AW2"], title)

    def test_a_table_of_results_headed_cell_holds_no_cell(self):
        text = BOOK.replace("Measured:", "### Results\n\n| cell | macOS |\n|---|---|\n| A9 | pass |\n\n### More\n\nMeasured:")
        self.assertEqual(parse(text).parts(), parse(BOOK).parts())
        self.assertNotIn(("A9", 1), read(text).cells)
        self.assertEqual(read(text).matrix["cell", "A9", 1, "macOS"], "pass")

    def test_a_table_that_is_none_is_told_and_not_left_out(self):
        text = BOOK.replace("| CU-L2a |", "\n| CU-L2a |")
        with self.assertRaisesRegex(Unreadable, "line 35: a run of lines that start with . and make no table"):
            parse(text)

    def test_a_table_in_a_fence_or_behind_a_tab_holds_no_cell(self):
        table = BOOK[BOOK.index("| # | Pre"):BOOK.index("Measured:")].strip()
        for hidden in (f"```\n{table}\n```", table.replace("\n", "\n\t").replace("| #", "\t| #", 1)):
            with self.assertRaisesRegex(Unreadable, "Part A has no cell"):
                parse(BOOK.replace(table, hidden))

    def test_a_heading_in_a_fence_opens_no_part_and_ends_none(self):
        text = BOOK.replace("Some prose.", "```\n## Part Z: an example\n## Later\n```")
        self.assertEqual(parse(text), parse(BOOK))

    def test_the_definition_of_a_cell_stays_what_it_was(self):
        got = {c.id: c.definition[:12] for c in parse(BOOK.replace("\n", "\r\n")).cells}
        self.assertEqual(got, {c.id: c.definition[:12] for c in parse(BOOK).cells})
        self.assertEqual(got["A1"], "d1948a7f9f4d")


class MatrixTests(unittest.TestCase):
    def test_what_each_platform_owes(self):
        book = parse(BOOK)
        self.assertEqual(PLATFORMS, ("windows", "linux", "macos", "wsl"))
        self.assertEqual({p: book.owed(p) for p in PLATFORMS},
                         {"windows": ["A"], "linux": ["A"], "macos": ["A", "CU"], "wsl": ["A"]})
        self.assertEqual(book.excluded[("CU", "wsl")], "it has no window")

    def test_a_part_with_no_row_is_owed_by_all(self):
        book = parse("\n".join(line for line in BOOK.split("\n") if not line.startswith("| Part CU")))
        self.assertTrue(all("CU" in book.owed(p) for p in PLATFORMS))

    def test_a_platform_with_no_column_owes_all(self):
        self.assertEqual(parse(BOOK.replace("| native Linux |", "| native BSD |")).owed("linux"), ["A", "CU"])

    def test_a_not_needed_with_no_reason_is_an_error(self):
        for bad in ("Not-Needed", "Not-Needed:", "**Not-Needed** "):
            with self.assertRaises(Unreadable):
                parse(BOOK.replace("Not-Needed: it has no window", bad))

    def test_a_row_of_no_part_excludes_nothing(self):
        book = parse(BOOK.replace("| Part CU: computer use |", "| Part CX: computer use |"))
        self.assertTrue(all("CU" in book.owed(p) for p in PLATFORMS))
        self.assertEqual(parse(BOOK.replace("| **Overall** | x |", "| **Overall** | Not-Needed: none of it |")), parse(BOOK))

    def test_no_matrix(self):
        with self.assertRaises(Unreadable):
            parse(BOOK.replace("## Per-OS results", "## Results"))

    def test_a_platform_or_a_part_twice_in_it(self):
        for old, new in (("| macOS |", "| WSL |"), ("| **Overall** | x |", "| A | x |")):
            with self.assertRaises(Unreadable):
                parse(BOOK.replace(old, new))

    def test_a_platform_that_is_none(self):
        with self.assertRaises(KeyError):
            parse(BOOK).owed("bsd")


# The same runbook, with a column that says where each cell of Part A runs.
NAMED = BOOK.replace("| # | Precondition | Goal", "| # | Operating system and architecture | Goal").replace(
    "| A1 | fresh |", "| A1 | every supported host |").replace("| **AW2** | A1 |", "| **AW2** | WSL x64, then macOS |")


class CellPlatformTests(unittest.TestCase):
    def ids(self, text, platform):
        return [c.id for c in parse(text).cells_of(platform)]

    def test_a_cell_is_owed_by_the_platforms_that_its_row_names(self):
        self.assertEqual({p: self.ids(NAMED, p) for p in PLATFORMS},
                         {"windows": ["A1"], "linux": ["A1"], "macos": ["A1", "AW2", "CU-L1", "CU-L2a"], "wsl": ["A1", "AW2"]})

    def test_a_row_that_names_none_and_a_table_that_does_not_say_are_of_all(self):
        for platform in ("windows", "linux", "wsl"):
            self.assertEqual(self.ids(BOOK, platform), ["A1", "AW2"])
            self.assertEqual(self.ids(NAMED.replace("WSL x64, then macOS", "same matrix"), platform), ["A1", "AW2"])
        # Another column may name a platform and says nothing of where the cell runs.
        self.assertEqual(self.ids(BOOK.replace("| start it |", "| start it as on macOS |"), "windows"), ["A1", "AW2"])

    def test_a_word_that_is_not_known_gives_no_platform_away(self):
        for text in ("every host except WSL", "not Windows", "all but macOS", "Windows Subsystem for Linux", "win, linux", "Linux (not WSL)", "WSL2", ""):
            for platform in PLATFORMS[:2] + PLATFORMS[3:]:
                self.assertIn("AW2", self.ids(NAMED.replace("WSL x64, then macOS", text), platform), (text, platform))
        for text, want in (("native Linux x86_64, then aarch64; X11 and Wayland", {"linux"}), ("Windows 11 x64 and ARM64 where supported", {"windows"}),
                           ("both macOS architectures", {"macos"}), ("**Windows**, WSL", {"windows", "wsl"})):
            book = parse(NAMED.replace("WSL x64, then macOS", text))
            self.assertEqual({p for p in PLATFORMS if "AW2" in [c.id for c in book.cells_of(p)]}, want, text)

    def test_each_title_of_that_column(self):
        for title in ("platform", "Platforms", "OS", "operating system", "**Platform**"):
            self.assertEqual(self.ids(NAMED.replace("Operating system and architecture", title), "windows"), ["A1"], title)

    def test_a_part_with_no_cell_for_a_platform_is_not_owed_by_it(self):
        book = parse(NAMED.replace("every supported host", "macOS"))
        self.assertEqual({p: book.owed(p) for p in PLATFORMS}, {"windows": [], "linux": [], "macos": ["A", "CU"], "wsl": ["A"]})

    def test_a_part_that_every_platform_excludes_is_owed_by_none(self):
        row = next(line for line in BOOK.splitlines() if line.startswith("| Part CU"))
        none = "| Part CU |" + " Not-Needed: it is not built yet |" * (row.count("|") - 2)
        self.assertEqual({p: parse(BOOK.replace(row, none)).owed(p) for p in PLATFORMS}, {p: ["A"] for p in PLATFORMS})

    def test_a_cell_that_only_excluded_platforms_have_is_an_error(self):
        cu = BOOK.replace("| cell | exact action | expected result |\n|---|---|---|\n| CU-L1 | use it |", "| cell | platform | expected result |\n|---|---|---|\n| CU-L1 | {} |")
        self.assertEqual(self.ids(cu.format("macOS"), "macos"), ["A1", "AW2", "CU-L1", "CU-L2a"])
        with self.assertRaisesRegex(Unreadable, "CU-L1"):
            parse(cu.format("native Linux"))

    def test_the_column_is_part_of_the_definition(self):
        was, now = ({c.id: c.definition for c in parse(t).cells} for t in (NAMED, NAMED.replace("WSL x64, then macOS", "WSL x64")))
        self.assertEqual([i for i in was if was[i] != now[i]], ["AW2"])


class DefinitionTests(unittest.TestCase):
    def of(self, text) -> dict:
        return {c.id: c.definition for c in parse(text).cells}

    def test_a_result_does_not_change_it(self):
        self.assertEqual(self.of(BOOK), self.of(BOOK.replace("| it is there | pass |", "| it is there | fail: see F1 |")))
        self.assertEqual(self.of(BOOK), self.of(BOOK.replace("Measured:", "Measured twice:")))

    def test_every_other_column_does(self):
        for old in ("fresh", "install it", "it is there"):
            got, was = self.of(BOOK.replace(f"| {old} |", "| other |")), self.of(BOOK)
            self.assertEqual([i for i in was if got[i] != was[i]], ["A1"], old)

    def test_a_status_that_is_not_the_last_column(self):
        moved = BOOK.replace("| # | Precondition | Goal | Expected | Status |", "| # | Status | Goal | Expected | Precondition |")
        self.assertNotEqual(self.of(moved)["A1"], self.of(BOOK)["A1"])
        self.assertEqual(self.of(moved), self.of(moved.replace("| A1 | fresh |", "| A1 | done |")))


if __name__ == "__main__":
    unittest.main()
