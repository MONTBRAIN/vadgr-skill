import subprocess
import sys
import unittest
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

    def test_a_lost_lease_replays_a_record_that_holds_a_line_separator(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        L.write_renewal(a)
        body = {"text": "one\u2028two"}
        written = a.append("event", body)
        self.assertIs(a.push(), PushOutcome.LEASE_LOST)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual([(r.id, r.body) for r in self.remote_records("vadgr-win-01")], [(written.id, body)])


if __name__ == "__main__":
    unittest.main()
