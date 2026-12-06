import json
import threading
import time
import unittest

from tests.support import RemoteCase, git

from commands import register
from supervisor.alive import Phase
from supervisor.heartbeat import Heartbeat, next_due


class Pushes:
    def __init__(self, behave=None):
        self.seen: list[tuple[float, Phase]] = []
        self.behave = behave or (lambda n: None)
        self.lock = threading.Lock()

    def __call__(self, phase: Phase) -> str | None:
        with self.lock:
            self.seen.append((time.monotonic(), phase))
            n = len(self.seen)
        return self.behave(n)


class HeartbeatCase(unittest.TestCase):
    def beat(self, pushes, phase=None, period=0.2) -> Heartbeat:
        hb = Heartbeat(pushes, phase or (lambda: Phase("running")), period)
        self.addCleanup(hb.stop)
        return hb

    def until(self, test, seconds=10):
        deadline = time.monotonic() + seconds
        while not test() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(test())


class TimerTests(HeartbeatCase):
    def test_the_heartbeat_keeps_its_time(self):
        # The arithmetic alone, because a thread on a busy machine has no
        # exact times: at once, then each period, from when it was due.
        self.assertEqual(next_due(100.0, 120, 100.4), 220.0)
        self.assertEqual(next_due(220.0, 120, 221.0), 340.0)

    def test_a_slow_push_does_not_add_up(self):
        due = 0.0
        for n in range(1, 50):
            due = next_due(due, 120, due + 90)
            self.assertEqual(due, 120.0 * n)

    def test_a_push_longer_than_the_period_is_followed_by_one_push_and_no_burst(self):
        due = next_due(0.0, 120, 700.0)
        self.assertEqual(due, 700.0)
        self.assertEqual(next_due(due, 120, 701.0), 820.0)

    def test_the_first_beat_is_at_once_and_the_next_ones_come(self):
        pushes = Pushes()
        hb = self.beat(pushes, period=60)
        hb.start()
        self.until(lambda: len(pushes.seen) == 1)
        hb.stop()
        pushes = Pushes()
        self.beat(pushes, period=0.05).start()
        self.until(lambda: len(pushes.seen) >= 4)

    def test_a_beat_never_comes_before_its_period(self):
        pushes = Pushes()
        self.beat(pushes, period=1).start()
        self.until(lambda: len(pushes.seen) >= 3)
        # Two periods, less what the first one could be late.
        self.assertGreater(pushes.seen[2][0] - pushes.seen[0][0], 1)

    def test_a_failure_is_recorded_and_the_next_one_comes(self):
        pushes = Pushes(lambda n: "refused" if n == 1 else None)
        hb = self.beat(pushes)
        hb.start()
        self.until(lambda: hb.last == "refused")
        self.until(lambda: len(pushes.seen) >= 2 and hb.last is None)

    def test_a_raise_does_not_end_the_timer(self):
        def behave(n):
            if n <= 2:
                raise RuntimeError("broken pipe")

        pushes = Pushes(behave)
        hb = self.beat(pushes)
        hb.start()
        self.until(lambda: hb.last is not None and "broken pipe" in hb.last)
        self.until(lambda: len(pushes.seen) >= 3 and hb.last is None)

    def test_the_phase_is_read_at_each_push(self):
        phases = [Phase("ready"), Phase("running"), Phase("waiting", "HALT")]
        pushes = Pushes()
        hb = self.beat(pushes, lambda: phases[min(len(pushes.seen), 2)])
        hb.start()
        self.until(lambda: len(pushes.seen) >= 3)
        self.assertEqual([p for _, p in pushes.seen[:3]], phases)

    def test_a_phase_that_cannot_be_read_does_not_end_the_timer(self):
        calls = []

        def phase():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("no phase yet")
            return Phase("running")

        pushes = Pushes()
        self.beat(pushes, phase).start()
        self.until(lambda: len(pushes.seen) >= 1)

    def test_beat_now_does_not_wait_for_the_period(self):
        pushes = Pushes()
        hb = self.beat(pushes, period=60)
        hb.start()
        self.until(lambda: len(pushes.seen) == 1)
        hb.beat_now()
        self.until(lambda: len(pushes.seen) == 2)

    def test_stop_is_quick_and_final(self):
        pushes = Pushes()
        hb = self.beat(pushes, period=60)
        hb.start()
        self.until(lambda: len(pushes.seen) == 1)
        hb.stop()
        self.assertFalse(hb.thread.is_alive())
        hb.beat_now()
        time.sleep(0.2)
        self.assertEqual(len(pushes.seen), 1)
        hb.stop()

    def test_a_stuck_push_never_keeps_the_process_alive(self):
        hb = Heartbeat(lambda phase: time.sleep(600), lambda: Phase("running"), 1)
        hb.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        hb.stop(wait_s=0.2)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertTrue(hb.thread.daemon)

    def test_start_twice_is_an_error(self):
        hb = self.beat(Pushes())
        hb.start()
        with self.assertRaises(RuntimeError):
            hb.start()


class RefTests(RemoteCase):
    def test_the_ref_carries_the_nonce_and_the_end(self):
        why = register.heartbeat(self.remote_url, "vadgr-win-01", "waiting", "backoff", nonce="n1",
                                 until="2026-12-01T00:00:00Z")
        self.assertIsNone(why)
        got = json.loads(git(self.remote, "cat-file", "blob", "refs/vadgr/heartbeat/vadgr-win-01:heartbeat.json").stdout)
        self.assertEqual((got["nonce"], got["until"], got["phase"]), ("n1", "2026-12-01T00:00:00Z", "waiting"))


class ApartTests(HeartbeatCase):
    def test_the_heartbeat_never_touches_the_stamp(self):
        import shutil
        import tempfile
        from pathlib import Path

        from commands.machine_lock import host_platform
        from supervisor.alive import Stamp, hung
        from supervisor.loop import Supervisor

        platform, home = host_platform(), Path(tempfile.mkdtemp(prefix="vadgr-apart-"))
        self.addCleanup(shutil.rmtree, home, True)
        s = Supervisor(home, platform)
        self.addCleanup(s.close)
        s.start()
        stamp = Stamp(s.state, s.process, s.nonce, "c")
        stamp.set(Phase("running"))
        before = (home / "supervisor" / "alive").read_bytes()
        pushes = Pushes()
        self.beat(pushes, lambda: stamp.phase).start()
        self.until(lambda: len(pushes.seen) >= 6)
        # The beats go on and the cycle has stopped: that is a hang.
        self.assertEqual((home / "supervisor" / "alive").read_bytes(), before)
        self.assertTrue(hung(home, platform, 0.5))


if __name__ == "__main__":
    unittest.main()
