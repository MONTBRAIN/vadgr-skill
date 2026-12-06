import unittest

from verify.owners import Owners, matches

# Each case was read from git's own engine, `git check-ignore --no-index`, with the pattern as the
# only line of a .gitignore and the path a file.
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
    ("docs/*", "docs/a.md", True), ("docs/*", "docs/b/c.md", True),
    ("x/*.py", "x/a.py", True), ("x/*.py", "x/b/a.py", False), ("x/*.py", "y/x/a.py", False),
    ("?.py", "a.py", True), ("?.py", "ab.py", False), ("?.py", "x/a.py", True),
    ("**/logs", "logs/a", True), ("**/logs", "x/y/logs/a", True), ("**/logs", "x/logs", True),
    ("logs/**", "logs/a", True), ("logs/**", "logs/a/b", True), ("logs/**", "x/logs/a", False),
    ("a/**/b", "a/b", True), ("a/**/b", "a/x/b", True), ("a/**/b", "a/x/y/b", True), ("a/**/b", "a/x/y/b/c.py", True),
    ("/**", "a/b.py", True),
    ("**", "a/b.py", True),
    ("Verify/", "verify/x.py", False),
    ("a/b", "a/b/c.py", True), ("a/b", "x/a/b", False),
    ("*.py", "dir.py/x.txt", True),
    ("a*", "abc/x", True), ("a*/x", "abc/x", True), ("a*/x", "abc/d/x", False),
    ("x/", "x", False),
    (".github/", ".github/workflows/ci.yml", True),
    ("/.github/workflows/", ".github/workflows/ci.yml", True),
    ("*/", "a/b.py", True), ("*/", "b.py", False),
    ("a/*/", "a/b/c.py", True), ("a/*/", "a/b.py", False),
    ("a/**", "a", False), ("**/", "a/b.py", True),
]


class MatchTests(unittest.TestCase):
    def test_each_form_as_git_reads_it(self):
        for pattern, path, want in MATCH:
            with self.subTest(pattern=pattern, path=path):
                self.assertIs(matches(pattern, path), want)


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
        for line in ("!verify/ @a", "[ab].py @a", "\\#x @a"):
            with self.subTest(line=line):
                found = owners(f"* @a\n{line}\n")
                self.assertEqual([n for n, _ in found.refused], [2])

    def test_a_file_that_is_not_utf8_is_refused(self):
        found = Owners.read({".github/CODEOWNERS": b"* @a\xff\n"})
        self.assertTrue(found.refused)
        self.assertIsNone(found.of("x.py"))


if __name__ == "__main__":
    unittest.main()
