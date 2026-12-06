import contextlib
import io
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import ControlCase
from tests.support import git

from commands.view import LedgerView
from ledger.control import validate_pin
from owner import pin as owner_pin
from supervisor import pairs as P
from supervisor.pairs import Pairs, PairStore, SkillClone, wanted
from supervisor.state import State

HOST = "vadgr-win-01"
A, B, C = "a" * 40, "b" * 40, "c" * 40


class PinTests(unittest.TestCase):
    def test_valid(self):
        for pin in ({"schema": 1, "every": A, "hosts": {}}, {"schema": 1, "every": None, "hosts": {HOST: B}}):
            self.assertEqual(validate_pin(pin), [])

    def test_not_valid(self):
        for pin in (None, [], {}, {"schema": 2, "every": A, "hosts": {}}, {"schema": 1, "every": "abc", "hosts": {}},
                    {"schema": 1, "every": A.upper(), "hosts": {}}, {"schema": 1, "every": A},
                    {"schema": 1, "every": A, "hosts": []}, {"schema": 1, "every": A, "hosts": {HOST: None}},
                    {"schema": 1, "every": A, "hosts": {HOST: "main"}}, {"schema": 1, "every": A, "hosts": {}, "more": 1}):
            self.assertNotEqual(validate_pin(pin), [], pin)


class SkillCase(ControlCase):
    """A skill clone of a repository with a merge commit on its default branch."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.work = self.tmp / "work"
        self.docs = self.tmp / "docs.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.docs))
        git(self.tmp, "init", "-q", "-b", "main", str(self.work))
        for a in (("config", "user.name", "w"), ("config", "user.email", "w@vadgr.invalid"),
                  ("config", "commit.gpgsign", "false"), ("config", "core.autocrlf", "false"),
                  ("remote", "add", "origin", self.docs.as_uri())):
            git(self.work, *a)
        self.one = self.commit("one")
        git(self.work, "checkout", "-q", "-b", "side")
        self.side = self.commit("side")
        git(self.work, "checkout", "-q", "main")
        self.two = self.commit("two")
        git(self.work, "merge", "-q", "--no-ff", "-m", "merge", "-X", "ours", "side")
        self.merge = git(self.work, "rev-parse", "HEAD").stdout.strip()
        self.push()
        git(self.tmp, "clone", "-q", self.docs.as_uri(), str(self.home / "skill"))
        self.clone = SkillClone(self.home / "skill")
        self.store = PairStore(self.home, self.clone)

    def commit(self, text) -> str:
        for name, body in (("supervisor/process.py", f"WHO = {text!r}\n"), ("ledger/x.py", "x = 1\n"), ("tests/t.py", text)):
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, newline="\n")
        (self.work / "other.md").write_text(text)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", text)
        return git(self.work, "rev-parse", "HEAD").stdout.strip()

    def push(self, ref="main"):
        git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{ref}")


class CloneTests(SkillCase):
    def test_only_the_first_parent_history_of_the_default_branch(self):
        self.assertIsNone(self.clone.fetch())
        for commit, ok in ((self.one, True), (self.two, True), (self.merge, True), (self.side, False), (A, False),
                           ("main", False), ("", False), (self.one[:12], False)):
            self.assertEqual(self.clone.on_default(commit), ok, commit)

    def test_the_default_branch_as_it_is_now(self):
        newer = self.commit("newer")
        self.push()
        self.assertFalse(self.clone.on_default(newer))
        self.clone.fetch()
        self.assertTrue(self.clone.on_default(newer))
        self.assertEqual(self.clone.tip(), newer)

    def test_another_branch_is_no_authority(self):
        git(self.work, "checkout", "-q", "-b", "evil")
        evil = self.commit("evil")
        self.push("evil")
        self.clone.fetch()
        git(self.home / "skill", "fetch", "-q", "origin")      # the clone may know every branch
        self.assertFalse(self.clone.on_default(evil))

    def test_an_unreachable_remote_is_a_reason_and_keeps_what_is_known(self):
        self.clone.fetch()
        self.docs.rename(self.tmp / "away.git")
        self.assertIsNotNone(self.clone.fetch())
        self.assertTrue(self.clone.on_default(self.two))

    def test_checkout_makes_it_exact(self):
        self.assertIsNone(self.clone.checkout(self.one))
        self.assertEqual(self.clone.head(), self.one)
        (self.home / "skill" / "ledger" / "x.py").write_text("changed")
        self.assertIsNone(self.clone.checkout(self.two))
        self.assertEqual((self.home / "skill" / "ledger" / "x.py").read_text(), "x = 1\n")
        self.assertIsNone(self.clone.checkout(self.two))
        self.assertIsNotNone(self.clone.checkout(A))
        self.assertEqual(self.clone.head(), self.two)

    def test_an_absent_clone(self):
        gone = SkillClone(self.tmp / "nowhere")
        self.assertIsNone(gone.head())
        self.assertIsNotNone(gone.fetch())
        self.assertFalse(gone.on_default(self.one))
        self.assertIsNotNone(gone.checkout(self.one))


class StoreTests(SkillCase):
    def test_build(self):
        self.assertIsNone(self.store.build(self.two))
        folder = self.store.folder(self.two)
        self.assertEqual((folder / "supervisor" / "process.py").read_text(), "WHO = 'two'\n")
        self.assertFalse((folder / "tests").exists())
        self.assertEqual((folder / "other.md").read_text(), "two")      # the whole tree but its tests
        self.assertTrue(self.store.sound(self.two))
        with mock.patch.object(self.clone, "archive", side_effect=AssertionError("built again")):
            self.assertIsNone(self.store.build(self.two))
        self.assertEqual([p.name for p in folder.parent.iterdir() if p.is_dir()], [self.two])

    def test_every_file_is_forced_to_disk_before_the_copy_has_its_name(self):
        forced, real = [], P.os.fsync
        with mock.patch.object(P.os, "fsync", lambda fd: (forced.append(self.store.folder(self.two).exists()), real(fd))):
            self.store.build(self.two)
        self.assertGreaterEqual(len(forced), 2)
        self.assertNotIn(True, forced)

    def test_a_copy_is_what_the_commit_holds_and_not_the_worktree(self):
        (self.home / "skill" / "supervisor" / "process.py").write_text("changed")
        self.store.build(self.two)
        self.assertEqual((self.store.folder(self.two) / "supervisor" / "process.py").read_text(), "WHO = 'two'\n")

    def test_a_torn_copy_is_not_sound_and_is_built_again(self):
        self.store.build(self.two)
        path = self.store.folder(self.two) / "supervisor" / "process.py"
        def other_name():
            path.rename(path.with_name("renamed.py"))

        for damage in (lambda: path.write_text(""), path.unlink, lambda: (path.parent / "more.py").write_text("x"),
                       lambda: path.write_bytes(path.read_bytes().replace(b"two", b"tw0")), other_name):
            damage()
            self.assertFalse(self.store.sound(self.two))
            self.assertIsNone(self.store.build(self.two))
            self.assertTrue(self.store.sound(self.two))
            self.assertEqual(path.read_text(), "WHO = 'two'\n")
            self.assertEqual([p.name for p in path.parent.iterdir()], ["process.py"])

    def test_bytecode_changes_nothing(self):
        self.store.build(self.two)
        cache = self.store.folder(self.two) / "supervisor" / "__pycache__"
        cache.mkdir()
        (cache / "process.cpython-312.pyc").write_bytes(b"x")
        self.assertTrue(self.store.sound(self.two))

    def test_what_cannot_be_built(self):
        for commit in (A, "", "../x", "main"):
            self.assertIsNotNone(self.store.build(commit))
            self.assertFalse(self.store.sound(commit))
        self.assertFalse((self.home / "supervisor" / "bin").exists() and any((self.home / "supervisor" / "bin").iterdir()))

    def test_the_book(self):
        self.assertEqual(self.store.read(), Pairs(None, [], None))
        self.store.write(Pairs(A, [B, A], C))
        self.assertEqual(self.store.read(), Pairs(A, [B, A], C))
        for bad in ("", "{", '{"schema": 2}', '{"schema": 2, "installed": null, "order": [], "refused": null}', '{"schema": 1, "installed": 5, "order": [], "refused": null}',
                    '{"schema": 1, "installed": null, "order": "x", "refused": null}',
                    '{"schema": 1, "installed": null, "order": [5], "refused": null}',
                    '{"schema": 1, "installed": null, "order": [], "refused": 5}'):
            State(self.home).write_text("pairs", bad)
            self.assertIsNone(self.store.read(), bad)

    def test_the_previous_pair_is_the_other_one_that_last_completed_a_tick(self):
        for commit in (self.one, self.two, self.merge):
            self.store.build(commit)
            self.store.install(commit)
        self.assertIsNone(self.store.previous())
        for commit in (self.two, self.one, self.two, self.merge):
            self.store.completed(commit)
        self.assertEqual(self.store.read().order, [self.one, self.two, self.merge])
        self.assertEqual(self.store.previous(), self.two)
        self.store.install(self.two)
        self.assertEqual(self.store.previous(), self.merge)

    def test_a_previous_pair_that_is_not_sound_is_passed_over(self):
        for commit in (self.one, self.two, self.merge):
            self.store.build(commit)
            self.store.completed(commit)
        self.store.install(self.merge)
        shutil.rmtree(self.store.folder(self.two))
        self.assertEqual(self.store.previous(), self.one)

    def test_prune_keeps_the_installed_and_the_previous_pair(self):
        for commit in (self.one, self.two, self.merge):
            self.store.build(commit)
            self.store.completed(commit)
        self.store.install(self.merge)
        self.store.prune()
        self.assertEqual(sorted(p.name for p in (self.home / "supervisor" / "bin").iterdir() if p.is_dir()),
                         sorted([self.two, self.merge]))
        self.assertTrue(self.store.sound(self.two) and self.store.sound(self.merge))

    def test_the_pair_that_runs_is_known_by_its_folder(self):
        self.store.build(self.two)
        self.assertEqual(P.commit_of(self.store.folder(self.two), self.home), self.two)
        for other in (self.home / "skill", self.tmp / "bin" / A, self.home / "supervisor" / "bin" / "x"):
            self.assertIsNone(P.commit_of(other, self.home))


class WantedTests(SkillCase):
    def setUp(self):
        super().setUp()
        self.clone.fetch()

    def test_the_rules(self):
        at = Pairs(self.one, [], None)
        for pin, pairs, want, told in (
                (None, at, self.one, False), (self.two, at, self.two, False), (self.one, at, self.one, False),
                (self.side, at, self.one, True), (A, at, self.one, True),
                (self.two, Pairs(self.one, [], self.two), self.one, False),       # rolled back from it
                (self.merge, Pairs(self.one, [], self.two), self.merge, False)):  # and the pin has changed
            got, why = wanted(pin, pairs, self.clone)
            self.assertEqual((got, why is not None), (want, told), pin)

    def test_the_first_one_is_the_tip(self):
        self.assertEqual(wanted(None, Pairs(None, [], None), self.clone), (self.merge, None))
        self.assertEqual(wanted(self.two, Pairs(None, [], None), self.clone), (self.two, None))
        got, why = wanted(self.side, Pairs(None, [], None), self.clone)
        self.assertEqual((got, bool(why)), (self.merge, True))


class ViewPinTests(SkillCase):
    def setUp(self):
        super().setUp()
        self.joined(HOST)
        self.view = LedgerView(self.tmp / HOST)

    def pin(self, every=None, **hosts):
        text = json.dumps({"schema": 1, "every": every, "hosts": {k.replace("_", "-"): v for k, v in hosts.items()}})
        self.owner_writes("skill-pin", text, "pin")
        self.view.refresh()
        return self.view.skill_pin(HOST)

    def test_every_host_or_one(self):
        self.view.refresh()
        self.assertEqual(self.view.skill_pin(HOST), (None, []))
        self.assertEqual(self.pin(A), (A, []))
        self.assertEqual(self.pin(A, vadgr_win_01=B), (B, []))
        self.assertEqual(self.pin(A, vadgr_mac_01=B), (A, []))
        self.assertEqual(self.pin(None, vadgr_mac_01=B), (None, []))

    def test_a_bad_pin_leaves_the_last_good_one_and_says_so(self):
        self.pin(A)
        self.owner_writes("skill-pin", "{", "oops")
        self.view.refresh()
        pin, problems = self.view.skill_pin(HOST)
        self.assertEqual((pin, bool(problems)), (A, True))

    def test_a_pin_that_is_taken_away_is_no_pin(self):
        self.pin(A)
        self.owner_writes("skill-pin", None, "gone")
        self.view.refresh()
        self.assertEqual(self.view.skill_pin(HOST), (None, []))


class OwnerPinTests(ControlCase):
    def run_it(self, *argv, home=None) -> int:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("owner.control.host_homes", lambda: [home] if home else []):
            return owner_pin.main([*argv, "--clone", str(self.control)])

    def shown(self) -> dict:
        return json.loads(git(self.remote, "show", "control:skill-pin").stdout)

    def test_every_host_then_one_then_every_host(self):
        self.assertEqual(self.run_it(A), 0)
        self.assertEqual(self.shown(), {"schema": 1, "every": A, "hosts": {}})
        self.assertEqual(self.run_it(B, "--host", HOST), 0)
        self.assertEqual(self.shown(), {"schema": 1, "every": A, "hosts": {HOST: B}})
        self.assertEqual(self.run_it(B, "--host", "vadgr-linux-01"), 0)
        self.assertEqual(len(self.shown()["hosts"]), 2)
        self.assertEqual(self.run_it(C), 0)
        self.assertEqual(self.shown(), {"schema": 1, "every": C, "hosts": {}})
        self.assertIn("hosts.json", git(self.remote, "ls-tree", "--name-only", "control").stdout)

    def test_the_clone_has_no_default(self):
        # The skill repository holds no control branch, so his clone of the documents is named.
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch("owner.control.host_homes", lambda: []):
            owner_pin.main([A])

    def test_the_same_again_changes_nothing(self):
        self.run_it(A)
        head = git(self.remote, "rev-parse", "control").stdout
        self.assertEqual((self.run_it(A), git(self.remote, "rev-parse", "control").stdout), (0, head))

    def test_what_is_refused(self):
        for argv in (("main",), (A[:12],), (A, "--host", "no-such-host")):
            with self.assertRaises(SystemExit) if argv[0] != A else contextlib.nullcontext():
                self.assertEqual(self.run_it(*argv), 1)
        home = self.tmp / "vadgr"
        home.mkdir()
        (home / "host.json").write_text("{}")
        self.assertEqual(self.run_it(A, home=home), 1)
        self.assertNotIn("skill-pin", git(self.remote, "ls-tree", "--name-only", "control").stdout)

    def test_a_pin_that_cannot_be_read_is_written_anew_for_every_host_only(self):
        self.owner_writes("skill-pin", "{", "oops")
        self.assertEqual(self.run_it(B, "--host", HOST), 1)
        self.assertEqual(self.run_it(B), 0)
        self.assertEqual(self.shown()["every"], B)


if __name__ == "__main__":
    unittest.main()
