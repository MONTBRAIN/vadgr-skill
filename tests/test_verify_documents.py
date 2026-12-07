import unittest

from verify.documents import Unreadable, cells, fenced, kept, lines, part, tables, text


class TextTests(unittest.TestCase):
    def test_utf8_with_carriage_returns_dropped_before_line_feeds(self):
        self.assertEqual(text(b"a\r\nb\rc\n"), "a\nb\rc\n")

    def test_a_byte_order_mark_and_text_that_is_not_utf8_are_unreadable(self):
        with self.assertRaises(Unreadable):
            text(b"\xef\xbb\xbfa\n")
        with self.assertRaises(Unreadable) as raised:
            text(b"a\xff\n")
        self.assertIn("UTF-8", str(raised.exception))

    def test_a_final_line_feed_adds_no_empty_line(self):
        self.assertEqual(lines("a\nb\n"), ["a", "b"])
        self.assertEqual(lines("a\nb"), ["a", "b"])
        self.assertEqual(lines("a\n\n"), ["a", ""])
        self.assertEqual(lines(""), [])


class FenceTests(unittest.TestCase):
    def test_a_fence_opens_after_at_most_three_spaces_and_the_next_closes_it(self):
        self.assertEqual(fenced(["a", "```py", "x", "   ```", "b"]), [False, True, True, True, False])
        self.assertEqual(fenced(["    ```", "a"]), [False, False])

    def test_a_fence_that_does_not_close_is_unreadable(self):
        with self.assertRaises(Unreadable):
            fenced(["```", "a"])


class TableTests(unittest.TestCase):
    def read(self, *rows):
        every = list(rows)
        return tables(every, fenced(every))

    def test_a_table_needs_a_delimiter_row_second(self):
        self.assertEqual(self.read("| a | b |", "| x | y |"), [])
        got = self.read("text", "| a | b |", "|---|:-:|", "| x | y |", "| z |", "after")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].start, 1)
        self.assertEqual(got[0].header, ["a", "b"])
        self.assertEqual(got[0].rows, [(3, ["x", "y"]), (4, ["z", ""])])

    def test_a_row_is_split_at_each_bar_no_backslash_precedes(self):
        self.assertEqual(cells(r"| a \| b | c |"), [r"a \| b", "c"])
        self.assertEqual(cells("  |a|b"), ["a", "b"])

    def test_a_fenced_line_neither_starts_nor_continues_a_table(self):
        self.assertEqual(self.read("```", "| a |", "|---|", "| x |", "```"), [])
        got = self.read("| a |", "|---|", "| x |", "```", "| y |", "```")
        self.assertEqual(got[0].rows, [(2, ["x"])])


class KeptTests(unittest.TestCase):
    def test_lines_added_anywhere_lose_nothing(self):
        self.assertIsNone(kept(["a", "b", "c"], ["new", "a", "b", "more", "c", "end"]))
        self.assertIsNone(kept(["a", "b"], ["<!--", "a", "b", "-->"]))

    def test_a_changed_removed_or_moved_line_is_the_first_not_kept(self):
        self.assertEqual(kept(["a", "b", "c"], ["a", "B", "c"]), 1)
        self.assertEqual(kept(["a", "", "c"], ["a", "c"]), 1)
        self.assertEqual(kept(["a", "b", "c"], ["a", "c", "b"]), 2)
        self.assertEqual(kept(["a"], []), 0)
        self.assertIsNone(kept([], ["a"]))


class PartTests(unittest.TestCase):
    TEXT = "# Part 1\nplan\n# Part 2: the decision register\nD-1 x\n## sub\nD-2 y\n# Part 3\nz\n"

    def test_the_part_runs_from_its_heading_to_the_next_top_heading(self):
        self.assertEqual(part(self.TEXT, "# Part 2: the decision register"),
                         (3, ["# Part 2: the decision register", "D-1 x", "## sub", "D-2 y"]))
        self.assertEqual(part("x\n# H\na\n", "# H"), (2, ["# H", "a"]))

    def test_no_heading_means_the_whole_file(self):
        self.assertEqual(part("a\nb\n", None), (1, ["a", "b"]))

    def test_a_heading_missing_or_twice_is_unreadable(self):
        with self.assertRaises(Unreadable):
            part(self.TEXT, "# Part 9")
        with self.assertRaises(Unreadable):
            part("# H\n# H\n", "# H")


if __name__ == "__main__":
    unittest.main()
