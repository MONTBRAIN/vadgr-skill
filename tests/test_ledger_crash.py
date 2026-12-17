"""A clone that a kill or a power cut left half way: the commit is the record, and
whatever the working tree, an index lock or a merge in progress holds is not."""

import errno
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import FakeClock, RemoteCase, discard, git

from ledger import gitcmd
from ledger import lease as L
from ledger.lock import LedgerLock
from ledger.records import Lease, Record
from ledger.store import LedgerConflict, LedgerUnreachable, PushOutcome


class HalfWrittenTests(RemoteCase):
    def test_a_conductor_record_killed_before_its_commit_never_lands(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        a.write_line(Record.new(a.host_id, "assignment", {"item": "x"}))      # killed here
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        event = a.append("event", {})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_conductor_record_killed_after_its_lease_write_never_lands_and_never_jams(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        a.write_line(Record.new(a.host_id, "assignment", {"item": "x"}))
        a.write_lease(a.lease().bumped())                                       # killed here
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        event = a.append("event", {})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-macos-01")

    def test_a_truncated_record_file_deletes_nothing_on_the_remote(self):
        a = self.joined("vadgr-win-01")
        kept = [a.append("event", {"n": n}).id for n in range(3)]
        self.assertIs(a.push(), PushOutcome.PUSHED)
        a.own_file().write_bytes(b"")                                           # a power cut
        kept.append(a.append("event", {"n": 3}).id)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], kept)

    def test_a_truncated_lease_file_is_read_from_the_commit(self):
        a = self.joined("vadgr-win-01")
        held = a.lease()
        (a.clone / "lease.json").write_bytes(b"")
        self.assertEqual(a.lease(), held)
        self.assertIs(L.renew(a, L.HolderClock(480, time.monotonic)), L.RenewOutcome.RENEWED)

    def test_a_merge_left_in_progress_does_not_stop_the_next_write(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        a.fetch()
        git(a.clone, "merge", "--no-commit", "--no-ff", "origin/ledger", check=False)                  # killed here
        self.assertTrue((a.clone / ".git" / "MERGE_HEAD").exists())
        event = a.append("event", {})
        self.assertIs(a.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_stale_index_lock_does_not_stop_the_next_write(self):
        a = self.joined("vadgr-win-01")
        (a.clone / ".git" / "index.lock").write_bytes(b"")                     # a git killed mid-write
        event = a.append("event", {})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])


class RebuildTests(RemoteCase):
    def test_an_interrupted_rebuild_loses_no_record(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        ids = [a.append("event", {"n": n}).id for n in range(3)]
        real, commits = a._git, []

        def cut(*args, **kw):
            if args and args[0].startswith("commit"):
                commits.append(args)
                if len(commits) == 2:
                    raise KeyboardInterrupt("a power cut")                   # the process dies; nothing catches it
            return real(*args, **kw)

        with mock.patch.object(a, "_git", cut):
            with self.assertRaises(KeyboardInterrupt):
                a.push()
        self.assertEqual(len(commits), 2)
        self.assertEqual([r.id for r in a.records("vadgr-win-01")][-3:], ids)
        while a.push() is not PushOutcome.PUSHED:
            pass
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], ids)

    def test_a_lost_creation_race_replays_the_records_of_the_loser(self):
        a = self.ledger("vadgr-win-01")
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        with self.assertRaises(Exception):
            a.create_or_join(genesis)                                           # its root never reached the remote
        ids = [a.append("event", {"n": n}).id for n in range(3)]
        hook.unlink()
        self.joined("vadgr-macos-01", holder="vadgr-macos-01")                   # the other host created it
        self.assertEqual(a.create_or_join(genesis), "joined")
        self.assertEqual(a.lease().holder, "vadgr-macos-01")                    # joined at once, not at a later push
        self.assertEqual(a.pending(), 3)
        while a.push() is not PushOutcome.PUSHED:
            pass
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], ids)
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-macos-01")

    def test_a_remote_on_another_history_is_a_lost_lease_and_keeps_the_records(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        other = self.tmp / "other"
        git(self.tmp, "init", "-q", str(other))
        git(other, "checkout", "-q", "-b", "ledger")
        (other / "lease.json").write_text(Lease("vadgr-linux-01", 5, 0, 900).to_json(), encoding="utf-8", newline="\n")
        git(other, "add", "lease.json")
        git(other, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "-m", "another root")
        git(other, "push", "-q", "-f", self.remote_url, "ledger:ledger")
        mine = a.append("event", {"after": True})
        self.assertIs(a.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertIn(mine.id, [r.id for r in self.remote_records("vadgr-win-01")])


class StaleStateTests(RemoteCase):
    """The second review: what a kill leaves behind must never jam or reach out."""

    def test_a_broken_clone_never_touches_the_repository_around_it(self):
        # The parent's name holds the path list separator, which voids a ceiling list.
        for name in ("outer", "out" + os.pathsep + "er"):
            with self.subTest(parent=name):
                self._broken_clone_inside(self.tmp / name)

    def _broken_clone_inside(self, outer: Path):
        git(self.tmp, "init", "-q", str(outer))
        (outer / "work.txt").write_text("mine", encoding="utf-8")
        git(outer, "add", "work.txt")
        git(outer, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "-m", "work")
        (outer / "work.txt").write_text("mine, not committed", encoding="utf-8")
        from ledger.store import Ledger
        a = Ledger(outer / "clone", "vadgr-win-01", self.remote_url)
        (a.clone / ".git").mkdir(parents=True)                                  # a kill during git init
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        self.assertIn(a.create_or_join(genesis), ("created", "joined"))
        self.assertEqual((outer / "work.txt").read_text(encoding="utf-8"), "mine, not committed")
        self.assertNotEqual(git(outer, "config", "--get", "core.fsync", check=False).stdout.strip(), "all")

    def test_a_stale_git_lock_never_jams_the_clone(self):
        other = self.joined("other")
        for n, lock in enumerate(("config.lock", "HEAD.lock", "ORIG_HEAD.lock", "AUTO_MERGE.lock", "packed-refs.lock",
                                  "refs/heads/ledger.lock", "refs/remotes/origin/ledger.lock", "vadgr-rebuild.index.lock")):
            with self.subTest(lock=lock):
                a = self.joined(f"host-{n}")
                (a.clone / ".git" / lock).write_bytes(b"")                      # a kill, or our own timeout kill
                from ledger.store import Ledger
                again = Ledger(a.clone, a.host_id, self.remote_url)              # a restart
                self.assertEqual(again.create_or_join(None), "joined")
                other.append("event", {})
                self.assertIs(other.push(), PushOutcome.PUSHED)                  # so this push must fetch and merge
                event = again.append("event", {})
                self.assertIs(again.push(), PushOutcome.PUSHED)
                self.assertIn(event.id, [r.id for r in self.remote_records(a.host_id)])

    def test_a_kill_between_init_and_the_branch_loses_no_record(self):
        for ending in ("joined", "created"):
            with self.subTest(ending=ending):
                tmp_remote = self.tmp / f"remote-{ending}.git"
                git(self.tmp, "init", "--bare", "-q", str(tmp_remote))
                from ledger.store import Ledger
                a = Ledger(self.tmp / f"k-{ending}", "vadgr-win-01", tmp_remote.as_uri())
                a.clone.mkdir(parents=True)
                git(a.clone, "init", "-q")                                      # killed here, on the default branch
                genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
                away = tmp_remote.with_name(tmp_remote.name + "-away")
                tmp_remote.rename(away)
                try:
                    with self.assertRaises(LedgerUnreachable):
                        a.create_or_join(genesis)
                    ids = [a.append("event", {"n": n}).id for n in range(3)]
                finally:
                    away.rename(tmp_remote)
                if ending == "joined":
                    Ledger(self.tmp / f"o-{ending}", "vadgr-macos-01", tmp_remote.as_uri()).create_or_join(
                        Lease(holder="vadgr-macos-01", fencing_number=1, sequence=0, duration_s=900))
                self.assertEqual(a.create_or_join(genesis), ending)
                while a.push() is not PushOutcome.PUSHED:
                    pass
                probe = Ledger(self.tmp / f"p-{ending}", "probe", tmp_remote.as_uri())
                probe.create_or_join(None)
                self.assertEqual([r.id for r in probe.records("vadgr-win-01")], ids)

    def test_an_empty_head_file_is_made_again(self):
        a = self.ledger("vadgr-win-01")
        a.clone.mkdir(parents=True)
        git(a.clone, "init", "-q")
        (a.clone / ".git" / "HEAD").write_bytes(b"")                          # a power cut in the first init
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        self.assertEqual(a.create_or_join(genesis), "created")

    def test_git_maintenance_runs_only_inside_the_library_call(self):
        # Packed in the foreground, under the ledger lock: never beside it, whatever the host asks.
        given = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "gc.autoDetach", "GIT_CONFIG_VALUE_0": "true",
                 "GIT_CONFIG_KEY_1": "maintenance.autoDetach", "GIT_CONFIG_VALUE_1": "true"}
        with mock.patch.dict(os.environ, given):
            a = self.joined("vadgr-win-01")
            self.assertEqual(a._git("config", "--get", "gc.autoDetach").stdout.strip(), "false")
            self.assertEqual(a._git("config", "--get", "maintenance.autoDetach").stdout.strip(), "false")
            self.assertNotEqual(a._git("config", "--get", "gc.auto", check=False).stdout.strip(), "0")

    def test_a_deposed_first_record_under_an_ignore_rule_never_lands(self):
        ignore = self.tmp / "ignore"
        ignore.write_text("*.jsonl\n", encoding="utf-8")
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": str(ignore)}
        with mock.patch.dict(os.environ, given):
            a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
            a.write_line(Record.new(a.host_id, "assignment", {"item": "x"}))   # its first record, killed here
            self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
            event = a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_records_appended_before_the_first_join_after_a_kill_at_init(self):
        a = self.ledger("vadgr-win-01")
        a.clone.mkdir(parents=True)
        git(a.clone, "init", "-q")                                              # killed here, on the default branch
        ids = [a.append("event", {"n": n}).id for n in range(3)]               # a restart that appends first
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        self.assertEqual(a.create_or_join(genesis), "created")
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], ids)

    def test_host_wide_git_settings_do_not_steer_the_clone(self):
        hooks = self.tmp / "host-hooks"
        hooks.mkdir()
        (hooks / "pre-push").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")   # commits skip hooks anyway
        (hooks / "pre-push").chmod(0o755)
        # A host keeps these in its global config file; every library call of git outranks them.
        host = self.tmp / "host-gitconfig"
        host.write_text(f"[core]\n\thooksPath = {hooks.as_posix()}\n[merge]\n\tff = only\n\tverifySignatures = true\n"
                        "[push]\n\tgpgSign = true\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(host)}):
            a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
            b.append("event", {})
            self.assertIs(b.push(), PushOutcome.PUSHED)
            event = a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)                         # a fetch and a real merge
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_git_settings_given_through_the_environment_do_not_steer_the_clone(self):
        # The environment outranks a clone's config file, but not a setting on the call itself.
        given = {"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "merge.ff", "GIT_CONFIG_VALUE_0": "only",
                 "GIT_CONFIG_KEY_1": "merge.verifySignatures", "GIT_CONFIG_VALUE_1": "true",
                 "GIT_CONFIG_KEY_2": "push.gpgSign", "GIT_CONFIG_VALUE_2": "true"}
        with mock.patch.dict(os.environ, given):
            a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
            b.append("event", {})
            self.assertIs(b.push(), PushOutcome.PUSHED)
            event = a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)                         # a fetch and a real merge
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_host_split_index_does_not_stop_a_write(self):
        given = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.splitIndex", "GIT_CONFIG_VALUE_0": "true",
                 "GIT_CONFIG_KEY_1": "feature.manyFiles", "GIT_CONFIG_VALUE_1": "true"}
        with mock.patch.dict(os.environ, given):
            a = self.joined("vadgr-win-01")
            event = a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_stale_merge_index_does_not_stop_a_merge(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        (a.clone / ".git" / "vadgr-merge.index").write_bytes(b"not an index")   # a kill left it
        event = a.append("event", {})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_kill_between_the_merge_and_its_reset_loses_nothing(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        theirs = b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        mine = a.append("event", {})
        real = a._git

        def cut(*args, **kw):
            if args[:3] == ("reset", "-q", "--hard") and len(args) == 4:
                raise KeyboardInterrupt("killed")
            return real(*args, **kw)

        with mock.patch.object(a, "_git", cut), self.assertRaises(KeyboardInterrupt):
            a.push()
        again = self.ledger("vadgr-win-01")                                    # a restart
        self.assertIs(again.push(), PushOutcome.PUSHED)
        self.assertEqual(git(again.clone, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [mine.id])
        self.assertEqual([r.id for r in self.remote_records("vadgr-macos-01")], [theirs.id])

    def test_a_clone_that_holds_a_symbolic_link_writes_nothing(self):
        # Merged before tips were checked: the clone refuses every write until it is made again.
        a = self.joined("vadgr-win-01")
        target = a.clone / ".git" / "forged-target"
        target.write_text("../../../outside", encoding="utf-8")
        blob = git(a.clone, "hash-object", "-w", str(target)).stdout.strip()
        git(a.clone, "update-index", "--add", "--cacheinfo", f"120000,{blob},hosts/vadgr-win-01/records.jsonl")
        git(a.clone, "commit", "-q", "-m", "a link merged long ago")
        before = git(a.clone, "rev-parse", "HEAD").stdout
        with self.assertRaises(LedgerConflict):
            a.append("event", {})
        self.assertEqual(git(a.clone, "rev-parse", "HEAD").stdout, before)
        self.assertFalse((a.clone / "hosts" / "vadgr-win-01" / "records.jsonl").is_symlink())   # never checked out

    @unittest.skipUnless(os.name == "posix", "an executable bit")
    def test_an_executable_bit_never_reaches_the_ledger(self):
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fileMode", "GIT_CONFIG_VALUE_0": "true"}
        a = self.joined("vadgr-win-01")
        real = a.write_line

        def executable(record):                                                # a file system that reports 777
            real(record)
            os.chmod(a.own_file(), 0o755)

        with mock.patch.dict(os.environ, given), mock.patch.object(a, "write_line", executable):
            a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(git(a.clone, "ls-tree", "HEAD", "hosts/vadgr-win-01/records.jsonl").stdout.split()[0], "100644")

    def test_a_clone_whose_commit_cannot_be_checked_out_is_a_conflict(self):
        # A name too long for any file system: the heal's reset fails, and that is the recovery signal.
        a = self.joined("vadgr-win-01")
        content = a.clone / ".git" / "long-content"
        content.write_text("x" + chr(10), encoding="utf-8")
        blob = git(a.clone, "hash-object", "-w", str(content)).stdout.strip()
        listed = git(a.clone, "ls-tree", "HEAD").stdout + f"100644 blob {blob}\t{'x' * 300}\n"
        tree = subprocess.run(["git", "mktree"], cwd=a.clone, input=listed.encode(), capture_output=True,
                              check=True).stdout.decode().strip()
        commit = git(a.clone, "commit-tree", tree, "-p", "HEAD", "-m", "unreadable").stdout.strip()
        git(a.clone, "update-ref", "refs/heads/ledger", commit)
        with self.assertRaises(LedgerConflict):
            a.append("event", {})

    def test_a_heal_that_times_out_inside_a_push_is_a_failed_round(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01", retry_window_s=30, sleep=clock.sleep, monotonic=clock.monotonic)
        b = self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        a.append("event", {})
        real, resets = a._git, []

        def slow(*args, **kw):
            if args == ("reset", "-q", "--hard", "HEAD"):
                resets.append(args)
                if len(resets) == 2:                                            # the first round's heal
                    (a.clone / ".git" / "index.lock").write_bytes(b"")          # the killed reset held it
                    b.append("event", {})
                    self.assertIs(b.push(), PushOutcome.PUSHED)                  # so the next round must merge
                    raise gitcmd.GitTimeout(args, None, "no answer")
            return real(*args, **kw)

        with mock.patch.object(a, "_git", slow):
            self.assertIs(a.push(), PushOutcome.PUSHED)

    def test_a_global_ignore_rule_does_not_stop_a_write(self):
        ignore = self.tmp / "ignore"
        ignore.write_text("*.jsonl\nlease.json\n", encoding="utf-8")
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": str(ignore)}
        with mock.patch.dict(os.environ, given):
            a = self.joined("vadgr-win-01")
            event = a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_claim_whose_push_landed_unseen_is_claimed_when_tried_again(self):
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        self.assertTrue(L.prepare_claim(b, 1))
        self.assertIs(b.push(), PushOutcome.PUSHED)                             # its answer was lost
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)

    def test_the_identity_variables_of_the_host_do_not_name_the_committer(self):
        given = {"GIT_AUTHOR_NAME": "host", "GIT_AUTHOR_EMAIL": "host@example.invalid",
                 "GIT_COMMITTER_NAME": "host", "GIT_COMMITTER_EMAIL": "host@example.invalid"}
        with mock.patch.dict(os.environ, given):
            a = self.joined("vadgr-win-01")
            a.append("event", {})
        self.assertEqual(git(a.clone, "log", "-1", "--format=%an %ae %cn %ce").stdout.split(),
                         ["vadgr-win-01", "vadgr-win-01@vadgr.invalid"] * 2)

    def test_no_setting_is_written_to_the_clone_config(self):
        # Every write of the config is a lock file a kill can leave; the settings go on each call instead.
        # Git itself still writes the remote's entry once, at `remote add`.
        writes = []
        real = gitcmd.run

        def counted(cwd, *args, **kw):
            if args[:1] == ("config",) and "--get" not in args:
                writes.append(args)
            return real(cwd, *args, **kw)

        with mock.patch.object(gitcmd, "run", counted):
            a = self.joined("vadgr-win-01")
            a.append("event", {})
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(writes, [])

    def test_a_rebuild_after_a_stale_temporary_index_lock(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        event = a.append("event", {})
        (a.clone / ".git" / "vadgr-rebuild.index.lock").write_bytes(b"")
        self.assertIs(a.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_push_that_landed_is_pushed_even_when_the_tracking_ref_cannot_move(self):
        a = self.joined("vadgr-win-01")
        event = a.append("event", {})
        real = a._git

        def stuck(*args, **kw):
            if args[:1] == ("update-ref",) and args[1:2] == ("refs/remotes/origin/ledger",):
                failed = subprocess.CompletedProcess(["git", *args], 128, "", "fatal: cannot lock ref")
                if kw.get("check", True):                                   # as gitcmd.run does
                    raise gitcmd.GitError(args, failed, failed.stderr)
                return failed
            return real(*args, **kw)

        with mock.patch.object(a, "_git", stuck):
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [event.id])

    def test_a_creation_killed_between_add_and_commit_still_joins(self):
        a = self.ledger("vadgr-win-01")
        a.clone.mkdir(parents=True)
        git(a.clone, "init", "-q")
        git(a.clone, "remote", "add", "origin", self.remote_url)
        git(a.clone, "symbolic-ref", "HEAD", "refs/heads/ledger")
        (a.clone / "lease.json").write_text(Lease("vadgr-win-01", 1, 0, 900).to_json(), encoding="utf-8", newline="\n")
        git(a.clone, "add", "lease.json")                                      # killed here
        self.joined("vadgr-macos-01", holder="vadgr-macos-01")
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        self.assertEqual(a.create_or_join(genesis), "joined")
        self.assertEqual(a.lease().holder, "vadgr-macos-01")

    def test_records_written_while_the_remote_was_away_are_joined_later(self):
        a = self.ledger("vadgr-win-01")
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        away = self.remote.with_name("remote-away.git")
        self.remote.rename(away)
        try:
            with self.assertRaises(LedgerUnreachable):
                a.create_or_join(genesis)
            ids = [a.append("event", {"n": n}).id for n in range(3)]
        finally:
            away.rename(self.remote)
        self.joined("vadgr-macos-01", holder="vadgr-macos-01")
        self.assertEqual(a.create_or_join(genesis), "joined")
        while a.push() is not PushOutcome.PUSHED:
            pass
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], ids)

    def test_records_written_while_the_remote_was_away_are_created_with_a_lease(self):
        a = self.ledger("vadgr-win-01")
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        away = self.remote.with_name("remote-away.git")
        self.remote.rename(away)
        try:
            with self.assertRaises(LedgerUnreachable):
                a.create_or_join(genesis)
            ids = [a.append("event", {"n": n}).id for n in range(3)]
        finally:
            away.rename(self.remote)
        self.assertEqual(a.create_or_join(genesis), "created")
        self.assertEqual(self.joined("probe").lease(), genesis)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], ids)

    def test_a_kill_between_the_branch_move_and_the_reset_of_a_rebuild(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        ids = [a.append("event", {"n": n}).id for n in range(2)]
        real = a._git

        def cut(*args, **kw):
            if args[:2] == ("reset", "-q") and args[-1] != "HEAD":
                raise KeyboardInterrupt("a power cut")                       # the process dies; nothing catches it
            return real(*args, **kw)

        with mock.patch.object(a, "_git", cut):
            with self.assertRaises(KeyboardInterrupt):
                a.push()
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], ids)

    def test_a_claim_tried_again_after_the_holder_renewed_is_lost(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01", retry_window_s=5, sleep=clock.sleep, monotonic=clock.monotonic)
        away = self.remote.with_name("remote-away.git")
        with mock.patch.object(b, "fetch", lambda: None):
            self.remote.rename(away)
            try:
                self.assertIs(L.claim(b, 1), L.ClaimOutcome.PENDING)
            finally:
                away.rename(self.remote)
        self.assertIs(L.renew(a, L.HolderClock(480, time.monotonic)), L.RenewOutcome.RENEWED)
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.LOST)
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-win-01")

    def test_credentials_given_through_the_environment_reach_git(self):
        import tempfile
        repo = Path(tempfile.mkdtemp(prefix="vadgr-env-"))
        self.addCleanup(discard, repo)
        git(repo, "init", "-q")
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "!echo given"}
        with mock.patch.dict(os.environ, given):
            seen = gitcmd.run(repo, "config", "--get", "credential.helper", timeout=30, check=False).stdout.strip()
        self.assertEqual(seen, "!echo given")


class MergeFailureTests(RemoteCase):
    def test_a_merge_that_fails_with_no_conflict_is_no_conflict(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01", retry_window_s=5, sleep=clock.sleep, monotonic=clock.monotonic)
        b = self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        a.append("event", {})
        real = a._git

        def failing(*args, **kw):
            if args[:2] == ("read-tree", "-m"):
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: could not write the index")
            return real(*args, **kw)

        with mock.patch.object(a, "_git", failing):
            self.assertIs(a.push(), PushOutcome.PENDING)
        self.assertIs(a.push(), PushOutcome.PUSHED)


    def test_a_merge_that_times_out_is_a_failed_round(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01", retry_window_s=5, sleep=clock.sleep, monotonic=clock.monotonic)
        b = self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        a.append("event", {})
        real = a._git

        def hung(*args, **kw):
            if args[:2] == ("read-tree", "-m"):
                raise gitcmd.GitTimeout(args, None, "no answer")
            return real(*args, **kw)

        with mock.patch.object(a, "_git", hung):
            self.assertIs(a.push(), PushOutcome.PENDING)
        self.assertIs(a.push(), PushOutcome.PUSHED)

    def test_a_lock_left_by_a_timed_out_merge_does_not_stop_the_next_round(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01", retry_window_s=30, sleep=clock.sleep, monotonic=clock.monotonic)
        b = self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        a.append("event", {})
        real, hung = a._git, []

        def once(*args, **kw):
            if args[:2] == ("read-tree", "-m") and not hung:
                hung.append(args)
                (a.clone / ".git" / "vadgr-merge.index.lock").write_bytes(b"")   # the killed git left it
                raise gitcmd.GitTimeout(args, None, "no answer")
            return real(*args, **kw)

        with mock.patch.object(a, "_git", once):
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(len(hung), 1)

    def test_a_lock_left_by_a_timed_out_fetch_does_not_stop_the_next_round(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01", retry_window_s=30, sleep=clock.sleep, monotonic=clock.monotonic)
        b = self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        a.append("event", {})
        real, hung = a._git, []

        def once(*args, **kw):
            if args[:1] == ("fetch",) and not hung:
                hung.append(args)
                lock = a.clone / ".git" / "refs" / "remotes" / "origin" / "ledger.lock"
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.write_bytes(b"")                                          # the killed fetch left it
                raise gitcmd.GitTimeout(args, None, "no answer")
            return real(*args, **kw)

        with mock.patch.object(a, "_git", once):
            self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(len(hung), 1)

    def test_a_lock_inside_the_clone_is_refused(self):
        from ledger.store import Ledger
        clone = self.tmp / "vadgr-win-01"
        for inside in (clone / ".git" / "ledger.lock", clone / "ledger.lock",          # git's folder, or the work tree
                       self.tmp / "other" / ".." / "vadgr-win-01" / "ledger.lock"):    # inside once resolved
            with self.subTest(inside=inside), self.assertRaises(ValueError):
                Ledger(clone, "vadgr-win-01", self.remote_url, lock_path=inside)

    def test_a_host_id_no_platform_can_use_is_refused(self):
        from ledger.store import Ledger
        for bad in ("con", "Vadgr-Win", "ab", "a_b", "vadgr-win-01\n"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Ledger(self.tmp / "clone", bad, self.remote_url)

    @unittest.skipUnless(os.name == "nt", "the Windows path limit")
    def test_a_clone_too_deep_for_windows_paths_is_refused(self):
        # Git's own paths go 85 characters below the clone (a fetch's keep file, gc's packs);
        # Windows stops at 259.
        from ledger.store import Ledger
        base = self.tmp.resolve()
        room = 174 - len(str(base)) - 1
        Ledger(base / ("d" * room), "vadgr-win-01", self.remote_url)           # 174 characters: taken
        with self.assertRaises(ValueError):
            Ledger(base / ("d" * (room + 1)), "vadgr-win-01", self.remote_url)
        with self.assertRaises(ValueError):                                     # a remote ref lock is 31 + the branch
            Ledger(base / ("d" * room), "vadgr-win-01", self.remote_url, branch="b" * 60)

    def test_the_clone_path_is_kept_resolved(self):
        # The length check and every write use one path.
        from ledger.store import Ledger
        led = Ledger(self.tmp / "x" / ".." / "vadgr-win-01", "vadgr-win-01", self.remote_url)
        self.assertEqual(led.clone, (self.tmp / "vadgr-win-01").resolve())

    def test_a_clone_whose_commit_is_missing_is_a_conflict(self):
        a = self.joined("vadgr-win-01")
        head = git(a.clone, "rev-parse", "HEAD").stdout.strip()
        lost = a.clone / ".git" / "objects" / head[:2] / head[2:]
        os.chmod(lost, 0o600)                                                  # git writes objects read-only
        lost.unlink()                                                          # a disk that lost it
        with self.assertRaises(LedgerConflict):
            a.append("event", {})

class SettingsTests(RemoteCase):
    def test_an_emptied_attributes_file_changes_nothing(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        (a.clone / ".git" / "info" / "attributes").write_text("", encoding="utf-8")
        L.write_renewal(a)
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        self.assertIs(L.renew(a, L.HolderClock(480, time.monotonic)), L.RenewOutcome.LOST)
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-macos-01")

    def test_a_clone_killed_before_its_remote_was_added(self):
        a = self.ledger("vadgr-win-01")
        a.clone.mkdir(parents=True)
        git(a.clone, "init", "-q")                                              # killed here
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        self.assertEqual(a.create_or_join(genesis), "created")

    def test_the_environment_names_no_other_repository(self):
        a = self.joined("vadgr-win-01")
        other = self.tmp / "other"
        git(self.tmp, "init", "-q", str(other))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            event = a.append("event", {})
        self.assertEqual([r.id for r in a.records("vadgr-win-01")], [event.id])
        self.assertNotEqual(git(other, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode, 0)


class ClaimAndClockTests(RemoteCase):
    def test_a_claim_tried_again_after_pending_pushes_its_own_claim(self):
        clock = FakeClock()
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01", retry_window_s=5, sleep=clock.sleep, monotonic=clock.monotonic)
        b.fetch()
        away = self.remote.with_name("remote-away.git")
        real_fetch = b.fetch
        with mock.patch.object(b, "fetch", lambda: None):                       # its view of the remote is current
            self.remote.rename(away)
            try:
                self.assertIs(L.claim(b, 1), L.ClaimOutcome.PENDING)
            finally:
                away.rename(self.remote)
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        real_fetch()
        self.assertEqual((b.remote_lease().holder, b.remote_lease().fencing_number), ("vadgr-macos-01", 2))

    def test_the_holder_counts_from_before_its_push(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01")
        holder = L.HolderClock(150, clock.monotonic)
        real = a.push

        def slow(**kw):
            clock.now += 100
            return real(**kw)

        with mock.patch.object(a, "push", slow):
            self.assertIs(L.renew(a, holder), L.RenewOutcome.RENEWED)
        clock.now += 60
        self.assertFalse(holder.may_act())                                      # 160 s since the push began


class LockTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.path = Path(tempfile.mkdtemp(prefix="vadgr-lock-")) / "ledger.lock"
        self.addCleanup(discard, self.path.parent)

    def test_a_second_thread_waits_for_the_first(self):
        lock = LedgerLock(self.path)
        inside, entered, left = threading.Event(), [], []

        def first():
            with lock:
                inside.set()
                time.sleep(0.5)
                left.append(time.monotonic())

        def second():
            inside.wait(5)
            with lock:
                entered.append(time.monotonic())

        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(entered), 1)
        self.assertGreaterEqual(entered[0], left[0])

    def test_one_thread_may_enter_again(self):
        lock = LedgerLock(self.path)
        with lock:
            with lock:
                pass

    @unittest.skipUnless(os.name == "nt", "the Windows lock call")
    def test_a_lock_error_that_is_not_contention_is_raised(self):
        import msvcrt
        with mock.patch.object(msvcrt, "locking", side_effect=[OSError(errno.EBADF, "bad file"), RuntimeError("looped")]):
            with self.assertRaises(OSError):
                LedgerLock(self.path).__enter__()


def _alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x00100000, False, pid)        # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0          # 0: it has ended
    finally:
        kernel.CloseHandle(handle)


class TimeoutTests(unittest.TestCase):
    def test_a_hung_helper_does_not_outlive_the_timeout(self):
        import tempfile
        repo = Path(tempfile.mkdtemp(prefix="vadgr-hang-"))
        self.addCleanup(discard, repo)
        git(repo, "init", "-q")
        pid_file = repo / "helper.pid"
        helper = repo / "helper.py"
        helper.write_text("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(30)\n",
                          encoding="utf-8")
        python = Path(sys.executable).as_posix()
        start = time.monotonic()
        with self.assertRaises(gitcmd.GitTimeout):
            gitcmd.run(repo, "-c", f"alias.hang=!'{python}' '{helper.as_posix()}' '{pid_file.as_posix()}'", "hang", timeout=3)
        self.assertLess(time.monotonic() - start, 15)
        pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 3
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(_alive(pid))                              # the helper ended too, not only git


class EndOfAGitTests(unittest.TestCase):
    def test_a_group_that_has_ended_is_no_error(self):
        # A Mac answers for a group whose processes have all ended that it may not be signalled.
        for said in (ProcessLookupError(), PermissionError()):
            ended = mock.Mock(pid=7)
            with mock.patch.object(gitcmd.os, "name", "posix"), mock.patch.object(gitcmd.os, "killpg", side_effect=said, create=True), \
                    mock.patch.object(gitcmd.signal, "SIGKILL", 9, create=True):
                gitcmd._end_tree(ended)
            ended.kill.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
