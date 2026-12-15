import unittest
from datetime import datetime, timezone
from unittest import mock

from tests.test_effects_run import HOST, HostCase
from tests.test_supervisor_preflight import stop, verdict

from commands.probes import Probe
from commands.view import Halt
from fleet.cannot import Cannot
from supervisor import starts
from supervisor.alive import Phase
from supervisor.preflight import held_stop

NOW, STALE = datetime(2026, 12, 1, 12, tzinfo=timezone.utc), 1200


class KindTests(unittest.TestCase):
    """What each wait would be recorded as."""

    def test_the_preflight(self):
        for kw, want in (({}, ""), ({"halt": Halt("x", "y")}, ""), ({"enabled": False}, ""), ({"records": [stop("owner")]}, ""),
                         ({"records": [stop("budget")]}, ""), ({"quota": (0, 0)}, "usage-limit"), ({"model": Probe("fail", "x")}, "usage-limit"),
                         ({"agent": Probe("fail", "x")}, "cannot-start"), ({"quota": None}, "cannot-start"), ({"reachable": False}, "")):
            self.assertEqual(verdict(**kw).stop, want, kw)

    def test_the_end_of_a_session(self):
        entry = mock.Mock(token="t", boot="b")
        self.assertEqual(starts.judge(entry, None, boot="b", proven=False, preflight_passed=True, log="usage limit reached").stop, "usage-limit")
        self.assertEqual(starts.judge(entry, None, boot="b", proven=False, preflight_passed=True, log="").stop, "")

    def test_a_new_stop_does_not_stop_its_own_host(self):
        for kind in ("usage-limit", "cannot-start"):
            self.assertEqual(verdict(records=[stop(kind)]).code, 0)


class CannotTests(HostCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.cannot = Cannot(self.mine, stale_s=STALE, now=lambda: NOW, monotonic=lambda: self.now)

    def wait(self, stop="cannot-start", seconds=0.0, ticked=False, reason="expired"):
        self.now += seconds
        phase = Phase("running") if stop is None else Phase("waiting", reason, stop=stop)
        return self.cannot.step(phase, ticked)

    def held(self, kind):
        return held_stop(self.mine.records(HOST), kind, NOW)

    def test_past_the_stale_limit_and_once(self):
        self.wait()
        self.wait(seconds=STALE - 1)
        self.assertIsNone(self.held("cannot-start"))
        for _ in range(3):
            self.wait(seconds=60)
        self.assertEqual(self.held("cannot-start")["reason"], "expired")
        self.assertEqual(len([r for r in self.mine.records(HOST) if r.kind == "stop"]), 1)

    def test_a_limit_of_everybody_has_its_own_kind(self):
        self.wait("usage-limit")
        self.wait("usage-limit", STALE + 1)
        self.assertEqual((self.held("cannot-start"), self.held("usage-limit")["state"]), (None, "set"))

    def test_another_cause_starts_its_own_time(self):
        self.wait("usage-limit")
        self.wait("cannot-start", STALE + 1)
        self.assertIsNone(self.held("cannot-start"))
        self.wait("cannot-start", STALE + 1)
        self.assertIsNotNone(self.held("cannot-start"))

    def test_a_wait_of_the_owner_is_none(self):
        self.wait("")
        self.wait("", STALE * 10)
        self.assertEqual([r for r in self.mine.records(HOST) if r.kind == "stop"], [])

    def test_a_session_that_runs_does_not_clear_it_and_a_tick_does(self):
        self.wait()
        self.wait(seconds=STALE + 1)
        self.wait(None, 60)
        self.assertIsNotNone(self.held("cannot-start"))
        self.wait(None, 60, ticked=True)
        self.assertIsNone(self.held("cannot-start"))

    def test_a_run_in_between_starts_the_time_again(self):
        self.wait()
        self.wait(None, STALE - 60)
        self.wait(seconds=120)
        self.assertIsNone(self.held("cannot-start"))

    def test_another_supervisor_clears_what_an_earlier_one_set(self):
        self.wait()
        self.wait(seconds=STALE + 1)
        fresh = Cannot(self.mine, stale_s=STALE, now=lambda: NOW, monotonic=lambda: self.now)
        fresh.step(Phase("running"), True)
        self.assertIsNone(self.held("cannot-start"))

    def test_a_ledger_that_does_not_answer_is_told_and_the_record_stays(self):
        self.remote.rename(self.tmp / "away.git")
        self.wait()
        with mock.patch.object(self.mine, "push", lambda **kw: mock.Mock(value="pending")):
            self.assertIn("pending", self.wait(seconds=STALE + 1))
        self.assertIsNotNone(self.held("cannot-start"))

    def test_new_constants(self):
        self.cannot.stale_s = 10
        self.wait()
        self.wait(seconds=11)
        self.assertIsNotNone(self.held("cannot-start"))


if __name__ == "__main__":
    unittest.main()
