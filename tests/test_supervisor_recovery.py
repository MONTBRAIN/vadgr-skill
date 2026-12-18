import tempfile
import time
import json
import os
import shutil
import stat
import unittest
from pathlib import Path
from unittest import mock

from tests.support import discard, RemoteCase, git

from commands.clones import remove_tree
from supervisor import recovery as R
from supervisor.recovery import Recovery, before_this_boot, sound, stale_locks
from supervisor.state import State


def writable(path: Path) -> Path:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    return path


class RepoCase(RemoteCase):
    def setUp(self):
        super().setUp()
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.tmp / "seed"
        git(self.tmp, "clone", "-q", self.origin.as_uri(), str(seed))
        for key, value in (("user.name", "a"), ("user.email", "a@vadgr.invalid"), ("commit.gpgsign", "false")):
            git(seed, "config", key, value)
        for n in range(4):
            (seed / f"f{n}.txt").write_text(f"{n}" * 300)
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", f"c{n}")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.home = self.tmp / "home"
        self.repo = self.clone("vadgr")

    def tearDown(self):
        for p in (self.home, self.tmp / "seed"):
            if p.exists():
                remove_tree(p)
        super().tearDown()

    def clone(self, name: str) -> Path:
        path = self.home / "repos" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Loose objects, as a session writes them.
        git(self.tmp, "clone", "-q", self.origin.as_uri(), str(path))
        for key, value in (("user.name", "a"), ("user.email", "a@vadgr.invalid"), ("commit.gpgsign", "false")):
            git(path, "config", key, value)
        (path / "loose.txt").write_text("loose")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "a loose commit")
        return path

    def loose(self, repo: Path) -> Path:
        name = git(repo, "rev-parse", "HEAD:loose.txt").stdout.strip()
        return repo / ".git" / "objects" / name[:2] / name[2:]


class SoundTests(RepoCase):
    def test_a_good_clone_is_sound(self):
        self.assertTrue(sound(self.repo, lambda: None))

    def test_a_dirty_worktree_is_still_sound(self):
        (self.repo / "f0.txt").write_text("edited")
        (self.repo / "new").write_text("x")
        git(self.repo, "checkout", "-q", "--detach")
        self.assertTrue(sound(self.repo, lambda: None))

    def test_torn_repositories(self):
        def empty_object(r):
            writable(self.loose(r)).write_bytes(b"")

        def missing_object(r):
            writable(self.loose(r)).unlink()

        def half_object(r):
            p = writable(self.loose(r))
            p.write_bytes(p.read_bytes()[:-4])

        def torn_ref(r):
            (r / ".git" / "refs" / "heads" / "main").write_bytes(b"\0" * 41)

        def empty_ref(r):
            (r / ".git" / "refs" / "heads" / "main").write_bytes(b"")

        def torn_head(r):
            (r / ".git" / "HEAD").write_bytes(b"")

        def torn_index(r):
            p = r / ".git" / "index"
            p.write_bytes(p.read_bytes()[:40])

        def torn_config(r):
            (r / ".git" / "config").write_bytes(b"[core")

        def no_git(r):
            (r / ".git").rename(r / "gone")

        for tear in (empty_object, missing_object, half_object, torn_ref, empty_ref, torn_head, torn_index, torn_config,
                     no_git):
            repo = self.clone(tear.__name__)
            self.assertTrue(sound(repo, lambda: None))
            tear(repo)
            self.assertFalse(sound(repo, lambda: None), tear.__name__)

    def test_a_folder_that_is_not_there_is_not_sound(self):
        self.assertFalse(sound(self.home / "none", lambda: None))

    def test_a_folder_inside_a_sound_repository_is_not_sound_itself(self):
        inner = self.repo / "inner"
        inner.mkdir()
        self.assertFalse(sound(inner, lambda: None))

    def test_a_long_check_is_never_silent(self):
        touched = []
        sound(self.repo, lambda: touched.append(1))
        # One before, one after, and at least one while git works.
        self.assertGreaterEqual(len(touched), 3)


class LockTests(RepoCase):
    NAMES = ("index.lock", "HEAD.lock", "config.lock", "packed-refs.lock", "shallow.lock", "gc.pid",
             "refs/heads/main.lock", "refs/remotes/origin/main.lock", "objects/maintenance.lock",
             "worktrees/w/index.lock", "worktrees/w/HEAD.lock")

    def plant(self) -> list[Path]:
        out = []
        for name in self.NAMES:
            p = self.repo / ".git" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")
            out.append(p)
        return out

    def test_locks(self):
        planted = self.plant()
        (self.repo / "yarn.lock").write_text("the product's own file")
        (self.repo / ".git" / "refs" / "heads" / "feature.locked").write_text("x")
        self.assertEqual(sorted(stale_locks(self.repo)), sorted(planted))

    def test_a_branch_that_ends_in_lock_like_a_word_is_not_a_lock(self):
        git(self.repo, "branch", "un-lock")
        self.assertEqual(stale_locks(self.repo), [])

    def test_no_repository_has_no_lock(self):
        self.assertEqual(stale_locks(self.home / "none"), [])

    def test_the_tests_git_leaves_no_maintenance_running_after_it(self):
        # A commit starts `git maintenance run --auto --detach`, which holds `objects/maintenance.lock`
        # after the commit returns; a test that then looks for locks would find it.
        with mock.patch.dict(os.environ):
            os.environ.pop("GIT_CONFIG_GLOBAL", None)      # a host's own global file is not the helper's
            for key in ("maintenance.autoDetach", "gc.autoDetach"):
                self.assertEqual(git(self.repo, "config", "--get", key, check=False).stdout.strip(), "false", key)
        self.assertEqual(stale_locks(self.repo), [])


class RecoveryCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.boot = "boot-2"
        self.keys = ["vadgr/item-1/b/3", "vadgr/item-2/b/1"]
        self.running: bool | None = False
        self.recloned: list[Path] = []
        self.seen: list[str] = []
        patch = mock.patch.object(R, "boot_id", lambda platform: self.boot)
        patch.start()
        self.addCleanup(patch.stop)
        State(self.home).write_text("boot", "boot-1")

    def reclone(self, path: Path) -> str | None:
        self.recloned.append(path)
        git(self.tmp, "clone", "-q", self.origin.as_uri(), str(path))
        return None

    def recovery(self, **changes) -> Recovery:
        values = dict(worktree_keys=lambda: self.keys, clones=[self.repo], git_running=lambda: self.running,
                      reclone=self.reclone, touch=lambda: None)
        values.update(changes)
        return Recovery(self.home, "linux", **values)

    def flag(self) -> dict | None:
        return State(self.home).read("recovery")

    def kept_boot(self) -> str | None:
        return State(self.home).read_text("boot")


class NeededTests(RecoveryCase):
    def test_needed(self):
        self.assertTrue(self.recovery().needed())
        State(self.home).write_text("boot", "boot-2")
        self.assertFalse(self.recovery().needed())

    def test_a_missing_or_unreadable_file_is_a_difference(self):
        State(self.home).remove("boot")
        self.assertTrue(self.recovery().needed())
        for raw in (b"", b"\xff\xfe"):
            (self.home / "supervisor" / "boot").write_bytes(raw)
            self.assertTrue(self.recovery().needed())

    def test_an_unreadable_boot_id_waits_and_is_never_recorded(self):
        # A full recovery flags every worktree for its resume, which moves a
        # healthy live one aside: an unread boot id is no proof of a new boot.
        self.boot = None
        self.assertFalse(self.recovery().needed())
        State(self.home).remove("boot")
        self.assertFalse(self.recovery().needed())
        self.assertTrue(self.recovery().run())
        self.assertIsNone(self.kept_boot())

    def test_a_vital_clone_that_does_not_open_is_repaired_even_with_no_boot_id(self):
        self.boot = None
        (self.repo / ".git" / "HEAD").write_bytes(b"")
        self.assertTrue(self.recovery(vital=[self.repo]).needed())


class RunTests(RecoveryCase):
    def test_a_sound_machine(self):
        self.assertEqual(self.recovery().run(), [])
        self.assertEqual(sorted(self.flag()["worktrees"]), sorted(self.keys))
        self.assertEqual(self.kept_boot(), "boot-2")
        self.assertFalse(self.recovery().needed())
        self.assertEqual(self.recloned, [])

    def test_the_order_of_run(self):
        seen = []
        (self.repo / ".git" / "index.lock").write_text("")
        real_sound = R.sound

        def note(name, value=None):
            seen.append((name, self.flag() is not None, (self.repo / ".git" / "index.lock").exists(), self.kept_boot()))
            return value

        with mock.patch.object(R, "sound", lambda repo, touch: (note("check"), real_sound(repo, touch))[1]):
            self.recovery(worktree_keys=lambda: note("keys", self.keys),
                          git_running=lambda: note("git", False)).run()
        self.assertEqual(seen, [("keys", False, True, "boot-1"), ("git", True, True, "boot-1"),
                                ("check", True, False, "boot-1")])
        self.assertEqual(self.kept_boot(), "boot-2")

    def test_a_death_part_way_repeats_everything(self):
        for where in ("stale_locks", "sound"):
            State(self.home).write_text("boot", "boot-1")
            with mock.patch.object(R, where, side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.recovery().run()
            self.assertTrue(self.recovery().needed(), where)
            self.assertEqual(sorted(self.flag()["worktrees"]), sorted(self.keys))
        self.assertEqual(self.recovery().run(), [])

    def test_a_worktree_listed_by_an_unfinished_run_stays_listed(self):
        with mock.patch.object(R, "sound", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.recovery().run()
        self.keys = ["vadgr/item-9/b/1"]
        self.recovery().run()
        self.assertEqual(sorted(self.flag()["worktrees"]), ["vadgr/item-1/b/3", "vadgr/item-2/b/1", "vadgr/item-9/b/1"])

    def test_a_worktree_still_listed_from_the_boot_before_stays_listed(self):
        self.recovery().run()
        self.boot, self.keys = "boot-3", []
        self.recovery().run()
        self.assertEqual(len(self.flag()["worktrees"]), 2)

    def test_stale_locks_are_removed_and_a_commit_works_again(self):
        (self.repo / ".git" / "index.lock").write_text("")
        (self.repo / "x").write_text("x")
        self.assertNotEqual(git(self.repo, "add", "-A", check=False).returncode, 0)
        self.assertEqual(self.recovery().run(), [])
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "works")

    def test_a_running_git_keeps_the_locks_and_is_a_reason(self):
        for running in (True, None):
            (self.repo / ".git" / "index.lock").write_text("")
            self.running = running
            reasons = self.recovery().run()
            self.assertEqual(len(reasons), 1, reasons)
            self.assertTrue((self.repo / ".git" / "index.lock").exists())
            self.assertEqual(self.kept_boot(), "boot-1")

    def test_with_no_lock_a_running_git_is_no_reason(self):
        self.running = True
        self.assertEqual(self.recovery().run(), [])

    def test_a_damaged_clone_is_set_aside_whole(self):
        writable(self.loose(self.repo)).write_bytes(b"")
        (self.repo / "uncommitted.txt").write_text("work")
        before = {p.relative_to(self.repo).as_posix(): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        self.assertEqual(self.recovery().run(), [])
        self.assertEqual(self.recloned, [self.repo])
        self.assertTrue(sound(self.repo, lambda: None))
        aside = [p for p in self.repo.parent.iterdir() if p.name.startswith("vadgr.damaged-")]
        self.assertEqual(len(aside), 1)
        after = {p.relative_to(aside[0]).as_posix(): p.read_bytes() for p in aside[0].rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(self.kept_boot(), "boot-2")

    def test_two_damaged_at_once_never_share_a_name(self):
        for _ in range(2):
            State(self.home).write_text("boot", "boot-1")
            (self.repo / ".git" / "HEAD").write_bytes(b"")
            self.assertEqual(self.recovery().run(), [])
        self.assertEqual(len([p for p in self.repo.parent.iterdir() if ".damaged-" in p.name]), 2)

    def test_a_clone_that_cannot_be_made_again_is_a_reason(self):
        (self.repo / ".git" / "HEAD").write_bytes(b"")
        reasons = self.recovery(reclone=lambda path: "the remote is away").run()
        self.assertIn("the remote is away", reasons[0])
        self.assertEqual(self.kept_boot(), "boot-1")
        # Nothing was lost, and the next run makes it.
        self.assertEqual(self.recovery().run(), [])
        self.assertTrue(sound(self.repo, lambda: None))

    def test_a_note_of_a_new_clone_is_kept_and_holds_nothing(self):
        (self.repo / ".git" / "HEAD").write_bytes(b"")
        recovery = self.recovery(reclone=lambda path: self.reclone(path) or R.Note("the copy cannot be read"))
        self.assertEqual(recovery.run(), [])
        self.assertEqual(recovery.notes, [f"{self.repo.name}: the copy cannot be read"])
        self.assertTrue(sound(self.repo, lambda: None))
        self.assertEqual((recovery.run(), recovery.notes), ([], []))      # told once

    def test_a_folder_that_is_no_clone_is_removed_and_not_set_aside(self):
        # It holds no commit, and as a set-aside copy it would hide the one that does.
        remove_tree(self.repo / ".git")
        (self.repo / "left.txt").write_text("x")
        self.assertEqual(self.recovery().run(), [])
        self.assertEqual(list(self.repo.parent.glob(f"{self.repo.name}.damaged-*")), [])
        self.assertTrue(sound(self.repo, lambda: None))

    def test_a_missing_clone_is_made(self):
        remove_tree(self.repo)
        self.assertEqual(self.recovery().run(), [])
        self.assertEqual(self.recloned, [self.repo])
        self.assertFalse([p for p in self.repo.parent.iterdir() if ".damaged-" in p.name])

    def test_one_bad_clone_does_not_hide_the_next(self):
        other = self.clone("other")
        for r in (self.repo, other):
            (r / ".git" / "HEAD").write_bytes(b"")
        reasons = self.recovery(clones=[self.repo, other], reclone=lambda path: f"no {path.name}").run()
        self.assertEqual(len(reasons), 2)

    def test_a_long_reclone_keeps_giving_signs_of_life(self):
        # A clone longer than the hang limit would otherwise read as a hung supervisor.
        (self.repo / ".git" / "HEAD").write_bytes(b"")
        touched, during = [], []

        def slow(path):
            before = len(touched)
            deadline = time.monotonic() + 10
            while len(touched) < before + 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            during.append(len(touched) - before)
            return self.reclone(path)

        self.assertEqual(self.recovery(reclone=slow, touch=lambda: touched.append(1), sign_s=0.02).run(), [])
        self.assertGreaterEqual(during[0], 3)

    def test_a_clone_made_again_that_is_not_sound_is_a_reason(self):
        (self.repo / ".git" / "HEAD").write_bytes(b"")
        reasons = self.recovery(reclone=lambda path: path.mkdir() or None).run()
        self.assertEqual(len(reasons), 1)
        self.assertEqual(self.kept_boot(), "boot-1")


class ListedTests(RecoveryCase):
    def test_listed(self):
        r = self.recovery()
        self.assertFalse(r.listed(self.keys[0]))        # no flag yet
        r.run()
        self.assertTrue(r.listed(self.keys[0]))
        self.assertFalse(r.listed("vadgr/item-7/b/1"))
        r.compared(self.keys[0])
        self.assertFalse(r.listed(self.keys[0]))
        self.assertTrue(r.listed(self.keys[1]))
        r.compared(self.keys[1])
        r.compared(self.keys[1])
        self.assertFalse(r.listed(self.keys[1]))

    def test_an_unreadable_flag_lists_every_worktree(self):
        r = self.recovery()
        r.run()
        for text in ("", "{", "[]", '{"worktrees": 5}', '{"worktrees": [5]}'):
            (self.home / "supervisor" / "recovery").write_text(text)
            self.assertTrue(r.listed(self.keys[0]), text)
            self.assertTrue(r.listed("vadgr/anything/b/1"), text)

    def test_compared_on_an_unreadable_flag_keeps_the_others_listed(self):
        r = self.recovery()
        r.run()
        (self.home / "supervisor" / "recovery").write_text("{")
        r.compared(self.keys[0])
        self.assertFalse(r.listed(self.keys[0]))
        self.assertTrue(r.listed(self.keys[1]))


class OldLockTests(unittest.TestCase):
    """What was there before this boot belongs to no process of it."""

    def test_only_a_lock_older_than_this_boot(self):
        folder = Path(tempfile.mkdtemp(prefix="vadgr-locks-"))
        self.addCleanup(discard, folder)
        lock, now = folder / "index.lock", 1_000_000.0
        lock.write_text("")
        for age, up, want in ((5000, 1000, True), (1061, 1000, True), (1059, 1000, False), (10, 1000, False), (-50, 1000, False)):
            os.utime(lock, (now - age,) * 2)
            self.assertEqual(before_this_boot(lock, now=now, up_s=up), want, age)
        self.assertFalse(before_this_boot(folder / "none", now=now, up_s=1000))

    def test_the_time_since_boot_counts_a_suspend(self):
        # Monotonic time leaves a suspend out on Linux and macOS, so a lock written before one would look older
        # than the boot. Linux counts it in CLOCK_BOOTTIME, macOS in CLOCK_MONOTONIC.
        from supervisor import recovery as R
        clocks = {7: 500.0, 6: 400.0}
        with mock.patch.object(R.time, "clock_gettime", lambda c: clocks[c], create=True), \
                mock.patch.object(R.time, "CLOCK_BOOTTIME", 7, create=True), \
                mock.patch.object(R.time, "CLOCK_MONOTONIC", 6, create=True), \
                mock.patch.object(R.time, "monotonic", lambda: 1.0):
            for platform, want in (("linux", 500.0), ("darwin", 400.0), ("win32", 1.0)):
                with mock.patch.object(R.sys, "platform", platform):
                    self.assertEqual(R.since_boot_s(), want, platform)


if __name__ == "__main__":
    unittest.main()
