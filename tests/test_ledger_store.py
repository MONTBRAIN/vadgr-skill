import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

from tests.support import FakeClock, RemoteCase, git

from ledger import clone
from ledger import lease as L
from ledger.records import Lease
from ledger.store import LedgerAbsent, LedgerUnreachable, PushOutcome

WORKER = Path(__file__).resolve().parent / "ledger_worker.py"


class CreateAndJoinTests(RemoteCase):
    def test_first_host_creates_and_the_next_joins(self):
        a = self.ledger("vadgr-win-01")
        genesis = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)
        self.assertEqual(a.create_or_join(genesis), "created")
        b = self.ledger("vadgr-macos-01")
        self.assertEqual(b.create_or_join(genesis), "joined")
        self.assertEqual(b.lease(), genesis)
        self.assertEqual(a.lease(), genesis)

    def test_join_without_a_branch_and_without_genesis_is_refused(self):
        with self.assertRaises(LedgerAbsent):
            self.ledger("vadgr-win-01").create_or_join(None)

    def test_every_clone_is_forced_to_disk_and_has_an_identity(self):
        a = self.joined("vadgr-win-01")
        for key, value in clone.settings(a.clone).items():                    # what every library call of git sees
            self.assertEqual(a._git("config", "--get", key).stdout.strip(), value, key)
        self.assertEqual(git(a.clone, "log", "-1", "--format=%an %ae").stdout.strip(), "vadgr-win-01 vadgr-win-01@vadgr.invalid")

    def test_join_again_on_an_existing_clone_is_harmless(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {})
        self.assertEqual(a.create_or_join(None), "joined")
        self.assertEqual(a.pending(), 1)

    def test_first_creation_has_one_winner(self):
        procs = [
            subprocess.Popen(
                [sys.executable, str(WORKER), "create", str(self.tmp / h), h, self.remote_url],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for h in ("vadgr-win-01", "vadgr-macos-01", "vadgr-linux-01")
        ]
        results = []
        for p in procs:
            out, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
            results.append(out.strip())
        self.assertEqual(sorted(results), ["created", "joined", "joined"])
        winner = ("vadgr-win-01", "vadgr-macos-01", "vadgr-linux-01")[results.index("created")]
        roots = {
            git(self.tmp / h, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
            for h in ("vadgr-win-01", "vadgr-macos-01", "vadgr-linux-01")
        }
        self.assertEqual(len(roots), 1)
        self.assertEqual(self.joined("probe").lease().holder, winner)


class AppendAndPushTests(RemoteCase):
    def test_append_commits_one_record_locally(self):
        a = self.joined("vadgr-win-01")
        rec = a.append("event", {"what": "built"})
        self.assertEqual(a.pending(), 1)
        self.assertEqual([r.id for r in a.records("vadgr-win-01")], [rec.id])
        self.assertEqual(self.remote_records("vadgr-win-01"), [])

    def test_append_refuses_a_conductor_kind(self):
        a = self.joined("vadgr-win-01")
        with self.assertRaises(ValueError):
            a.append("assignment", {"item": "x"})
        self.assertEqual(a.pending(), 0)

    def test_push_publishes_the_record(self):
        a = self.joined("vadgr-win-01")
        rec = a.append("event", {})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(a.pending(), 0)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [rec.id])

    def test_rejected_push_keeps_the_record(self):
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        rb = b.append("event", {"from": "b"})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        ra = a.append("event", {"from": "a"})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [ra.id])
        self.assertEqual([r.id for r in self.remote_records("vadgr-macos-01")], [rb.id])

    def test_two_hosts_append_and_push_concurrently(self):
        self.joined("seed", holder="seed")
        count = 25
        procs = [
            subprocess.Popen(
                [sys.executable, str(WORKER), "append", str(self.tmp / h), h, self.remote_url, str(count)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for h in ("vadgr-win-01", "vadgr-macos-01")
        ]
        for p in procs:
            out, err = p.communicate(timeout=600)
            self.assertEqual(p.returncode, 0, err)
            self.assertEqual(out.strip(), "done 0")
        for h in ("vadgr-win-01", "vadgr-macos-01"):
            recs = self.remote_records(h)
            self.assertEqual([r.body["n"] for r in recs], list(range(count)))
            self.assertEqual(len({r.id for r in recs}), count)

    def test_unreachable_remote_is_pending_not_lost(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01", retry_window_s=5, sleep=clock.sleep, monotonic=clock.monotonic)
        rec = a.append("event", {})
        moved = self.remote.with_name("remote-away.git")
        self.remote.rename(moved)
        try:
            self.assertIs(a.push(), PushOutcome.PENDING)
            self.assertGreaterEqual(clock.now, 5)
            self.assertEqual(a.pending(), 1)
            with self.assertRaises(LedgerUnreachable):
                a.fetch()
        finally:
            moved.rename(self.remote)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [rec.id])

    def test_a_conflict_outside_the_lease_is_unexpected_and_keeps_the_record(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        forged = b.clone / "hosts" / "vadgr-win-01" / "records.jsonl"
        with forged.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write('{"forged": true}\n')
        git(b.clone, "commit", "-q", "-am", "forged write")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        mine = a.append("event", {"second": True})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)
        self.assertEqual(a.pending(), 1)
        self.assertIn(mine.id, [r.id for r in a.records("vadgr-win-01")])
        self.assertEqual(git(a.clone, "status", "--porcelain").stdout.strip(), "")

    def test_a_record_that_holds_a_line_separator_stays_one_record(self):
        # Text a person or an agent wrote can hold these; JSON leaves them raw.
        a = self.joined("vadgr-win-01")
        body = {"text": "one\u2028two\u2029three\u0085four"}
        written = a.append("event", body)
        self.assertEqual([r.body for r in a.records("vadgr-win-01")], [body])
        self.assertEqual([r.id for r in a.records("vadgr-win-01")], [written.id])

    def test_a_push_after_a_rebuild_lands_what_it_kept(self):
        # Only the lease needs to know of the rebuild: a caller of its own records sees them land.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        written = a.append("event", {"n": 1})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-win-01")], [written.id])
        self.assertEqual(a.pending(), 0)
        self.assertEqual(a.lease().holder, "vadgr-macos-01")

    def test_a_strict_push_after_a_rebuild_says_the_lease_is_lost(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        self.assertTrue(L.write_renewal(a))
        self.assertIs(L.renew(a, L.HolderClock(480, __import__("time").monotonic)), L.RenewOutcome.LOST)

    def test_a_lost_lease_replays_a_record_that_holds_a_line_separator(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        body = {"text": "one\u2028two"}
        written = a.append("event", body)
        self.assertIs(a.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([(r.id, r.body) for r in self.remote_records("vadgr-win-01")], [(written.id, body)])


class SalvageTests(RemoteCase):
    def damaged(self, host_id="vadgr-macos-01"):
        """A clone that is set aside, and a new one made where it was."""
        old = self.joined(host_id)
        pushed = old.append("event", {"n": 1})
        self.assertIs(old.push(), PushOutcome.PUSHED)
        waiting = old.append("event", {"n": 2})
        aside = old.clone.with_name(old.clone.name + ".damaged-1")
        old.clone.rename(aside)
        new = self.ledger(host_id)
        new.create_or_join(None)
        return new, aside, pushed, waiting

    def test_a_record_that_was_not_pushed_is_back_and_goes_with_the_next_push(self):
        new, aside, pushed, waiting = self.damaged()
        self.assertIsNone(new.salvage(aside))
        self.assertEqual([r.id for r in new.records(new.host_id)], [pushed.id, waiting.id])
        self.assertIs(new.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records(new.host_id)], [pushed.id, waiting.id])
        self.assertIsNone(new.salvage(aside))                       # not twice
        self.assertEqual([r.id for r in new.records(new.host_id)], [pushed.id, waiting.id])

    def test_a_line_with_no_commit_and_a_conductor_record_stay_out(self):
        old = self.joined("vadgr-win-01")                              # the holder of the lease
        kept = old.append("event", {"n": 1})
        L.write_conductor_record(old, "assignment", {"item": "item-1"})
        from ledger.records import Record
        old.write_line(Record.new(old.host_id, "event", {"n": 3}))   # a kill before its commit
        aside = old.clone.with_name(old.clone.name + ".damaged-1")
        old.clone.rename(aside)
        new = self.ledger("vadgr-win-01")
        new.create_or_join(None)
        self.assertIsNone(new.salvage(aside))
        self.assertEqual([r.id for r in new.records(new.host_id)], [kept.id])

    def test_after_a_newer_record_nothing_is_put_back(self):
        # It would roll the state back: the salvage is before any write, or not at all.
        new, aside, pushed, waiting = self.damaged()
        newer = new.append("event", {"n": 9})
        why = new.salvage(aside)
        self.assertIn(aside.name, why or "")
        self.assertEqual([r.id for r in new.records(new.host_id)], [pushed.id, newer.id])

    def test_a_copy_that_cannot_be_read_is_told(self):
        new, aside, pushed, waiting = self.damaged()
        for torn in (aside / ".git").rglob("objects/*/*"):
            torn.chmod(0o644)
            torn.write_bytes(b"torn")
        why = new.salvage(aside)
        self.assertIn(aside.name, why or "")
        self.assertEqual([r.id for r in new.records(new.host_id)], [pushed.id])

    def torn(self, aside, rev):
        name = git(aside, "rev-parse", rev).stdout.strip()
        loose = aside / ".git" / "objects" / name[:2] / name[2:]
        loose.chmod(0o644)
        loose.write_bytes(b"torn")

    def test_a_copy_with_a_torn_tree_is_told(self):
        new, aside, pushed, waiting = self.damaged()
        self.torn(aside, "HEAD^{tree}")
        self.assertIn("cannot be read", new.salvage(aside) or "")

    def test_a_copy_with_torn_records_is_told(self):
        new, aside, pushed, waiting = self.damaged()
        self.torn(aside, "HEAD:hosts/vadgr-macos-01/records.jsonl")
        self.assertIn("cannot be read", new.salvage(aside) or "")

    def test_a_copy_with_no_commit_is_nothing_to_do(self):
        new, aside, pushed, waiting = self.damaged()
        empty = self.tmp / "vadgr-macos-01.damaged-2"
        git(self.tmp, "init", "-q", str(empty))
        self.assertIsNone(new.salvage(empty))
        self.assertEqual([r.id for r in new.records(new.host_id)], [pushed.id])

    def test_a_copy_whose_branch_is_gone_is_told(self):
        # Its log says that it had commits.
        new, aside, pushed, waiting = self.damaged()
        for ref in (aside / ".git" / "refs" / "heads").iterdir():
            ref.unlink()
        (aside / ".git" / "packed-refs").unlink(missing_ok=True)
        self.assertIn(aside.name, new.salvage(aside) or "")

    def test_a_copy_that_git_does_not_open_reads_no_repository_above_it(self):
        new, aside, pushed, waiting = self.damaged()
        outer = self.tmp / "outer"
        outer.mkdir()
        git(outer, "init", "-q")
        git(outer, "-c", "user.name=o", "-c", "user.email=o@vadgr.invalid", "commit", "-q", "--allow-empty", "-m", "outer")
        inside = outer / aside.name
        aside.rename(inside)
        (inside / ".git" / "HEAD").write_bytes(b"")
        self.assertIn(inside.name, new.salvage(inside) or "")

    def test_a_failure_while_it_writes_is_told(self):
        new, aside, pushed, waiting = self.damaged()
        from ledger import gitcmd
        with mock.patch.object(new, "commit", side_effect=gitcmd.GitError(("commit",), None, "disk")):
            self.assertIn(aside.name, new.salvage(aside) or "")

    def test_a_line_that_is_no_record_is_left_out_on_both_sides(self):
        old = self.joined("vadgr-macos-01")
        old.own_file().parent.mkdir(parents=True, exist_ok=True)
        with old.own_file().open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("not a record\n")
        old.commit([old.own_file().relative_to(old.clone).as_posix()], "a torn line")
        self.assertIs(old.push(), PushOutcome.PUSHED)
        waiting = old.append("event", {"n": 2})
        aside = old.clone.with_name(old.clone.name + ".damaged-1")
        old.clone.rename(aside)
        new = self.ledger("vadgr-macos-01")
        new.create_or_join(None)
        self.assertIsNone(new.salvage(aside))
        self.assertIn(waiting.id, [r.id for r in new.records(new.host_id)])

    def test_no_copy_is_nothing_to_do(self):
        new, aside, pushed, waiting = self.damaged()
        self.assertIsNone(new.salvage(None))


if __name__ == "__main__":
    unittest.main()
