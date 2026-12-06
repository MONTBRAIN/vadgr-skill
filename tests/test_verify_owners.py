import unittest

from verify.owners import Owners, matches

# Where git and GitHub agree: each case was read from git's own engine, `git -c core.ignorecase=false
# check-ignore --no-index`, with the pattern as the only line of a .gitignore and the path a file.
MATCH = [
    ("*", "a.py", True), ("*", "x/y/a.py", True),
    ("*.py", "a.py", True), ("*.py", "x/y/a.py", True), ("*.py", "a.pyc", False),
    ("/a.py", "a.py", True), ("/a.py", "x/a.py", False),
    ("a.py", "x/a.py", True),
    ("verify/", "verify/x.py", True), ("verify/", "verify/sub/x.py", True), ("verify/", "x/verify/y.py", True),
    ("verify/", "verify", False),
    ("/verify/", "verify/x.py", True), ("/verify/", "x/verify/y.py", False),
    ("verify", "verify/x.py", True), ("verify", "verify", True), ("verify", "x/verify", True),
    ("/verify", "verify/x.py", True), ("/verify", "verifyx/a.py", False),
    ("docs/*", "docs/a.md", True),
    ("x/*.py", "x/a.py", True), ("x/*.py", "x/b/a.py", False), ("x/*.py", "y/x/a.py", False),
    ("?.py", "a.py", True), ("?.py", "ab.py", False), ("?.py", "x/a.py", True),
    ("**/logs", "logs/a", True), ("**/logs", "x/y/logs/a", True), ("**/logs", "x/logs", True),
    ("logs/**", "logs/a", True), ("logs/**", "logs/a/b", True), ("logs/**", "x/logs/a", False),
    ("a/**/b", "a/b", True), ("a/**/b", "a/x/b", True), ("a/**/b", "a/x/y/b", True), ("a/**/b", "a/x/y/b/c.py", True),
    ("/**", "a/b.py", True),
    ("**", "a/b.py", True),
    ("Verify/", "verify/x.py", False),
    ("a/b", "a/b/c.py", True), ("a/b", "x/a/b", False),
    ("a*/x", "abc/x", True), ("a*/x", "abc/d/x", False),
    ("x/", "x", False),
    (".github/", ".github/workflows/ci.yml", True),
    ("/.github/workflows/", ".github/workflows/ci.yml", True),
    ("*/", "b.py", False), ("a/*/", "a/b.py", False), ("a/**", "a", False),
]

# Where GitHub covers less than git: a wildcard in the last segment matches the path itself, never the
# files under a folder it matches. GitHub's example file states the first; git matches each of these.
NARROWER = [
    ("docs/*", "docs/build-app/troubleshooting.md"), ("*.py", "dir.py/x.txt"), ("a*", "abc/x"),
    ("*/", "a/b.py"), ("a/*/", "a/b/c.py"), ("**/", "a/b.py"), ("/*", "a/b.py"), ("x/?", "x/y/z"),
]

# The outcomes GitHub's example code owners file states for its own patterns.
GITHUB = [
    ("docs/*", "docs/getting-started.md", True), ("docs/*", "docs/build-app/troubleshooting.md", False),
    ("/build/logs/", "build/logs/a.log", True), ("/build/logs/", "build/logs/x/a.log", True),
    ("/build/logs/", "x/build/logs/a.log", False),
    ("apps/", "apps/a.js", True), ("apps/", "x/y/apps/a.js", True),
    ("/docs/", "docs/a.md", True), ("/docs/", "docs/x/a.md", True), ("/docs/", "x/docs/a.md", False),
    ("**/logs", "build/logs/a", True), ("**/logs", "scripts/logs/a", True),
    ("**/logs", "deeply/nested/logs/a", True), ("*.js", "a/b/c.js", True), ("*.txt", "a.txt", True),
]


class MatchTests(unittest.TestCase):
    def test_each_form_as_git_reads_it(self):
        for pattern, path, want in MATCH:
            with self.subTest(pattern=pattern, path=path):
                self.assertIs(matches(pattern, path), want)

    def test_a_wildcard_in_the_last_segment_covers_the_path_itself_only(self):
        for pattern, path in NARROWER:
            with self.subTest(pattern=pattern, path=path):
                self.assertFalse(matches(pattern, path))

    def test_githubs_example_outcomes(self):
        for pattern, path, want in GITHUB:
            with self.subTest(pattern=pattern, path=path):
                self.assertIs(matches(pattern, path), want)
        found = owners("/apps/ @octocat\n/apps/github @doctocat\n")
        self.assertEqual(found.of("apps/github"), frozenset({"@doctocat"}))
        self.assertEqual(found.of("apps/github/x.rb"), frozenset({"@doctocat"}))
        self.assertEqual(found.of("apps/other.rb"), frozenset({"@octocat"}))
        found = owners("/apps/ @octocat\n/apps/github\n")
        self.assertEqual(found.of("apps/github/x.rb"), frozenset())


def owners(text, where=".github/CODEOWNERS", **more):
    return Owners.read({where: text.encode("utf-8"), **{k: v.encode("utf-8") for k, v in more.items()}})


class OwnersTests(unittest.TestCase):
    def test_the_three_places_in_githubs_order(self):
        found = owners("* @a\n", where="docs/CODEOWNERS", CODEOWNERS="* @b\n")
        self.assertEqual(found.path, "CODEOWNERS")
        self.assertEqual(found.of("x.py"), frozenset({"@b"}))
        found = Owners.read({"docs/CODEOWNERS": b"* @a\n", ".github/CODEOWNERS": b"* @c\n", "CODEOWNERS": b"* @b\n"})
        self.assertEqual(found.path, ".github/CODEOWNERS")
        self.assertEqual(owners("* @a\n", where="docs/CODEOWNERS").path, "docs/CODEOWNERS")

    def test_no_file(self):
        found = Owners.read({"README.md": b"x"})
        self.assertIsNone(found.path)
        self.assertIsNone(found.of("x.py"))
        self.assertTrue(found.refused)

    def test_a_file_over_three_megabytes_is_not_loaded(self):
        found = Owners.read({".github/CODEOWNERS": b"* @a\n" + b"#" * (3 * 1024 * 1024)})
        self.assertIsNone(found.of("x.py"))
        self.assertTrue(found.refused)

    def test_the_last_matching_line_wins(self):
        found = owners("* @a\nverify/ @b\n/verify/x.py @c\n")
        self.assertEqual(found.of("verify/x.py"), frozenset({"@c"}))
        self.assertEqual(found.of("verify/y.py"), frozenset({"@b"}))
        self.assertEqual(found.of("z.py"), frozenset({"@a"}))

    def test_owners_are_read_lower_case_after_a_comment(self):
        found = owners("# a comment\n\nverify/ @Owner @Other # trailing\n")
        self.assertEqual(found.of("verify/x.py"), frozenset({"@owner", "@other"}))
        self.assertIsNone(found.of("x.py"))

    def test_a_line_with_no_owners_matches_and_names_nobody(self):
        found = owners("* @a\nverify/\n")
        self.assertEqual(found.of("verify/x.py"), frozenset())

    def test_forms_github_does_not_read_as_git_are_refused_with_their_line(self):
        for line in ("!verify/ @a", "[ab].py @a", "\\#x @a", "a**b @a", "a/**b @a", "**a @a", "a/b** @a", "** @a", "/** @a"):
            with self.subTest(line=line):
                found = owners(f"* @a\n{line}\n")
                self.assertEqual([n for n, _ in found.refused], [2])

    def test_lines_end_only_at_a_line_feed_and_words_only_at_spaces_and_tabs(self):
        for text in ("* @a\n# scripts\u2028/t/ @boss\n", "* @a\n# scripts\x0c/t/ @boss\n",
                     "* @a\n# scripts\r/t/ @boss\n", "* @a\n/scripts/\u00a0@boss\n", "* @a\n/t/\x0b@boss\n"):
            with self.subTest(text=repr(text)):
                found = owners(text)
                self.assertTrue(found.refused)
                self.assertIsNone(found.of("t/x.sh"))
        found = owners("* @a\r\n/t/ @b\r\n")
        self.assertEqual(found.refused, [])
        self.assertEqual(found.of("t/x.sh"), frozenset({"@b"}))
        found = owners("* @a\n/t/\t@b\n")
        self.assertEqual(found.of("t/x.sh"), frozenset({"@b"}))

    def test_a_double_slash_is_refused(self):
        self.assertEqual([n for n, _ in owners("* @a\n//x @a\n").refused], [2])

    def test_a_byte_order_mark_is_refused(self):
        found = Owners.read({".github/CODEOWNERS": b"\xef\xbb\xbf* @a\n"})
        self.assertTrue(found.refused)
        self.assertIsNone(found.of("x.py"))

    def test_a_file_that_is_not_utf8_is_refused(self):
        found = Owners.read({".github/CODEOWNERS": b"* @a\xff\n"})
        self.assertTrue(found.refused)
        self.assertIsNone(found.of("x.py"))


if __name__ == "__main__":
    unittest.main()
