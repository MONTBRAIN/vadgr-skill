import os
import stat
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.support import RemoteCase, git

from ledger import gitcmd
from ledger.records import Record
from ledger.store import PushOutcome
from supervisor import snapshot as SN
from supervisor.snapshot import Outcome, SnapshotError, Snapshots, Worktree, newest, ref, take

HOST = "vadgr-win-01"


class TreeCase(RemoteCase):
    def setUp(self):
        super().setUp()
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.path = self.tmp / "work tree"
        git(self.tmp, "clone", "-q", self.origin.as_uri(), str(self.path))
        for key, value in (("user.name", "a"), ("user.email", "a@vadgr.invalid"), ("core.autocrlf", "false"),
                           ("commit.gpgsign", "false")):
            git(self.path, "config", key, value)
        self.write("kept.txt", "kept")
        self.write("changed.txt", "old")
        self.write("gone.txt", "gone")
        self.write("moved.txt", "a file that moves, long enough to be seen as a rename")
        self.write("sub/deep.txt", "deep")
        self.write(".gitignore", "*.log\nbuild/\n")
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "first")
        git(self.path, "checkout", "-q", "-b", "feat/item-1")
        git(self.path, "push", "-q", "-u", "origin", "feat/item-1")
        self.wt = Worktree(self.path, "vadgr", "item-1", "feat/item-1", 3)

    def write(self, name: str, text: str | bytes) -> Path:
        p = self.path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())
        return p

    def in_commit(self, commit: str) -> dict[str, str]:
        out = git(self.path, "ls-tree", "-r", commit).stdout
        return {line.split("\t")[1]: line.split()[0] for line in out.splitlines()}

    def blob(self, commit: str, name: str) -> bytes:
        import subprocess
        return subprocess.run(["git", "cat-file", "blob", f"{commit}:{name}"], cwd=self.path, capture_output=True,
                              check=True).stdout

    def state(self) -> dict:
        files = {}
        for p in sorted(self.path.rglob("*")):
            if p.is_file() and ".git" not in p.relative_to(self.path).parts:
                files[p.relative_to(self.path).as_posix()] = (p.read_bytes(), p.stat().st_mtime_ns)
        return {"files": files, "index": (self.path / ".git" / "index").read_bytes(),
                "head": git(self.path, "rev-parse", "HEAD").stdout,
                "refs": git(self.path, "for-each-ref").stdout, "stash": git(self.path, "stash", "list").stdout,
                "reflog": git(self.path, "reflog", "show", "--all").stdout,
                "git": sorted(p.name for p in (self.path / ".git").iterdir())}


class TakeTests(TreeCase):
    def test_take_holds_every_kind_of_change(self):
        self.write("changed.txt", "new")
        (self.path / "gone.txt").unlink()
        (self.path / "moved.txt").rename(self.path / "renamed.txt")
        self.write("untracked.txt", "u")
        self.write("sub/new/deeper.txt", "d")
        self.write("binary.bin", bytes(range(256)))
        self.write("staged.txt", "s")
        git(self.path, "add", "staged.txt")
        self.write("spa ce and é.txt", "odd name")
        self.write("noise.log", "ignored")
        self.write("build/out.o", "ignored")
        got = take(self.wt, HOST)
        files = self.in_commit(got.commit)
        self.assertEqual(set(files) - {n for n in files if n.startswith('"')},
                         {"kept.txt", "changed.txt", "renamed.txt", "sub/deep.txt", ".gitignore", "untracked.txt",
                          "sub/new/deeper.txt", "binary.bin", "staged.txt"})
        self.assertEqual(sum(n.startswith('"') for n in files), 1)
        self.assertEqual(self.blob(got.commit, "changed.txt"), b"new")
        self.assertEqual(self.blob(got.commit, "binary.bin"), bytes(range(256)))
        self.assertEqual(got.parent, git(self.path, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(git(self.path, "rev-parse", f"{got.commit}^").stdout.strip(), got.parent)
        self.assertEqual(got.left_out, [])

    def test_a_tracked_file_that_is_also_ignored_is_kept(self):
        self.write("forced.log", "tracked on purpose")
        git(self.path, "add", "-f", "forced.log")
        git(self.path, "commit", "-qm", "forced")
        git(self.path, "push", "-q", "origin", "feat/item-1")
        self.write("forced.log", "changed")
        got = take(self.wt, HOST)
        self.assertEqual(self.blob(got.commit, "forced.log"), b"changed")
        self.write("forced.log", "tracked on purpose")
        self.write("changed.txt", "new")
        self.assertIn("forced.log", self.in_commit(take(self.wt, HOST).commit))

    @unittest.skipIf(sys.platform == "win32", "Windows has no executable bit")
    def test_an_executable_stays_one(self):
        p = self.write("run.sh", "#!/bin/sh")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.assertEqual(self.in_commit(take(self.wt, HOST).commit)["run.sh"], "100755")

    def test_take_touches_nothing(self):
        self.write("changed.txt", "new")
        self.write("untracked.txt", "u")
        self.write("staged.txt", "s")
        git(self.path, "add", "staged.txt")
        before = self.state()
        take(self.wt, HOST)
        self.assertEqual(self.state(), before)

    def test_it_works_while_the_session_holds_the_index(self):
        self.write("changed.txt", "new")
        lock = self.path / ".git" / "index.lock"
        lock.write_text("")
        before = self.state()
        got = take(self.wt, HOST)
        self.assertEqual(self.blob(got.commit, "changed.txt"), b"new")
        self.assertEqual(self.state(), before)

    def test_a_file_that_changes_under_git_is_added_again(self):
        # Seen live on Windows on 2026-12-02, while a process rewrote a file of the worktree.
        from unittest import mock
        from ledger import gitcmd
        self.write("changed.txt", "new")
        real, adds = gitcmd.run, []

        def short(times):
            def run(cwd, *args, **kw):
                if "add" in args:
                    adds.append(1)
                    if len(adds) <= times:
                        raise gitcmd.GitError(args, None, "error: short read while indexing changed.txt")
                return real(cwd, *args, **kw)
            return run

        with mock.patch.object(gitcmd, "run", short(0)):
            take(self.wt, HOST)
        self.assertEqual(len(adds), 1)                  # and once when nothing changes under it
        adds.clear()
        with mock.patch.object(gitcmd, "run", short(2)):
            got = take(self.wt, HOST)
        self.assertEqual((len(adds), self.blob(got.commit, "changed.txt")), (3, b"new"))
        adds.clear()
        with mock.patch.object(gitcmd, "run", short(3)), self.assertRaises(SN.SnapshotError):
            take(self.wt, HOST)
        self.assertEqual(len(adds), 3)

        def refused(cwd, *args, **kw):
            if "add" in args:
                adds.append(1)
                raise gitcmd.GitError(args, None, "error: open(\"changed.txt\"): Permission denied")
            return real(cwd, *args, **kw)

        adds.clear()
        with mock.patch.object(gitcmd, "run", refused), self.assertRaises(SN.SnapshotError):
            take(self.wt, HOST)
        self.assertEqual(len(adds), 1)

    def test_it_works_in_a_linked_worktree(self):
        other = self.tmp / "linked"
        git(self.path, "worktree", "add", "-q", "-b", "feat/item-2", str(other))
        (other / "only-here.txt").write_text("x")
        got = take(Worktree(other, "vadgr", "item-2", "feat/item-2", 3), HOST)
        self.assertIn("only-here.txt", self.in_commit(got.commit))

    def test_it_works_with_a_detached_head_and_in_a_merge(self):
        self.write("changed.txt", "ours")
        git(self.path, "commit", "-qam", "ours")
        git(self.path, "checkout", "-q", "-b", "other", "HEAD~1")
        self.write("changed.txt", "theirs")
        git(self.path, "commit", "-qam", "theirs")
        git(self.path, "merge", "feat/item-1", check=False)
        before = self.state()
        got = take(self.wt, HOST)
        self.assertIn(b"<<<<<<<", self.blob(got.commit, "changed.txt"))
        self.assertEqual(self.state(), before)
        git(self.path, "merge", "--abort")
        git(self.path, "checkout", "-q", "--detach")
        self.write("changed.txt", "detached")
        self.assertIsNotNone(take(self.wt, HOST))

    def test_nothing_to_keep(self):
        self.assertIsNone(take(self.wt, HOST))
        self.write("noise.log", "ignored")
        self.assertIsNone(take(self.wt, HOST))

    def test_an_unpushed_commit_is_something(self):
        self.write("changed.txt", "new")
        git(self.path, "commit", "-qam", "not pushed")
        got = take(self.wt, HOST)
        self.assertEqual(got.parent, git(self.path, "rev-parse", "HEAD").stdout.strip())
        git(self.path, "push", "-q", "origin", "feat/item-1")
        self.assertIsNone(take(self.wt, HOST))

    def test_a_branch_never_pushed_is_something(self):
        git(self.path, "checkout", "-q", "-b", "feat/item-3")
        self.write("changed.txt", "new")
        git(self.path, "commit", "-qam", "x")
        self.assertIsNotNone(take(Worktree(self.path, "vadgr", "item-3", "feat/item-3", 3), HOST))

    def test_a_nested_repository_is_named_as_left_out(self):
        inner = self.path / "inner"
        git(self.path, "init", "-q", str(inner))
        (inner / "f").write_text("x")
        for a in (("config", "user.name", "a"), ("config", "user.email", "a@b.invalid"), ("add", "-A"),
                  ("commit", "-q", "-m", "x")):
            git(inner, *a)
        self.assertEqual(take(self.wt, HOST).left_out, ["inner"])

    def test_no_hook_of_the_repository_runs(self):
        for name in ("pre-commit", "post-commit", "commit-msg", "post-index-change"):
            hook = self.path / ".git" / "hooks" / name
            hook.write_text("#!/bin/sh\ntouch ran\nexit 1\n", newline="\n")
            hook.chmod(0o755)
        self.write("changed.txt", "new")
        take(self.wt, HOST)
        self.assertFalse((self.path / "ran").exists())

    def test_the_author_is_the_host(self):
        self.write("changed.txt", "new")
        got = take(self.wt, HOST)
        self.assertEqual(git(self.path, "log", "-1", "--format=%an <%ae>", got.commit).stdout.strip(),
                         f"{HOST} <{HOST}@vadgr.invalid>")

    def test_a_worktree_with_no_commit_or_no_git_is_an_error_and_not_nothing(self):
        empty = self.tmp / "empty"
        git(self.tmp, "init", "-q", str(empty))
        torn = self.tmp / "torn"
        git(self.tmp, "clone", "-q", self.origin.as_uri(), str(torn))
        (torn / ".git" / "HEAD").write_bytes(b"")
        for path in (self.tmp / "absent", self.tmp, empty, torn):
            with self.assertRaises(SN.SnapshotError):
                take(Worktree(path, "r", "i", "b", 1), HOST)


class RunCase(TreeCase):
    NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        self.store = self.tmp / "store.git"
        git(self.tmp, "init", "-q", "--bare", str(self.store))
        self.ledger = self.joined(HOST)
        self.now = self.NOW
        self.secret: str | None = None
        self.held = True
        self.scanned = []

    def scan(self, path, parent, commit):
        self.scanned.append((parent, commit))
        return self.secret

    def snapshots(self) -> Snapshots:
        return Snapshots(self.tmp / "home", self.ledger, self.store.as_uri(), HOST, scan=self.scan,
                         holds=lambda epoch: self.held, interval_s=1800, now=lambda: self.now)

    def refuse(self, yes: bool) -> None:
        """A store that answers and refuses every push, as for an oversize file."""
        hook = self.store / "hooks" / "pre-receive"
        if yes:
            hook.write_bytes(b"#!/bin/sh" + bytes([10]) + b"exit 1" + bytes([10]))
            hook.chmod(0o755)
        else:
            hook.unlink()

    def refs(self) -> dict[str, str]:
        out = git(self.store, "for-each-ref", "--format=%(refname) %(objectname)").stdout
        return dict(line.split() for line in out.splitlines())

    def records(self) -> list[Record]:
        return [r for r in self.remote_records(HOST) if r.kind == "snapshot"]


class RunTests(RunCase):
    def test_a_snapshot_reaches_the_store_and_the_ledger(self):
        self.write("changed.txt", "new")
        out = self.snapshots().run(self.wt)
        self.assertEqual(out.kind, "stored", out)
        name = f"refs/vadgr/wip/vadgr/item-1/feat/item-1/3/{HOST}/0"
        self.assertEqual(self.refs(), {name: out.commit})
        self.assertEqual(ref(self.wt, HOST, 0), name)
        record = self.records()[0]
        self.assertEqual(record.body["commit"], out.commit)
        self.assertEqual((record.body["key"], record.body["slot"]), ("vadgr/item-1/feat/item-1/3", 0))
        self.assertEqual(self.scanned, [(record.body["parent"], out.commit)])

    def test_nothing_stores_nothing(self):
        self.assertEqual(self.snapshots().run(self.wt).kind, "nothing")
        self.assertEqual((self.refs(), self.records(), self.scanned), ({}, [], []))

    def test_work_that_did_not_change_is_stored_once(self):
        """An item can wait for days with its commit pushed and its worktree still."""
        self.write("changed.txt", "v1")
        self.assertEqual(self.snapshots().run(self.wt).kind, "stored")
        there = self.refs(), self.records()
        self.now += timedelta(hours=1)
        s = self.snapshots()
        self.assertEqual((s.due([self.wt]), s.run(self.wt).kind), ([self.wt], "nothing"))
        self.assertEqual((self.refs(), self.records()), there)
        self.assertEqual(s.due([self.wt]), [])                  # the next look is after the interval
        git(self.path, "commit", "-q", "--allow-empty", "-m", "the same files on another commit")
        self.assertEqual(s.run(self.wt).kind, "stored")
        self.write("changed.txt", "v2")
        self.assertEqual(s.run(self.wt).kind, "stored")

    def test_work_that_did_not_change_is_stored_after_a_store_that_refused_it(self):
        self.write("changed.txt", "v1")
        s = self.snapshots()
        s.run(self.wt)
        self.write("changed.txt", "v2")
        self.refuse(True)
        self.assertEqual([s.run(self.wt).kind for _ in range(2)], ["store", "store"])
        self.refuse(False)
        self.assertEqual(s.run(self.wt).kind, "stored")

    def test_the_same_work_is_stored_again_when_a_resume_would_not_find_it(self):
        self.write("changed.txt", "v1")
        s = self.snapshots()
        s.run(self.wt)
        head = git(self.path, "rev-parse", "HEAD").stdout.strip()

        def lost():
            for name in self.refs():
                git(self.store, "update-ref", "-d", name)

        def replaced():                                         # any host can write a ref
            for name in self.refs():
                git(self.path, "push", "-q", self.store.as_uri(), f"+{head}:{name}")

        def a_newer_one_is_there():                             # its push landed, and the answer was lost
            real = gitcmd.run

            def run(cwd, *args, **kw):
                got = real(cwd, *args, **kw)
                if args[0] == "push" and args[-1].startswith("+") and "/wip/" in args[-1]:
                    raise gitcmd.GitError(args, None, "timed out")
                return got
            self.write("changed.txt", "v2")
            with mock.patch("supervisor.snapshot.gitcmd.run", run):
                self.assertEqual(s.run(self.wt).kind, "error")
            self.write("changed.txt", "v1")

        for spoil in (lost, replaced, a_newer_one_is_there):
            spoil()
            self.now += timedelta(hours=1)
            got = s.run(self.wt)
            found = newest(self.ledger.records(HOST), self.refs(), self.wt, HOST)
            self.assertEqual((got.kind, found and found[0]), ("stored", got.commit), spoil.__name__)
            self.assertEqual(git(self.path, "show", f"{got.commit}:changed.txt").stdout, "v1")
            self.assertEqual(s.run(self.wt).kind, "nothing")

    def test_a_store_that_cannot_be_asked_is_told_and_waits(self):
        self.write("changed.txt", "v1")
        s = self.snapshots()
        s.run(self.wt)
        self.now += timedelta(hours=1)
        self.store.rename(self.tmp / "away.git")
        self.assertEqual((s.run(self.wt).kind, s.due([self.wt])), ("store", []))
        self.now += timedelta(hours=1)
        self.assertEqual([key for key, _ in s.failing([self.wt])], [self.wt.key])
        (self.tmp / "away.git").rename(self.store)
        self.assertEqual((s.run(self.wt).kind, s.failing([self.wt])), ("nothing", []))

    def test_the_order_of_run(self):
        self.write("changed.txt", "new")
        self.held = False
        out = self.snapshots().run(self.wt)
        self.assertEqual((out.kind, self.scanned, self.refs(), self.records()), ("epoch", [], {}, []))
        self.held, self.secret = True, "a token in changed.txt"
        out = self.snapshots().run(self.wt)
        self.assertEqual((out.kind, out.why, self.refs(), self.records()), ("secret", "a token in changed.txt", {}, []))
        self.secret = None
        for outcome in (PushOutcome.PENDING, PushOutcome.LEASE_LOST, PushOutcome.UNEXPECTED_CONFLICT):
            real, self.ledger.push = self.ledger.push, lambda o=outcome, **kw: o
            out = self.snapshots().run(self.wt)
            self.ledger.push = real
            self.assertEqual((out.kind, self.refs()), ("ledger", {}))
            self.assertIn(outcome.value, out.why)
        self.store.rename(self.tmp / "store-away.git")
        out = self.snapshots().run(self.wt)
        self.assertEqual(out.kind, "store")
        (self.tmp / "store-away.git").rename(self.store)
        self.assertEqual(self.snapshots().run(self.wt).kind, "stored")

    def test_the_epoch_is_checked_again_after_the_ledger_push(self):
        # The push can take its whole retry window.
        self.write("changed.txt", "new")
        real = self.ledger.push

        def push(**kw):
            self.held = False
            return real(**kw)

        self.ledger.push = push
        out = self.snapshots().run(self.wt)
        self.assertEqual((out.kind, self.refs()), ("epoch", {}))

    def test_the_slots_alternate(self):
        commits = []
        for n in range(4):
            self.write("changed.txt", f"v{n}")
            self.now += timedelta(hours=1)
            commits.append(self.snapshots().run(self.wt).commit)
        self.assertEqual({k[-1]: v for k, v in self.refs().items()}, {"0": commits[2], "1": commits[3]})
        self.assertEqual([r.body["slot"] for r in self.records()], [0, 1, 0, 1])

    def test_a_failed_push_moves_neither_the_slot_nor_the_time(self):
        self.write("changed.txt", "v1")
        s = self.snapshots()
        first = s.run(self.wt)
        self.now += timedelta(hours=1)
        self.write("changed.txt", "v2")
        self.store.rename(self.tmp / "away.git")
        self.assertEqual(s.run(self.wt).kind, "store")
        self.assertEqual(s.due([self.wt]), [])
        (self.tmp / "away.git").rename(self.store)
        self.now += timedelta(hours=1)
        self.assertEqual(s.due([self.wt]), [self.wt])
        second = s.run(self.wt)
        self.assertEqual({k[-1]: v for k, v in self.refs().items()}, {"0": first.commit, "1": second.commit})

    def test_the_slot_survives_a_restart(self):
        self.write("changed.txt", "v1")
        first = self.snapshots().run(self.wt)
        self.write("changed.txt", "v2")
        self.snapshots().run(self.wt)
        self.assertIn(first.commit, self.refs().values())

    def test_a_lost_state_file_never_overwrites_the_newest_stored_one(self):
        self.write("changed.txt", "v1")
        self.snapshots().run(self.wt)
        self.write("changed.txt", "v2")
        second = self.snapshots().run(self.wt)
        (self.tmp / "home" / "supervisor" / "snapshots").unlink()
        self.write("changed.txt", "v3")
        self.snapshots().run(self.wt)
        self.assertIn(second.commit, self.refs().values())

    def test_a_lost_state_file_with_the_newest_one_in_the_first_slot(self):
        for n in range(3):
            self.write("changed.txt", f"v{n}")
            last = self.snapshots().run(self.wt)
        self.assertEqual({k[-1]: v for k, v in self.refs().items()}["0"], last.commit)
        (self.tmp / "home" / "supervisor" / "snapshots").unlink()
        self.write("changed.txt", "v3")
        self.snapshots().run(self.wt)
        self.assertIn(last.commit, self.refs().values())

    def test_a_worktree_error_is_a_reason(self):
        out = self.snapshots().run(Worktree(self.tmp / "absent", "r", "i", "b", 1))
        self.assertEqual(out.kind, "error")
        self.assertTrue(out.why)

    def test_names_that_make_no_ref_are_refused(self):
        for bad in ("", "a..b", "a b", "x/", "/x", "a~1", "-a", "a\\b", "a:b", "@{", "a.lock"):
            with self.assertRaises(ValueError, msg=bad):
                ref(Worktree(self.path, "vadgr", bad, "main", 1), HOST, 0)


class DueTests(RunCase):
    def test_due(self):
        s = self.snapshots()
        self.assertEqual(s.due([self.wt]), [self.wt])
        self.write("changed.txt", "v1")
        s.run(self.wt)
        self.assertEqual(s.due([self.wt]), [])
        self.now = self.NOW + timedelta(seconds=1799)
        self.assertEqual(s.due([self.wt]), [])
        self.now = self.NOW + timedelta(seconds=1800)
        self.assertEqual(s.due([self.wt]), [self.wt])

    def test_a_store_that_refuses_waits_for_the_interval(self):
        # Each cycle would otherwise append a record and push the ledger again.
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        self.assertEqual(s.run(self.wt).kind, "store")
        self.assertEqual((s.due([self.wt]), len(self.records())), ([], 1))
        self.now = self.NOW + timedelta(seconds=1799)
        self.assertEqual(s.due([self.wt]), [])
        self.now = self.NOW + timedelta(seconds=1800)
        self.assertEqual(s.due([self.wt]), [self.wt])
        self.refuse(False)
        out = s.run(self.wt)
        self.assertEqual(out.kind, "stored", out)
        self.assertEqual(self.refs(), {ref(self.wt, HOST, 0): out.commit})

    def test_a_store_that_times_out_waits_for_the_interval(self):
        # The attempt has already appended its record.
        from ledger import gitcmd
        real = gitcmd.run

        def slow_store(cwd, *args, **kw):
            if args[:1] == ("push",) and self.store.as_uri() in args:
                raise gitcmd.GitTimeout(args, None, "timed out")
            return real(cwd, *args, **kw)

        s = self.snapshots()
        self.write("changed.txt", "v1")
        with mock.patch("supervisor.snapshot.gitcmd.run", slow_store):
            self.assertNotEqual(s.run(self.wt).kind, "stored")
        self.assertEqual(s.due([self.wt]), [])

    def test_a_ledger_that_stays_pending_waits_for_the_interval(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        with mock.patch.object(self.ledger, "push", lambda **kw: PushOutcome.PENDING):
            self.assertEqual(s.run(self.wt).kind, "ledger")
        self.assertEqual(s.due([self.wt]), [])

    def test_a_new_commit_after_a_refused_store_gets_its_own_record_in_the_same_slot(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        self.assertEqual(s.run(self.wt).kind, "store")
        self.refuse(False)
        self.write("changed.txt", "v2")
        self.now = self.NOW + timedelta(seconds=1800)
        out = s.run(self.wt)
        self.assertEqual(out.kind, "stored", out)
        self.assertEqual([(r.body["slot"], r.body["commit"] == out.commit) for r in self.records()],
                         [(0, False), (0, True)])

    def test_one_that_fails_for_an_interval_says_so_between_its_attempts_too(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        s.run(self.wt)
        self.assertEqual(s.failing([self.wt]), [])          # one failure can be an outage
        self.now = self.NOW + timedelta(seconds=1799)
        self.assertEqual(s.failing([self.wt]), [])
        self.now = self.NOW + timedelta(seconds=1800)
        s.run(self.wt)
        for later in (1800, 1860, 3 * 86400):
            self.now = self.NOW + timedelta(seconds=later)
            ((key, why),) = self.snapshots().failing([self.wt])      # over a restart too
            self.assertEqual((key, why.partition(" ")[0]), (self.wt.key, "store"))
        self.assertEqual(s.failing([]), [])                 # the worktree is gone
        self.refuse(False)
        self.assertEqual(s.run(self.wt).kind, "stored")
        self.assertEqual(s.failing([self.wt]), [])

    def test_a_ledger_that_cannot_be_reached_is_no_lost_epoch(self):
        def away(worktree):
            raise SnapshotError("the ledger cannot be reached")
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        s.run(self.wt)
        for later in (1800, 3600):
            self.now = self.NOW + timedelta(seconds=later)
            with mock.patch.object(s, "_holds", away):
                self.assertEqual(s.run(self.wt), Outcome("error", "the ledger cannot be reached"))
            ((_, why),) = s.failing([self.wt])
            self.assertIn("store", why)

    def test_the_newest_reason_counts_and_the_first_time(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        s.run(self.wt)
        self.now = self.NOW + timedelta(seconds=1800)
        with mock.patch.object(self.ledger, "push", lambda **kw: PushOutcome.PENDING):
            s.run(self.wt)
        ((_, why),) = s.failing([self.wt])
        self.assertIn("ledger", why)

    def test_one_with_nothing_to_keep_any_more_fails_no_more(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        s.run(self.wt)
        git(self.path, "checkout", "-q", "--", "changed.txt")
        self.now = self.NOW + timedelta(seconds=1800)
        self.assertEqual(s.run(self.wt).kind, "nothing")
        self.assertEqual(s.failing([self.wt]), [])

    def test_one_whose_epoch_is_lost_fails_no_more(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        s.run(self.wt)
        self.now, self.held = self.NOW + timedelta(seconds=1800), False
        self.assertEqual(s.run(self.wt).kind, "epoch")
        self.assertEqual(s.failing([self.wt]), [])

    def test_a_first_failure_in_the_future_is_said_at_once(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        self.refuse(True)
        s.run(self.wt)
        self.now = self.NOW - timedelta(days=1)
        self.assertEqual(len(s.failing([self.wt])), 1)

    def test_a_time_in_the_future_is_due_at_once(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        s.run(self.wt)
        self.now = self.NOW - timedelta(days=3)
        self.assertEqual(s.due([self.wt]), [self.wt])

    def test_another_epoch_and_another_item_have_their_own_time(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        s.run(self.wt)
        other = Worktree(self.path, "vadgr", "item-1", "feat/item-1", 4)
        self.assertEqual(s.due([self.wt, other]), [other])

    def test_one_worktrees_time_survives_anothers(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        s.run(self.wt)
        other = Worktree(self.path, "vadgr", "item-2", "feat/item-1", 3)
        s.run(other)
        self.assertEqual(s.due([self.wt, other]), [])

    def test_an_unreadable_time_is_due(self):
        s = self.snapshots()
        self.write("changed.txt", "v1")
        s.run(self.wt)
        for text in ("", "{", '{"keys": {"vadgr/item-1/feat/item-1/3": {"at": "x"}}}', '{"keys": []}'):
            (self.tmp / "home" / "supervisor" / "snapshots").write_text(text)
            self.assertEqual(s.due([self.wt]), [self.wt], text)

    def test_a_nothing_to_keep_is_looked_at_again_each_time(self):
        s = self.snapshots()
        s.run(self.wt)
        self.assertEqual(s.due([self.wt]), [self.wt])


def rec(commit: str, key="vadgr/item-1/feat/item-1/3", host=HOST, parent="p", slot=0, **body) -> Record:
    return Record(id=commit, host=host, kind="snapshot", at="t",
                  body={"key": key, "slot": slot, "commit": commit, "parent": parent, "left_out": [], **body})


class NewestTests(TreeCase):
    def test_newest(self):
        base = f"refs/vadgr/wip/vadgr/item-1/feat/item-1/3/{HOST}/"
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        records = [rec(a, parent="pa"), rec(b, parent="pb", slot=1), rec(c, parent="pc")]
        pick = lambda refs, rs=records: newest(rs, refs, self.wt, HOST)  # noqa: E731
        self.assertEqual(pick({base + "0": c, base + "1": b}), (c, "pc"))
        self.assertEqual(pick({base + "0": a, base + "1": b}), (b, "pb"))      # c was recorded and never stored
        self.assertIsNone(pick({base + "0": "f" * 40}))                         # a forged ref
        self.assertEqual(pick({base + "0": "f" * 40, base + "1": b}), (b, "pb"))
        self.assertIsNone(pick({}))
        self.assertIsNone(pick({base + "0": c}, []))

    def test_only_this_hosts_this_worktree_and_this_epoch(self):
        a = "a" * 40
        base = f"refs/vadgr/wip/vadgr/item-1/feat/item-1/3/{HOST}/0"
        self.assertIsNone(newest([rec(a, key="vadgr/item-1/feat/item-1/4")], {base: a}, self.wt, HOST))
        self.assertIsNone(newest([rec(a, key="vadgr/item-2/feat/item-1/3")], {base: a}, self.wt, HOST))
        self.assertIsNone(newest([rec(a, host="vadgr-macos-01")], {base: a}, self.wt, HOST))
        other = base.replace(HOST, "vadgr-macos-01")
        self.assertIsNone(newest([rec(a)], {other: a}, self.wt, HOST))
        self.assertIsNone(newest([rec(a)], {base.replace("/3/", "/4/"): a}, self.wt, HOST))

    def test_malformed_and_opaque_records_are_skipped(self):
        a = "a" * 40
        base = f"refs/vadgr/wip/vadgr/item-1/feat/item-1/3/{HOST}/0"
        bad = [rec(a, parent=5), Record(id="x", host=HOST, kind="snapshot", at="t", body={}),
               Record(id="x", host=HOST, kind="event", at="t", body=rec(a).body),
               Record(id="x", host=HOST, kind="snapshot", at="t", body=rec(a).body, opaque=True)]
        for r in bad:
            self.assertIsNone(newest([r], {base: a}, self.wt, HOST))


if __name__ == "__main__":
    unittest.main()
