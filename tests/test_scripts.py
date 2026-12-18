"""The repository's own judges: the attribution check and the secret scan."""

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import git

from scripts import check_no_ai_attribution as attribution
from scripts import check_style as style

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
# In parts, so that no check of this repository reads one here.
CREDIT, TRAILER, IDENTITY = "Generated " + "with ", "Co-" + "Authored-By: ", "noreply@" + "anthropic.com"
TOKEN = "gh" + "p_" + "a1" * 18
FINE_GRAINED = "github" + "_pat_" + "A" * 22 + "_" + "b" * 59


class AttributionTests(unittest.TestCase):
    def test_the_footer_of_a_tool_is_a_credit(self):
        self.assertTrue(attribution.findings("Body.\n\n" + CREDIT + "[Claude Code](https://claude.com/claude-code)\n", "pr"))

    def test_the_names_of_the_models_are_credits_too(self):
        for name in ("Opus", "Sonnet", "Haiku", "Fable", "Mythos", "Claude Opus 5.5"):
            for text in (CREDIT + name, "Written " + "by " + name, TRAILER + name + " <bot@example.com>"):
                self.assertTrue(attribution.findings(text + "\n", "x"), text)

    def test_a_trailer_or_the_identity_of_a_model_is_never_excused_by_the_line_before(self):
        for text in ("Remove the cache.\n" + TRAILER + "Claude <bot@example.com>\n",
                     "Do not keep the cache.\n" + TRAILER + "a person <" + IDENTITY + ">\n"):
            self.assertTrue(attribution.findings(text, "commit"), text)
            self.assertTrue(attribution.findings(text, "README.md", prose=True), text)
        self.assertTrue(attribution.findings("Never write it.\nAuthor: a person <" + IDENTITY + ">\n", "README.md", prose=True))

    def test_no_line_of_a_message_is_excused(self):
        for text in ("No functional change.\n" + CREDIT + "Claude Code\n", CREDIT + "Claude Code, no edits\n",
                     "Not tested on mac.\n" + TRAILER + "Claude <bot@example.com>\n", "Assisted-by: Claude\n",
                     "fix: x\n\nassisted by claude\n", "Generated-by: Claude\n", "written using Claude\n",
                     "Co-authored-by : Claude <bot@example.com>\n", TRAILER + "Cursor Agent <bot@example.com>\n"):
            self.assertTrue(attribution.findings(text, "commit"), text)

    def test_a_blank_line_is_no_line_before_of_a_credit(self):
        text = "We do not ship it yet.\n\nAssisted by Claude\n"
        got = attribution.findings(text, "README.md", prose=True)
        self.assertEqual(len(got), 1, got)
        self.assertIn(":3", got[0])
        self.assertIn(":3", attribution.findings("We ship it.\n\n" + TRAILER + "Claude\n", "README.md", prose=True)[0])

    def test_a_form_feed_does_not_move_a_line(self):
        self.assertTrue(attribution.findings("a\x0cremove\nb\n" + CREDIT + "Claude\n", "x"))

    def test_a_mention_is_no_credit_and_a_document_may_state_the_rule(self):
        for text in ("the model returned a 429", "Sonnet 18 is a poem", "Opus 5.5 answered in a second",
                     "a trailer that names a model is refused"):
            self.assertEqual(attribution.findings(text + "\n", "x"), [], text)
        rule = "we never write " + CREDIT + "Claude\n"
        self.assertEqual(attribution.findings(rule, "AGENTS.md", prose=True), [])
        self.assertTrue(attribution.findings(rule, "commit"))
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "AGENTS.md").write_text(rule, encoding="utf-8")
            self.assertEqual(attribution.check_files([Path(folder) / "AGENTS.md"]), [])

    def test_a_commit_message_in_any_encoding_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: base")
            git(repo, "commit", "-q", "--allow-empty", "-m", "fix: " + chr(0x150) + "\n\n" + CREDIT + "Claude")
            got = subprocess.run([sys.executable, "-B", str(SCRIPTS / "check_no_ai_attribution.py"), "--git-range", "HEAD~1..HEAD"],
                                 cwd=repo, capture_output=True)
        # A crash exits 1 too: the finding itself must be said.
        self.assertEqual((got.returncode, b"generated-with credit" in got.stdout), (1, True), got)

    def test_a_file_that_cannot_be_read_or_is_not_there_is_no_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            there = Path(folder) / "a.txt"
            there.write_text("fine\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(style.main([str(there)]), 0)
                self.assertNotEqual(style.main([str(Path(folder) / "gone.txt")]), 0)
                with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("held")):
                    self.assertNotEqual(style.main([str(there)]), 0)
            with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("held")):
                self.assertTrue(attribution.check_files([there]))


class MoreAttributionTests(unittest.TestCase):
    def test_a_word_of_prohibition_after_a_credit_does_not_excuse_it(self):
        for text in (CREDIT + "Claude Code, no manual edits.\n", "Written " + "by Opus 5; do not edit by hand\n",
                     "This tool is not affiliated with anyone.\n" + CREDIT + "Claude Code\n"):
            self.assertTrue(attribution.findings(text, "README.md", prose=True), text)
        for rule in ("we never write " + CREDIT + "Claude\n", "Do not write\n" + CREDIT + "Claude footers\n",
                     "A line such as `" + CREDIT + "Claude` is refused.\n"):
            self.assertEqual(attribution.findings(rule, "AGENTS.md", prose=True), [], rule)
        # A quote in code may be the text that the code writes.
        self.assertTrue(attribution.findings('footer = "' + CREDIT + 'Claude Code"\n', "src/out.py", prose=True))

    def test_more_forms_of_a_credit(self):
        for text in (CREDIT + "**Claude Code**", CREDIT + "[**Claude Code**](https://x)", "Generated " + "via Claude Code",
                     "Made " + "with Claude", "Co-" + "developed-by: Claude Opus", "Helped" + "-by: Claude <x@y>"):
            self.assertTrue(attribution.findings(text + "\n", "commit"), text)

    def test_the_author_and_the_committer_of_a_commit_are_read(self):
        # Each alone: the identity of the model, which no message shows.
        for options in ((["--author=Claude <" + IDENTITY + ">"], []), ([], ["-c", "user.email=" + IDENTITY])):
            with tempfile.TemporaryDirectory() as folder:
                repo = Path(folder)
                git(repo, "init", "-q", "-b", "main")
                git(repo, "commit", "-q", "--allow-empty", "-m", "chore: base")
                git(repo, *options[1], "commit", "-q", "--allow-empty", *options[0], "-m", "fix: x")
                got = subprocess.run([sys.executable, "-B", str(SCRIPTS / "check_no_ai_attribution.py"), "--git-range",
                                      "HEAD~1..HEAD"], cwd=repo, capture_output=True)
            self.assertEqual(got.returncode, 1, (options, got))

    def test_a_file_of_two_bytes_a_letter_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            for order in ("utf-16", "utf-16-le", "utf-16-be"):
                wide = Path(folder) / f"{order}.md"
                wide.write_bytes(("one " + chr(0x2014) + " two\n" + CREDIT + "Claude\n").encode(order))
                self.assertTrue(attribution.check_files([wide]), order)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertNotEqual(style.main([str(wide)]), 0, order)

    def test_a_dash_written_as_a_hexadecimal_entity(self):
        with tempfile.TemporaryDirectory() as folder:
            for entity in ("&#x" + "2014;", "&#X" + "2013;", "&#x0" + "2014;", "&#0" + "8212;", "&#" + "8211;"):
                page = Path(folder) / "page.html"
                page.write_text("<p>a " + entity + " b</p>\n", encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertNotEqual(style.main([str(page)]), 0, entity)


class SecretTests(unittest.TestCase):
    def scan(self, files: dict) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: base")
            for name, data in files.items():
                (repo / name).write_bytes(data if isinstance(data, bytes) else data.encode())
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "feat: " + chr(0x150))
            for name in files:
                (repo / name).unlink()
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "fix: gone again")
            got = subprocess.run([sys.executable, "-B", str(SCRIPTS / "secret_patterns.py"), "--git-range", "HEAD~2..HEAD"],
                                 cwd=repo, capture_output=True)
        return got.returncode, (got.stdout + got.stderr).decode("utf-8", "replace")

    def test_a_token_in_a_plain_file_of_the_range(self):
        code, said = self.scan({"a.txt": f"key {TOKEN}\n"})
        self.assertEqual((code, "a.txt" in said), (1, True), said)

    def test_a_token_in_a_file_that_git_or_a_byte_calls_binary(self):
        for files, name in (({"wide.txt": f"key {TOKEN}\n".encode("utf-16-le")}, "wide.txt"),
                            ({"lead.cfg": b"\0" + f"key {TOKEN}\n".encode()}, "lead.cfg"),
                            ({".gitattributes": "*.cfg binary\n", "set.cfg": f"key {TOKEN}\n"}, "set.cfg")):
            code, said = self.scan(files)
            self.assertEqual((code, name in said), (1, True), said)

    def test_a_wide_token_that_a_merge_itself_adds(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: base")
            git(repo, "checkout", "-q", "-b", "side")
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: side")
            git(repo, "checkout", "-q", "main")
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: main")
            git(repo, "merge", "-q", "--no-commit", "side")
            (repo / "wide.txt").write_bytes(f"key {TOKEN}\n".encode("utf-16-le"))
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "chore: merge the default branch")
            (repo / "wide.txt").unlink()
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "fix: gone again")
            got = subprocess.run([sys.executable, "-B", str(SCRIPTS / "secret_patterns.py"), "--git-range", "HEAD~3..HEAD"],
                                 cwd=repo, capture_output=True)
        said = (got.stdout + got.stderr).decode("utf-8", "replace")
        self.assertEqual((got.returncode, "wide.txt" in said), (1, True), said)

    def test_no_word_on_the_line_excuses_a_token(self):
        code, said = self.scan({"a.txt": f"key {TOKEN}  # secret-scan: " + "allow-test-fixture\n"})
        self.assertEqual((code, "a.txt" in said), (1, True), said)

    def test_a_tailscale_key(self):
        code, said = self.scan({"t.env.txt": "TS_AUTHKEY=tskey-" + "auth-k1234567CNTRL-" + "AbCdEf0123456789XyZ0123\n"})
        self.assertEqual((code, "t.env.txt" in said), (1, True), said)

    def test_a_token_in_a_commit_message_of_the_range(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: base")
            git(repo, "commit", "-q", "--allow-empty", "-m", f"fix: x\n\nthe key was {TOKEN}")
            got = subprocess.run([sys.executable, "-B", str(SCRIPTS / "secret_patterns.py"), "--git-range", "HEAD~1..HEAD"],
                                 cwd=repo, capture_output=True)
        said = (got.stdout + got.stderr).decode("utf-8", "replace")
        self.assertEqual((got.returncode, "message" in said), (1, True), said)

    def test_a_fine_grained_token(self):
        code, said = self.scan({"b.txt": f"key {FINE_GRAINED}\n"})
        self.assertEqual((code, "b.txt" in said), (1, True), said)

    def test_a_path_that_is_not_ascii(self):
        code, said = self.scan({"caf" + chr(0xE9) + " notes.cfg": f"key {TOKEN}\n"})
        self.assertEqual((code, "notes.cfg" in said), (1, True), said)


if __name__ == "__main__":
    unittest.main()
