import itertools
import unittest
from dataclasses import replace

from tests.support import RemoteCase

from ledger import lease as L
from ledger.lease import HolderClock, LeaseObserver
from ledger.store import PushOutcome
from supervisor.progress import Facts, shows_progress
from supervisor.renewal import Renewal

STUCK, INTERVAL, SAFETY, TAKEOVER = 5400, 120, 480, 900
IDLE = Facts(state_change_age_s=None, declared_left_s=None, declared_kind="", assignable=False,
             unassigned_at_tick=False, tick_age_s=None, out=False)
MOVING = replace(IDLE, state_change_age_s=10)


class ProgressTests(unittest.TestCase):
    def progress(self, **changes) -> bool:
        return shows_progress(replace(IDLE, **changes), STUCK)

    def test_a_host_that_is_out_shows_none(self):
        for changes in ({"state_change_age_s": 10}, {"declared_left_s": 60, "declared_kind": "own-build"}, {"tick_age_s": 10}):
            self.assertTrue(self.progress(**changes))
            self.assertFalse(self.progress(**changes, out=True))

    def test_nothing_at_all_is_no_progress(self):
        self.assertFalse(self.progress())

    def test_a_state_change_within_the_threshold(self):
        self.assertTrue(self.progress(state_change_age_s=0))
        self.assertTrue(self.progress(state_change_age_s=STUCK))
        self.assertFalse(self.progress(state_change_age_s=STUCK + 1))

    def test_a_declared_duration_that_still_runs(self):
        for kind in ("own-build", "child-pass"):
            self.assertTrue(self.progress(declared_left_s=1, declared_kind=kind))
            self.assertFalse(self.progress(declared_left_s=0, declared_kind=kind))
            self.assertFalse(self.progress(declared_left_s=-5, declared_kind=kind))

    def test_a_declared_duration_of_anything_else_does_not_count(self):
        for kind in ("", "review", "wait", "OWN-BUILD"):
            self.assertFalse(self.progress(declared_left_s=9000, declared_kind=kind), kind)

    def test_an_idle_conductor_keeps_the_role_by_its_ticks(self):
        self.assertTrue(self.progress(tick_age_s=STUCK))
        self.assertFalse(self.progress(tick_age_s=STUCK + 1))

    def test_an_empty_tick_is_no_progress_while_work_is_assignable(self):
        self.assertFalse(self.progress(tick_age_s=0, assignable=True))

    def test_unassigned_work_at_a_completed_tick_beats_everything(self):
        for changes in (dict(state_change_age_s=0), dict(declared_left_s=9000, declared_kind="own-build"),
                        dict(tick_age_s=0)):
            self.assertFalse(self.progress(unassigned_at_tick=True, assignable=True, **changes), changes)

    def test_work_that_became_assignable_during_a_build_waits_for_the_next_tick(self):
        self.assertTrue(self.progress(assignable=True, declared_left_s=100, declared_kind="own-build"))

    def test_every_combination_is_one_of_the_rules(self):
        for change, left, kind, assignable, unassigned, tick in itertools.product(
                (None, 0, STUCK + 1), (None, 0, 5), ("", "own-build"), (False, True), (False, True), (None, 0, STUCK + 1)):
            got = self.progress(state_change_age_s=change, declared_left_s=left, declared_kind=kind,
                                assignable=assignable, unassigned_at_tick=unassigned, tick_age_s=tick)
            want = not unassigned and (change == 0 or (left == 5 and kind == "own-build")
                                       or (not assignable and tick == 0))
            self.assertEqual(got, want, (change, left, kind, assignable, unassigned, tick))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


class RenewalCase(RemoteCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.win = self.host("vadgr-win-01")
        self.mac = self.host("vadgr-macos-01")

    def host(self, name: str, clock=None):
        clock = clock or self.clock
        ledger = self.joined(name, sleep=clock.sleep, monotonic=clock)
        return Renewal(ledger, HolderClock(SAFETY, clock), LeaseObserver(TAKEOVER, clock), interval_s=INTERVAL,
                       stuck_s=STUCK, monotonic=clock)

    def now_of(self, host) -> tuple[int, int]:
        lease = host.ledger.remote_lease()
        return lease.fencing_number, lease.sequence

    def sequence(self) -> int:
        self.mac.ledger.fetch()
        return self.mac.ledger.remote_lease().sequence


class StepTests(RenewalCase):
    def test_the_holder_renews_once_per_interval(self):
        self.assertEqual(self.win.step(MOVING).kind, "renewed")
        self.assertEqual(self.sequence(), 1)
        self.clock.now += INTERVAL - 1
        self.assertEqual(self.win.step(MOVING).kind, "waiting")
        self.assertEqual(self.sequence(), 1)
        self.clock.now += 1
        self.assertEqual(self.win.step(MOVING).kind, "renewed")
        self.assertEqual(self.sequence(), 2)

    def test_a_reboot_renews_before_it_acts(self):
        self.assertFalse(self.win.may_act())
        self.win.step(MOVING)
        self.assertTrue(self.win.may_act())
        again = Renewal(self.win.ledger, HolderClock(SAFETY, self.clock), LeaseObserver(TAKEOVER, self.clock),
                        interval_s=INTERVAL, stuck_s=STUCK, monotonic=self.clock)
        self.assertFalse(again.may_act())
        again.step(MOVING)
        self.assertTrue(again.may_act())

    def test_no_progress_renews_nothing(self):
        self.assertEqual(self.win.step(IDLE).kind, "no-progress")
        self.assertEqual(self.sequence(), 0)
        self.assertFalse(self.win.may_act())
        self.assertEqual(self.win.ledger.pending(), 0)

    def test_another_host_watches(self):
        self.assertEqual(self.mac.step(MOVING).kind, "watching")
        self.assertEqual(self.sequence(), 0)
        self.assertFalse(self.mac.may_act())

    def test_a_takeover_is_lost(self):
        self.win.step(MOVING)
        self.mac.ledger.fetch()
        self.assertIs(L.claim(self.mac.ledger, 1), L.ClaimOutcome.CLAIMED)
        self.clock.now += INTERVAL
        self.assertIn(self.win.step(MOVING).kind, ("lost", "watching"))
        # Its clock alone does not give it the authority back.
        self.assertFalse(self.win.may_act())
        self.clock.now += INTERVAL
        self.assertEqual(self.win.step(MOVING).kind, "watching")

    def test_the_holder_and_a_watcher_look_under_the_lock_of_the_ledger(self):
        # A session that takes the lock clears every lock file of the clone, and its push moves the ref that a look moves.
        for renewal, kind in ((self.win, "renewed"), (self.mac, "watching")):
            with self.subTest(kind=kind):
                ledger, depths = renewal.ledger, []
                fetch = ledger.fetch
                ledger.fetch = lambda: (depths.append(ledger.lock._depth), fetch())
                self.assertEqual(renewal.step(MOVING).kind, kind)
                self.assertEqual(depths[:1], [1])

    def test_an_unreachable_remote_writes_nothing(self):
        self.win.step(MOVING)
        self.remote.rename(self.tmp / "away.git")
        self.clock.now += INTERVAL
        self.assertEqual(self.win.step(MOVING).kind, "unreachable")
        self.assertEqual(self.win.ledger.pending(), 0)
        (self.tmp / "away.git").rename(self.remote)
        self.clock.now += INTERVAL
        self.assertEqual(self.win.step(MOVING).kind, "renewed")

    def test_a_push_that_stays_pending(self):
        self.win.ledger.push = lambda **kw: PushOutcome.PENDING
        self.assertEqual(self.win.step(MOVING).kind, "pending")
        self.assertFalse(self.win.may_act())

    def test_a_conflict_is_told_apart(self):
        self.win.ledger.push = lambda **kw: PushOutcome.UNEXPECTED_CONFLICT
        self.assertEqual(self.win.step(MOVING).kind, "conflict")
        self.assertFalse(self.win.may_act())

    def test_a_conflict_outside_the_lease_writes_no_renewal(self):
        # A forged write to this host's own file, so a merge cannot be clean.
        self.win.ledger.append("event", {"mine": 1})
        forger = self.mac.ledger
        path = forger.clone / "hosts" / "vadgr-win-01" / "records.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("forged" + chr(10), encoding="utf-8")
        forger.commit(["hosts/vadgr-win-01/records.jsonl"], "forged")
        self.assertIs(forger.push(), PushOutcome.PUSHED)
        before = self.win.ledger.pending()
        self.assertEqual(self.win.step(MOVING).kind, "conflict")
        self.assertEqual(self.win.ledger.lease().sequence, 0)
        self.assertGreaterEqual(self.win.ledger.pending(), before)
        self.assertFalse(self.win.may_act())

    def test_local_records_survive_a_lost_lease(self):
        kept = self.win.ledger.append("event", {"x": 1})
        self.mac.ledger.fetch()
        L.claim(self.mac.ledger, 1)
        self.win.step(MOVING)
        self.assertIn(kept.id, [r.id for r in self.win.ledger.records("vadgr-win-01")])

    def test_an_expired_safety_window_ends_the_authority_by_itself(self):
        self.win.step(MOVING)
        self.clock.now += SAFETY - 1
        self.assertTrue(self.win.may_act())
        self.clock.now += 1
        self.assertFalse(self.win.may_act())


class RoleTests(RenewalCase):
    """A host whose skill commit is not proven leaves the role to one whose commit is."""

    def setUp(self):
        super().setUp()
        self.before, self.canary = 1, self.host("vadgr-wsl-01")
        self.win._canary = self.canary._canary = lambda: self.before

    def silence(self, windows, *hosts):
        """The first look of a host only begins its window."""
        for _ in range(windows * TAKEOVER // INTERVAL + 2):
            self.clock.now += INTERVAL
            for host in hosts:
                host.step(IDLE)

    def test_it_does_not_renew_what_it_held_and_does_when_it_is_proven(self):
        self.assertEqual(self.win.step(MOVING).kind, "letting-go")
        self.assertEqual((self.sequence(), self.win.may_act()), (0, False))
        self.before = None
        self.clock.now += INTERVAL
        self.assertEqual(self.win.step(MOVING).kind, "renewed")

    def test_what_it_renewed_before_gives_it_nothing_after(self):
        self.before = None
        self.win.step(MOVING)
        self.assertTrue(self.win.may_act())
        self.before, self.clock.now = 1, self.clock.now + INTERVAL
        self.win.step(MOVING)
        self.assertFalse(self.win.may_act())

    def test_a_proven_host_claims_in_the_first_window_and_the_canary_in_the_second(self):
        self.silence(1, self.canary, self.mac)
        self.assertEqual((self.canary.silent(), self.mac.may_claim(), self.canary.may_claim()), (1, self.now_of(self.mac), None))
        self.silence(1, self.canary)
        self.assertEqual(self.canary.may_claim(), self.now_of(self.canary))

    def test_alone_it_claims_its_own_again_and_renews_that_one(self):
        self.silence(1, self.win)
        self.assertIsNone(self.win.may_claim())
        self.silence(1, self.win)
        self.assertEqual(self.win.may_claim(), self.now_of(self.win))
        self.assertIs(L.claim(self.win.ledger, 1), L.ClaimOutcome.CLAIMED)
        self.clock.now += INTERVAL
        self.assertEqual(self.win.step(MOVING).kind, "renewed")
        self.assertTrue(self.win.may_act())

    def test_after_a_gap_there_was_no_silence(self):
        self.silence(3, self.canary)
        self.assertEqual(self.canary.silent(), 3)
        self.clock.now += 2 * INTERVAL + 1
        self.assertEqual((self.canary.silent(), self.canary.may_claim()), (0, None))


class HandoverTests(RenewalCase):
    def test_may_claim_needs_a_full_window_of_silence(self):
        self.assertIsNone(self.mac.may_claim())
        self.mac.step(IDLE)
        for _ in range(TAKEOVER // INTERVAL):
            self.assertIsNone(self.mac.may_claim())
            self.clock.now += INTERVAL
            self.mac.step(IDLE)
        self.assertIsNone(self.mac.may_claim())     # 840 of the 900 seconds
        self.clock.now += TAKEOVER % INTERVAL
        self.assertEqual(self.mac.may_claim(), self.now_of(self.mac))
        # A look that is too old proves nothing any more.
        self.clock.now += 2 * INTERVAL + 1
        self.assertIsNone(self.mac.may_claim())

    def test_a_renewal_that_another_git_of_this_host_fetched_is_no_silence(self):
        for _ in range(TAKEOVER // INTERVAL + 2):
            self.mac.step(IDLE)
            self.clock.now += INTERVAL
        seen = self.mac.may_claim()
        self.win.step(MOVING)
        self.mac.ledger.fetch()                      # a push of a session fetches, and the observer did not look
        self.assertEqual((self.mac.may_claim(), self.now_of(self.mac)), (seen, (1, 1)))
        self.assertIs(L.claim(self.mac.ledger, *seen), L.ClaimOutcome.LOST)

    def test_the_holder_itself_never_claims(self):
        # It looks all the time, it renews nothing, and a full window passes.
        for _ in range(3 * TAKEOVER // INTERVAL):
            self.clock.now += INTERVAL
            self.win.step(IDLE)
            self.assertIsNone(self.win.may_claim())

    def test_a_renewal_seen_starts_the_window_again(self):
        self.mac.step(IDLE)
        self.clock.now += TAKEOVER - 10
        self.win.step(MOVING)
        self.mac.step(IDLE)
        self.clock.now += 20
        self.assertIsNone(self.mac.may_claim())

    def test_no_progress_hands_the_role_over(self):
        # At every moment, never both: the holder may act and another may claim.
        self.win.step(MOVING)
        self.mac.step(IDLE)
        acted_until = claimed_from = None
        for second in range(0, TAKEOVER + 600, 10):
            self.clock.now += 10
            if second % INTERVAL == 0:
                self.win.step(IDLE)
                self.mac.step(IDLE)
            may, claim = self.win.may_act(), self.mac.may_claim()
            self.assertFalse(may and claim is not None, second)
            acted_until = second if may else acted_until
            claimed_from = second if claim is not None and claimed_from is None else claimed_from
        self.assertIsNotNone(claimed_from)
        self.assertGreater(claimed_from - acted_until, 300)
        self.assertIs(L.claim(self.mac.ledger, *self.mac.may_claim()), L.ClaimOutcome.CLAIMED)

    def test_an_unreachable_observer_never_counts_its_own_outage_as_silence(self):
        self.mac.step(IDLE)
        self.remote.rename(self.tmp / "away.git")
        for _ in range(12):
            self.clock.now += INTERVAL
            self.assertEqual(self.mac.step(IDLE).kind, "unreachable")
        # It saw nothing for longer than the window, and it looked at nothing.
        self.assertIsNone(self.mac.may_claim())
        (self.tmp / "away.git").rename(self.remote)
        self.clock.now += INTERVAL
        self.mac.step(IDLE)
        self.assertIsNone(self.mac.may_claim())
        for _ in range(TAKEOVER // INTERVAL + 1):
            self.clock.now += INTERVAL
            self.mac.step(IDLE)
        self.assertEqual(self.mac.may_claim(), self.now_of(self.mac))


if __name__ == "__main__":
    unittest.main()
