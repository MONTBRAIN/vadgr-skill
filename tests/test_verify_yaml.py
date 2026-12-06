import unittest

from verify.workflow_yaml import Refused, load


class LoadTests(unittest.TestCase):
    """Each expected tree is what PyYAML's BaseLoader reads, with an empty value read as None."""

    def same(self, text, tree):
        self.assertEqual(load(text), tree)

    def test_block_mappings_nest(self):
        self.same("a: x\nb:\n  c: y\n  d:\n    e: z\n", {"a": "x", "b": {"c": "y", "d": {"e": "z"}}})

    def test_an_item_opens_a_mapping(self):
        self.same("steps:\n  - name: a\n    run: b\n  - uses: c\n", {"steps": [{"name": "a", "run": "b"}, {"uses": "c"}]})

    def test_a_sequence_may_sit_at_its_keys_column(self):
        self.same("k:\n- a\n- b\nn: x\n", {"k": ["a", "b"], "n": "x"})

    def test_an_item_alone_on_its_line_holds_the_deeper_block(self):
        self.same("s:\n  -\n    a: b\n", {"s": [{"a": "b"}]})

    def test_an_item_mapping_holds_a_nested_sequence(self):
        self.same("s:\n  - a: x\n    b:\n      - c\n", {"s": [{"a": "x", "b": ["c"]}]})

    def test_a_literal_keeps_its_breaks_and_ends_in_one(self):
        self.same("run: |\n  a\n  b\n", {"run": "a\nb\n"})

    def test_a_literal_with_a_dash_ends_in_none(self):
        self.same("run: |-\n  a\n\n  b\n\nx: y\n", {"run": "a\n\nb", "x": "y"})

    def test_a_literal_keeps_a_deeper_lines_spaces(self):
        self.same("run: |\n  a\n    b\n", {"run": "a\n  b\n"})

    def test_a_literal_keeps_a_leading_empty_line(self):
        self.same("r: |\n\n  a\n", {"r": "\na\n"})

    def test_a_literal_drops_its_trailing_empty_lines(self):
        self.same("r: |\n  a\n\n\n", {"r": "a\n"})

    def test_an_empty_literal_is_empty(self):
        self.same("r: |\nn: x\n", {"r": "", "n": "x"})

    def test_a_header_may_carry_a_comment(self):
        self.same("r: | # c\n  a\nn: 1\n", {"r": "a\n", "n": "1"})

    def test_a_literal_in_a_sequence(self):
        self.same("s:\n  - |\n    x\n", {"s": ["x\n"]})

    def test_a_literal_keeps_a_hash(self):
        self.same("run: |\n  echo a # b\n  # c\n", {"run": "echo a # b\n# c\n"})

    def test_folded_lines_join_with_a_space_and_an_empty_line_is_a_break(self):
        self.same("f: >\n  a\n  b\n\n  c\n", {"f": "a b\nc\n"})

    def test_two_empty_lines_fold_to_two_breaks(self):
        self.same("r: >\n  a\n\n\n  b\n", {"r": "a\n\nb\n"})

    def test_a_deeper_line_keeps_the_breaks_around_it(self):
        self.same("f: >-\n  a\n    b\n  c\n", {"f": "a\n  b\nc"})

    def test_an_empty_line_before_a_deeper_line_is_kept(self):
        self.same("f: >\n  a\n\n    b\n  c\n", {"f": "a\n\n  b\nc\n"})

    def test_a_folded_scalar_keeps_a_leading_empty_line(self):
        self.same("f: >-\n\n  a\n  b\n", {"f": "\na b"})

    def test_flow_sequences_of_plain_and_quoted_items(self):
        self.same("needs: [a, b]\ntags: [\"v*\", 'x']\n", {"needs": ["a", "b"], "tags": ["v*", "x"]})

    def test_empty_flow_collections(self):
        self.same("p: {}\ne: []\n", {"p": {}, "e": []})

    def test_comments_are_dropped(self):
        self.same("# top\na: x # c\n\n    # indented\nb: 'y # not' # c\nc: [d] # e\n", {"a": "x", "b": "y # not", "c": ["d"]})

    def test_double_quotes_read_their_escapes(self):
        self.same('a: "q\\"\\\\\\n\\t\\r\\u00e9\\/"\n', {"a": 'q"\\\n\t\r\u00e9/'})

    def test_single_quotes_read_two_quotes_as_one(self):
        self.same("b: 'it''s'\n", {"b": "it's"})

    def test_an_empty_value_is_none(self):
        self.same("a:\nb: x\n", {"a": None, "b": "x"})

    def test_crlf_reads_as_lf(self):
        self.same("a: x\r\nb:\r\n  - y\r\nr: |\r\n  z\r\n", {"a": "x", "b": ["y"], "r": "z\n"})

    def test_plain_scalars_keep_colons_hashes_and_apostrophes(self):
        self.same(
            "u: https://x.y/a#b\nr: ${{ github.run_id }}\nname: Don't panic\nt: a  b \n",
            {"u": "https://x.y/a#b", "r": "${{ github.run_id }}", "name": "Don't panic", "t": "a  b"},
        )

    def test_on_is_a_string_key(self):
        self.same("on:\n  push:\n", {"on": {"push": None}})

    def test_a_quoted_key(self):
        self.same("'a b': x\n\"c\": y\n", {"a b": "x", "c": "y"})

    def test_a_key_may_start_with_a_dash(self):
        self.same("-a: x\n", {"-a": "x"})


    def test_a_line_led_by_a_tab_is_deeper_when_folded(self):
        self.same("f: >\n  a\n  \tb\n  c\n", {"f": "a\n\tb\nc\n"})
        self.same("f: >-\n  a\n\n  \tb\n  c\n", {"f": "a\n\n\tb\nc"})
        self.same("r: |\n  a\n  \tb\n", {"r": "a\n\tb\n"})

    def test_an_item_mapping_starts_where_its_key_does(self):
        self.same("s:\n  -   a: x\n      b: y\n", {"s": [{"a": "x", "b": "y"}]})


class RefuseTests(unittest.TestCase):
    """Each refusal names its reason, so a test fails when a later check would refuse in its place."""

    def refused(self, text, line, says):
        with self.assertRaises(Refused) as caught:
            load(text)
        self.assertEqual(caught.exception.line, line, str(caught.exception))
        self.assertIn(says, caught.exception.reason)
        self.assertEqual(str(caught.exception), f"line {line}: {caught.exception.reason}")
        self.assertIsInstance(caught.exception, ValueError)

    def test_a_byte_order_mark(self):
        self.refused("\ufeffa: x\n", 1, "byte order mark")

    def test_a_lone_carriage_return(self):
        self.refused("a: x\ry\n", 1, "carriage return")

    def test_a_tab_in_the_indentation(self):
        self.refused("a:\n\tb: x\n", 2, "tab")

    def test_a_tab_after_a_value(self):
        self.refused("a: x\t# c\n", 1, "tab")

    def test_a_tab_inside_a_block_scalar_is_content(self):
        self.assertEqual(load("r: |\n  a\tb\n"), {"r": "a\tb\n"})

    def test_document_markers_and_directives(self):
        self.refused("---\na: x\n", 1, "document marker")
        self.refused("--- a: x\n", 1, "document marker")
        self.refused("a: x\n...\n", 2, "document marker")
        self.refused("%YAML 1.2\na: x\n", 1, "directive")

    def test_an_empty_document(self):
        self.refused("", 1, "empty document")
        self.refused("# only\n\n", 2, "empty document")

    def test_a_document_that_does_not_start_at_column_0(self):
        self.refused("  a: x\n", 1, "column 0")

    def test_a_document_that_is_not_a_mapping(self):
        self.refused("- a\n", 1, "must be a mapping")
        self.refused("a\n", 1, "neither a key nor an item")

    def test_a_deeper_line_which_refuses_a_plain_scalar_over_two_lines(self):
        self.refused("a: x\n  y\n", 2, "deeper")
        self.refused("a: x\n  b: y\n", 2, "deeper")
        self.refused("a:\n  - x\n    y\n", 3, "deeper")

    def test_a_column_no_open_node_has(self):
        self.refused("a:\n    b: x\n  c: y\n", 3, "deeper")

    def test_a_sequence_where_a_mapping_continues(self):
        self.refused("a: x\n- y\n", 2, "sequence item where")

    def test_a_key_in_a_sequence(self):
        self.refused("a:\n  - x\n  b: y\n", 3, "deeper")

    def test_a_duplicate_key(self):
        self.refused("a: x\nb: y\na: z\n", 3, "duplicate")
        self.refused("s:\n  - a: x\n    a: y\n", 3, "duplicate")

    def test_an_anchor_an_alias_and_a_tag(self):
        self.refused("a: &x y\n", 1, "anchor")
        self.refused("a: *x\n", 1, "alias")
        self.refused("a: !t y\n", 1, "tag")
        self.refused("a:\n  - &x y\n", 2, "anchor")
        self.refused("&x a: y\n", 1, "anchor")

    def test_a_complex_key_and_a_merge_key(self):
        self.refused("? a\n: b\n", 1, "complex key")
        self.refused("b: x\n<<: y\n", 2, "merge key")

    def test_a_key_starting_with_an_indicator(self):
        self.refused("@a: x\n", 1, "key starting")

    def test_a_flow_mapping(self):
        self.refused("a: {b: c}\n", 1, "flow mapping")
        self.refused("a:\n  - {b: c}\n", 2, "flow mapping")

    def test_a_flow_sequence_over_two_lines(self):
        self.refused("a: [b,\n  c]\n", 1, "close on its line")
        self.refused("a: [b\n", 1, "close on its line")

    def test_a_flow_sequence_holding_a_collection(self):
        self.refused("a: [[b]]\n", 1, "starting with")
        self.refused("a: [{b: c}]\n", 1, "starting with")
        self.refused("a: [x{y}]\n", 1, "collection")

    def test_an_empty_item_and_a_trailing_comma(self):
        self.refused("a: [b, , c]\n", 1, "empty item")
        self.refused("a: [,]\n", 1, "empty item")
        self.refused("a: [b,]\n", 1, "trailing comma")

    def test_text_after_a_flow_sequence_or_an_item(self):
        self.refused("a: [b] c\n", 1, "text after a closing")
        self.refused("a: ['b' c]\n", 1, "text after an item")

    def test_a_nested_sequence_on_one_line(self):
        self.refused("a:\n  - - x\n", 2, "nested sequence")
        self.refused("a:\n  - - b: c\n", 2, "nested sequence")

    def test_block_scalar_headers_beyond_the_subset(self):
        for header in ("|+", "|2", ">+", "|-2"):
            with self.subTest(header=header):
                self.refused(f"a: {header}\n  x\n", 1, "block scalar header")

    def test_a_leading_empty_line_deeper_than_the_content(self):
        self.refused("a: |\n      \n  x\n", 2, "leading empty line")

    def test_a_plain_scalar_holding_a_colon_and_space_or_ending_with_one(self):
        self.refused("a: b: c\n", 1, "may not hold")
        self.refused("a: b:\n", 1, "may not hold")

    def test_a_plain_scalar_starting_with_an_indicator(self):
        for first in "@`%,]}":
            with self.subTest(first=first):
                self.refused(f"k: x\na: {first}x\n", 2, "starting with")
        for first in "|>":
            with self.subTest(first=first):
                self.refused(f"k: x\na: {first}x\n", 2, "block scalar header")

    def test_the_null_spellings(self):
        for word in ("~", "null", "Null", "NULL"):
            with self.subTest(word=word):
                self.refused(f"a: {word}\n", 1, "null")
                self.refused(f"a: [{word}]\n", 1, "null")

    def test_an_unclosed_quote(self):
        self.refused("a: 'x\n", 1, "must close")
        self.refused('a: "x\n', 1, "must close")

    def test_an_unknown_escape(self):
        self.refused('a: "x\\q"\n', 1, "escape")
        self.refused('a: "x\\u12"\n', 1, "escape")

    def test_text_after_a_closing_quote(self):
        self.refused("a: 'x' y\n", 1, "text after a closing")
        self.refused("'a' b: x\n", 1, "text after a closing")

    def test_a_unicode_line_break_that_could_hide_a_key(self):
        for brk in ("\u0085", "\u2028", "\u2029"):
            with self.subTest(brk=hex(ord(brk))):
                self.refused(f"# c{brk}permissions: write-all\non: push\n", 1, "character")
                self.refused(f"on:\n  push:\n  # c{brk}  pull_request_target:\n", 3, "character")

    def test_a_character_outside_yamls_printable_set(self):
        for ch in ("\x00", "\x1b", "\x0c", "\x7f", "\ufffe", "\ufeff"):
            with self.subTest(ch=hex(ord(ch))):
                self.refused(f"a: x\nb: y{ch}\n", 2, "character")
        self.refused("r: |\n  a\x00\n", 2, "character")

    def test_printable_characters_beyond_ascii_are_read(self):
        self.assertEqual(load("a: caf\u00e9 \u4e2d \U0001f600\n"), {"a": "caf\u00e9 \u4e2d \U0001f600"})

    def test_a_surrogate_escape(self):
        self.refused('a: "\\ud800"\n', 1, "escape")
        self.refused('a: "\\udfff"\n', 1, "escape")

    def test_a_comment_inside_a_flow_sequence(self):
        self.refused("needs: [a #, b]\n", 1, "comment")

    def test_an_empty_key(self):
        self.refused(": x\n", 1, "empty key")

if __name__ == "__main__":
    unittest.main()
