import itertools
import stat
import sys
import unittest
from pathlib import Path

from tests.support import RemoteCase, git

from commands.clones import remove_tree
from supervisor.resume import newest_of, reapply
from supervisor.snapshot import Worktree, take


class HistoryCase(RemoteCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        for key, value in (("user.name", "a"), ("user.email", "a@vadgr.invalid"), ("commit.gpgsign", "false"),
                           ("core.autocrlf", "false")):
            git(self.repo, "config", key, value)
        for name in ("untouched.txt", "touched.txt", "gone.txt", "touched-gone.txt", "same.txt", "keep.txt"):
            self.write(name, "v0 of " + name)
        self.parent = self.commit("parent")

    def tearDown(self):
        remove_tree(self.repo)
        super().tearDown()

    def write(self, name: str, text: str | bytes, root: Path | None = None) -> Path:
        p = (root or self.repo) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())
        return p

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()


class NewestTests(HistoryCase):
    def test_newest_of(self):
        a = self.parent
        b, c = self.commit("b"), self.commit("c")
        for order in itertools.permutations((a, b, c)):
            self.assertEqual(newest_of(self.repo, list(order)), c)
        self.assertEqual(newest_of(self.repo, [a, a, a]), a)
        self.assertEqual(newest_of(self.repo, [b]), b)
        self.assertEqual(newest_of(self.repo, [a, None, b]), b)

    def test_not_one_line_of_history_is_none(self):
        b = self.commit("b")
        git(self.repo, "checkout", "-q", "-b", "fork", self.parent)
        f = self.commit("fork")
        self.assertIsNone(newest_of(self.repo, [self.parent, b, f]))
        self.assertIsNone(newest_of(self.repo, [b, f]))

    def test_an_unknown_commit_is_none_and_not_ignored(self):
        self.assertIsNone(newest_of(self.repo, [self.parent, "f" * 40]))

    def test_no_commit_is_none(self):
        self.assertIsNone(newest_of(self.repo, []))
        self.assertIsNone(newest_of(self.repo, [None]))


class ReapplyTests(HistoryCase):
    def setUp(self):
        super().setUp()
        # The uncommitted work that the snapshot holds.
        self.write("untouched.txt", "snapshot of untouched")
        self.write("touched.txt", "snapshot of touched")
        (self.repo / "gone.txt").unlink()
        (self.repo / "touched-gone.txt").unlink()
        self.write("same.txt", "the same in both")
        self.write("new.txt", "a new file")
        self.write("new-both.txt", "the snapshot's")
        self.write("deep/er/new.bin", bytes(range(256)))
        self.write("spa ce é.txt", "odd name")
        taken = take(Worktree(self.repo, "r", "i", "main", 1), "vadgr-win-01")
        self.snapshot = taken.commit
        self.assertEqual(taken.parent, self.parent)
        # Then commits that came after it.
        git(self.repo, "reset", "-q", "--hard")
        git(self.repo, "clean", "-qfd")
        self.write("touched.txt", "committed later")
        self.write("touched-gone.txt", "committed later too")
        self.write("same.txt", "the same in both")
        self.write("new-both.txt", "committed later")
        self.base = self.commit("later")
        self.tree = self.tmp / "fresh"
        git(self.repo, "worktree", "add", "-q", "--detach", str(self.tree), self.base)
        self.aside = self.tmp / "aside"

    def run_it(self):
        return reapply(self.tree, self.base, self.snapshot, self.aside)

    def read(self, name: str, root: Path | None = None) -> bytes:
        return ((root or self.tree) / name).read_bytes()

    def test_reapply(self):
        got = self.run_it()
        self.assertEqual(sorted(got.applied), sorted(["deep/er/new.bin", "gone.txt", "new.txt", "spa ce é.txt",
                                                      "untouched.txt"]))
        self.assertEqual(sorted(got.kept_aside), ["new-both.txt", "touched-gone.txt", "touched.txt"])
        self.assertEqual(got.unchanged, ["same.txt"])
        self.assertEqual(self.read("untouched.txt"), b"snapshot of untouched")
        self.assertEqual(self.read("touched.txt"), b"committed later")
        self.assertEqual(self.read("touched.txt", self.aside), b"snapshot of touched")
        self.assertEqual(self.read("new-both.txt"), b"committed later")
        self.assertEqual(self.read("new-both.txt", self.aside), b"the snapshot's")
        self.assertFalse((self.tree / "gone.txt").exists())
        self.assertEqual(self.read("touched-gone.txt"), b"committed later too")
        self.assertFalse((self.aside / "touched-gone.txt").exists())   # its version is its absence
        self.assertEqual(self.read("deep/er/new.bin"), bytes(range(256)))
        self.assertEqual(self.read("keep.txt"), b"v0 of keep.txt")

    def test_nothing_is_committed_or_staged(self):
        self.run_it()
        self.assertEqual(git(self.tree, "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertEqual(git(self.tree, "diff", "--cached", "--name-only").stdout, "")

    def test_with_no_later_commit_everything_is_applied(self):
        self.base = self.parent
        git(self.tree, "checkout", "-q", "--detach", self.parent)
        got = self.run_it()
        self.assertEqual((got.kept_aside, got.unchanged), ([], []))
        self.assertEqual(self.read("touched.txt"), b"snapshot of touched")
        self.assertFalse((self.tree / "touched-gone.txt").exists())

    def test_twice_is_the_same(self):
        first = self.run_it()
        self.assertEqual(self.run_it(), first)

    def test_a_base_that_does_not_come_from_the_snapshots_parent_is_refused(self):
        git(self.repo, "checkout", "-q", "--orphan", "elsewhere")
        other = self.commit("elsewhere")
        with self.assertRaises(ValueError):
            reapply(self.tree, other, self.snapshot, self.aside)
        self.assertEqual(git(self.tree, "status", "--porcelain").stdout, "")
        # Nor when the worktree really is at that base.
        git(self.tree, "checkout", "-q", "--detach", other)
        with self.assertRaises(ValueError):
            reapply(self.tree, other, self.snapshot, self.aside)
        self.assertEqual(git(self.tree, "status", "--porcelain").stdout, "")

    def test_a_rename_is_a_deletion_and_a_new_file(self):
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "keep.txt").rename(self.repo / "kept elsewhere.txt")
        taken = take(Worktree(self.repo, "r", "i", "main", 1), "vadgr-win-01")
        git(self.tree, "checkout", "-q", "--detach", taken.parent)
        got = reapply(self.tree, taken.parent, taken.commit, self.aside)
        self.assertEqual(sorted(got.applied), ["keep.txt", "kept elsewhere.txt"])
        self.assertFalse((self.tree / "keep.txt").exists())
        self.assertEqual(self.read("kept elsewhere.txt"), b"v0 of keep.txt")

    def test_a_tree_that_is_not_at_the_base_or_not_clean_is_refused(self):
        (self.tree / "keep.txt").write_text("edited")
        with self.assertRaises(ValueError):
            self.run_it()
        git(self.tree, "checkout", "-q", "--", ".")
        git(self.tree, "checkout", "-q", "--detach", self.parent)
        with self.assertRaises(ValueError):
            self.run_it()

    @unittest.skipIf(sys.platform == "win32", "Windows has no executable bit")
    def test_an_executable_stays_one(self):
        git(self.repo, "checkout", "-q", "main")
        p = self.write("run.sh", "#!/bin/sh")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        taken = take(Worktree(self.repo, "r", "i", "main", 1), "vadgr-win-01")
        git(self.tree, "checkout", "-q", "--detach", self.base)
        reapply(self.tree, taken.parent, taken.commit, self.aside)
        self.assertTrue((self.tree / "run.sh").stat().st_mode & stat.S_IEXEC)


if __name__ == "__main__":
    unittest.main()
