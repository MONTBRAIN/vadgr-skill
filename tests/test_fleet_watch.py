import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.support import RemoteCase, discard, git

from commands import register
from commands.probes import Probe
from fleet import beats, watch
from fleet.beats import Beat, Unread
from supervisor import preflight, starts
from supervisor.alive import Phase
from supervisor.state import State

WIN, MAC, STALE = "vadgr-win-01", "vadgr-macos-01", 1200


class BeatTests(RemoteCase):
    def beat(self, host=MAC, phase="running", reason="", **more):
        self.assertIsNone(register.heartbeat(self.remote_url, host, phase, reason, more=more))

    def setUp(self):
        super().setUp()
        self.read = beats.Beats(self.remote_url, self.tmp / "beats.git")

    def test_the_supervisor_reads_the_beats_where_it_writes_them(self):
        # The beat goes to the snapshot store, never to the repository of the ledger.
        from supervisor import process
        from supervisor.config import Config
        store = self.tmp / "store.git"
        git(self.tmp, "init", "-q", "--bare", str(store))
        config = Config(self.remote_url, "control", [], "ORG/vadgr-docs", store.as_uri())
        self.assertIsNone(register.heartbeat(config.store_url, MAC, "running", ""))
        self.assertEqual(set(process.beats_of(self.tmp / "home", config)()), {MAC})

    def test_every_host_and_what_it_said(self):
        self.beat(ticks=7, outside=False, copy="c" * 40, doing={"kind": "own-build", "item": "item-1", "id": "d1", "left_s": 600.0})
        self.beat(WIN, "waiting", "HALT by x: y", outside=True)
        got = self.read()
        self.assertEqual(set(got), {MAC, WIN})
        self.assertEqual((got[MAC].phase, got[MAC].ticks, got[MAC].doing_id, got[MAC].left_s, got[MAC].outside, got[MAC].copy),
                         ("running", 7, "d1", 600.0, False, "c" * 40))
        self.assertEqual((got[WIN].phase, got[WIN].reason, got[WIN].outside, got[WIN].left_s), ("waiting", "HALT by x: y", True, None))

    def test_a_beat_that_says_nothing_new_still_changes(self):
        self.beat()
        one = self.read()[MAC].oid
        with mock.patch.object(register, "datetime") as clock:
            clock.now.return_value = datetime(2030, 1, 1, tzinfo=timezone.utc)
            self.beat()
        self.assertNotEqual(self.read()[MAC].oid, one)

    def test_no_answer_is_no_empty_fleet(self):
        self.beat()
        self.remote.rename(self.tmp / "away.git")
        with self.assertRaises(Unread):
            self.read()

    def test_a_beat_that_cannot_be_read_is_a_host_that_counts(self):
        repo = self.tmp / "bad"
        git(self.tmp, "init", "-q", str(repo))
        for text in ("{", "[]", '{"schema": 2}', '{"schema": 1, "phase": 5, "ticks": "x", "doing": [], "outside": "yes"}',
                     '{"schema": 1, "doing": {"id": "d", "left_s": "x"}}', '{"schema": 1, "doing": {"left_s": 5}}',
                     # A duration that is no number, below zero, or longer than the retirement window.
                     '{"schema": 1, "doing": {"id": "d", "left_s": NaN}}', '{"schema": 1, "doing": {"id": "d", "left_s": 1e308}}',
                     '{"schema": 1, "doing": {"id": "d", "left_s": -1}}', '{"schema": 1, "doing": {"id": "d", "left_s": true}}'):
            (repo / "heartbeat.json").write_text(text)
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=x", "-c", "user.email=x@x.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x")
            git(repo, "push", "-q", "-f", self.remote_url, f"HEAD:refs/vadgr/heartbeat/{MAC}")
            got = self.read()[MAC]
            self.assertEqual((got.outside, got.left_s, got.doing_id, got.ticks), (False, None, "", 0), text)

    def test_a_name_that_is_no_host_is_left_out(self):
        repo = self.tmp / "odd"
        git(self.tmp, "init", "-q", str(repo))
        (repo / "f").write_text("x")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=x", "-c", "user.email=x@x.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x")
        git(repo, "push", "-q", self.remote_url, "HEAD:refs/vadgr/heartbeat/a/b")
        self.assertEqual(self.read(), {})


def beat(n=1, phase="running", reason="", outside=False, ticks=0, doing_id="", left_s=None):
    return Beat(f"{n:040x}", phase, reason, outside, ticks, doing_id, left_s, "c")


class WatchCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-watch-"))
        self.addCleanup(discard, self.home)
        self.now, self.boot, self.n = 1000.0, "boot-1", 100
        self.watch = self.make()

    def make(self):
        return watch.Watch(State(self.home), stale_s=STALE, boot=lambda: self.boot, monotonic=lambda: self.now)

    def look(self, at=0, host=MAC, owes=True, artifact="a1", beats=None, **kw):
        """A look after `at` seconds, at a fresh beat unless one is given."""
        self.now += at
        if beats is None:
            self.n += 1
            beats = {host: beat(self.n, **kw)}
        return self.watch.look(beats, {host: artifact}, {host: owes})[host]

    def steps(self, seconds, every=120, **kw):
        got = None
        while seconds > 0:
            got = self.look(min(every, seconds), **kw)
            seconds -= every
        return got


class StaleTests(WatchCase):
    def same(self, at):
        return self.look(at, beats={MAC: beat(1)})

    def test_by_the_observers_own_looks(self):
        self.assertFalse(self.same(0).stale)
        for _ in range(9):
            self.assertFalse(self.same(120).stale)
        self.assertTrue(self.same(121).stale)

    def test_it_says_when_its_log_started_again(self):
        self.same(0)
        self.assertEqual(self.watch.restarted, "new")
        self.same(120)
        self.assertEqual(self.watch.restarted, "")
        self.same(STALE + 1)
        self.assertEqual(self.watch.restarted, "gap")

    def test_what_a_new_observer_sees_is_not_known_for_one_stale_limit(self):
        self.assertFalse(self.same(0).known)
        self.steps(STALE, beats={MAC: beat(1)})
        self.assertTrue(self.same(1).known)

    def test_it_says_whether_the_phase_counts_now(self):
        self.assertFalse(self.look().outside)
        self.assertTrue(self.look(10, phase="repairing").outside)

    def test_a_host_of_the_map_that_never_beat_grows_stale(self):
        got = self.watch.look({}, {WIN: ""}, {WIN: False})[WIN]
        self.assertFalse(got.stale)
        for _ in range(STALE // 120 + 1):
            self.now += 120
            got = self.watch.look({}, {WIN: ""}, {WIN: False})[WIN]
        self.assertTrue(got.stale)

    def test_a_new_beat_ends_it(self):
        self.steps(STALE + 240, beats={MAC: beat(1)})
        self.assertFalse(self.look(60).stale)

    def test_a_host_whose_beat_is_gone_grows_stale_and_one_never_seen_is_none(self):
        self.look()
        got = None
        for _ in range(12):
            got = self.look(120, beats={})
        self.assertTrue(got.stale)
        self.assertNotIn(WIN, self.watch.look({}, {}, {}))

    def test_an_observer_that_was_away_starts_again(self):
        self.same(0)
        self.same(120)
        self.assertFalse(self.same(STALE + 1).stale)
        for _ in range(9):
            self.assertFalse(self.same(120).stale)
        self.assertTrue(self.same(240).stale)

    def test_another_boot_starts_again(self):
        self.same(0)
        for _ in range(9):
            self.same(120)
        self.boot, self.now, self.watch = "boot-2", 50.0, self.make()
        self.assertFalse(self.same(0).stale)
        self.assertFalse(self.same(130).stale)

    def test_another_boot_whose_clock_is_later_starts_again_too(self):
        self.same(0)
        for _ in range(9):
            self.same(120)
        self.boot, self.watch = "boot-2", self.make()
        self.assertFalse(self.same(130).stale)

    def test_a_restart_of_the_supervisor_in_one_boot_keeps_it(self):
        self.same(0)
        for _ in range(9):
            self.same(120)
        self.watch = self.make()
        self.assertTrue(self.same(130).stale)

    def test_a_log_that_cannot_be_read_starts_again(self):
        self.same(0)
        for _ in range(9):
            self.same(120)
        State(self.home).write_text("observations", "{")
        self.assertFalse(self.same(130).stale)


class SilenceTests(WatchCase):
    def test_it_counts_while_the_host_owes_and_nothing_moves(self):
        self.look()
        self.assertAlmostEqual(self.steps(1200).silent_s, 1200)
        self.assertAlmostEqual(self.steps(600).silent_s, 1800)

    def test_any_artifact_closes_it(self):
        self.look()
        self.steps(1200)
        self.assertEqual(self.look(120, artifact="a2").silent_s, 0)
        self.assertAlmostEqual(self.steps(240, artifact="a2").silent_s, 240)

    def test_owing_nothing_closes_it(self):
        self.look()
        self.steps(1200)
        self.assertEqual(self.look(120, owes=False).silent_s, 0)
        self.assertAlmostEqual(self.look(120).silent_s, 0)
        self.assertAlmostEqual(self.look(120).silent_s, 120)

    def test_a_phase_that_does_not_count_pauses_it(self):
        self.look()
        self.steps(600)
        for kw in ({"phase": "repairing"}, {"phase": "waiting", "reason": "HALT", "outside": True}):
            self.assertAlmostEqual(self.steps(3600, **kw).silent_s, 600, msg=str(kw))
        self.look(0.0)
        self.assertAlmostEqual(self.steps(240).silent_s, 840)

    def test_a_wait_of_the_hosts_own_fault_counts(self):
        self.look(phase="waiting", reason="a backoff")
        self.assertAlmostEqual(self.steps(1200, phase="waiting", reason="a backoff").silent_s, 1200)

    def test_a_gap_in_the_beats_closes_it(self):
        self.look()
        self.steps(1200)
        self.steps(STALE + 240, beats={MAC: beat(5)})
        self.assertEqual(self.look(60).silent_s, 0)

    def test_nothing_is_silent_while_the_beat_is_stale(self):
        self.look()
        self.steps(1200)
        self.assertEqual(self.steps(STALE + 600, beats={MAC: beat(5)}).silent_s, 0)

    def test_a_gap_of_the_observer_closes_it(self):
        self.look()
        self.steps(1200)
        self.assertEqual(self.look(STALE + 1).silent_s, 0)

    def test_a_declared_duration_runs_out_only_while_it_counts(self):
        self.look(doing_id="d1", left_s=1000.0)
        self.assertAlmostEqual(self.steps(600, doing_id="d1", left_s=1.0).declared_left_s, 400)
        self.assertAlmostEqual(self.steps(3600, doing_id="d1", left_s=1.0, phase="repairing").declared_left_s, 400)
        self.look(0.0, doing_id="d1", left_s=1.0)
        self.assertAlmostEqual(self.steps(600, doing_id="d1", left_s=1.0).declared_left_s, -200)

    def test_a_new_declaration_starts_its_own_time(self):
        self.look(doing_id="d1", left_s=100.0)
        self.steps(600, doing_id="d1", left_s=100.0)
        self.assertAlmostEqual(self.look(60, doing_id="d2", left_s=900.0).declared_left_s, 900)
        self.assertIsNone(self.look(60).declared_left_s)

    def test_how_long_it_hides_behind_its_own_phase(self):
        self.look(phase="repairing")
        self.assertAlmostEqual(self.steps(3600, phase="repairing").outside_s, 3600)
        self.assertEqual(self.look(60).outside_s, 0)

    def test_a_tick_that_completed_is_seen(self):
        self.assertEqual(self.look(ticks=3).ticks, 3)
        self.assertEqual(self.look(60, ticks=4).ticks, 4)

    def test_the_hosts_are_apart(self):
        got = self.watch.look({MAC: beat(1), WIN: beat(2)}, {MAC: "a", WIN: "b"}, {MAC: True, WIN: False})
        self.now += 600
        got = self.watch.look({MAC: beat(3), WIN: beat(4)}, {MAC: "a", WIN: "b"}, {MAC: True, WIN: False})
        self.assertEqual((got[MAC].silent_s, got[WIN].silent_s), (600, 0))


class OutsideTests(unittest.TestCase):
    """Which waits are outside the host's own fault, said by the host itself."""

    def test_the_verdicts_of_the_preflight(self):
        from tests.test_supervisor_preflight import stop, verdict
        self.assertFalse(verdict().outside)
        for kw, want in (({"halt": preflight.Halt("x", "y")}, True), ({"enabled": False}, True), ({"quota": (0, 0)}, True),
                         ({"records": [stop("owner")]}, True), ({"records": [stop("budget")]}, True),
                         ({"model": Probe("fail", "no answer")}, True), ({"agent": Probe("fail", "expired")}, False),
                         ({"quota": None}, False), ({"hosts": None}, False), ({"reachable": False}, False)):
            got = verdict(**kw)
            self.assertNotEqual(got.code, 0, kw)
            self.assertEqual(got.outside, want, kw)

    def test_a_usage_limit_is_outside_and_a_failed_start_is_not(self):
        entry = mock.Mock(token="t", boot="b")
        self.assertTrue(starts.judge(entry, None, boot="b", proven=False, preflight_passed=True, log="usage limit reached").outside)
        self.assertFalse(starts.judge(entry, None, boot="b", proven=False, preflight_passed=True, log="").outside)

    def test_a_phase_says_it(self):
        self.assertFalse(Phase("running").outside)
        self.assertTrue(Phase("waiting", "HALT", outside=True).outside)


if __name__ == "__main__":
    unittest.main()


class SentTests(WatchCase):
    """A beat as the supervisor sends it, read and judged as the conductor does."""

    def judged(self, seconds_past_start: float, declared_s: float):
        from fleet.verdicts import verdict
        from ledger.control import DEFAULT_CONSTANTS
        from supervisor import process, ticks
        start = self.now
        doing = ticks.Doing("live-pass", "item-1", start, start + declared_s)
        got = None
        # A beat every two minutes, with no artifact; the first look is at the declaration.
        for at in [0.0, *range(120, int(seconds_past_start) + 1, 120)]:
            self.now = start + at
            self.n += 1
            sent = {"schema": 1, "phase": "running", "doing": process.declared(doing, "t" * 32, self.now)}
            got = self.watch.look({MAC: beats._beat(f"{self.n:040x}", json.dumps(sent))}, {MAC: "a1"}, {MAC: True})[MAC]
        return verdict(got, True, None, False, DEFAULT_CONSTANTS).name

    def test_within_what_it_declared(self):
        self.assertEqual(self.judged(4 * 3600 - 120, 4 * 3600), "healthy")

    def test_a_few_minutes_past_its_declared_end_it_is_still_healthy(self):
        self.assertEqual(self.judged(4 * 3600 + 120, 4 * 3600), "healthy")

    def test_stuck_past_the_grace_after_its_declared_end(self):
        self.assertEqual(self.judged(4 * 3600 + 20 * 60, 4 * 3600), "stuck")

    def test_dead_only_past_the_hung_holder_limit_after_its_declared_end(self):
        self.assertEqual(self.judged(4 * 3600 + 5 * 3600, 4 * 3600), "stuck")
        self.assertEqual(self.judged(4 * 3600 + 7 * 3600, 4 * 3600), "dead")
