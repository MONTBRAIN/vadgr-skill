import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from commands.machine_lock import host_platform
from supervisor import alive as A
from supervisor import machine as M
from supervisor.alive import Phase, Stamp, hung, last_sign
from supervisor.loop import Supervisor
from supervisor.machine import Process

PLATFORM = host_platform()
LIMIT = 1200


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class AliveCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-alive-"))
        self.clock = Clock()
        self.supervisor = Supervisor(self.home, PLATFORM, monotonic=self.clock)

    def tearDown(self):
        self.supervisor.close()
        shutil.rmtree(self.home, ignore_errors=True)

    def stamp(self, **changes) -> Stamp:
        s = self.supervisor
        values = dict(state=s.state, process=s.process, nonce=s.nonce, copy_hash="c" * 8, monotonic=self.clock)
        values.update(changes)
        return Stamp(**values)

    def read(self) -> dict:
        return self.supervisor.state.read("alive")


class StampTests(AliveCase):
    def test_the_stamp_names_the_process_and_its_phase(self):
        self.supervisor.start()
        st = self.stamp()
        st.set(Phase("waiting", "HALT", until=2000.5))
        me = self.supervisor.process
        self.assertEqual(self.read(), {
            "pid": me.pid, "started": me.started, "boot": me.boot, "nonce": self.supervisor.nonce, "copy": "c" * 8,
            "phase": "waiting", "reason": "HALT", "until": 2000.5, "mono": 1000.0})
        self.assertEqual(st.phase, Phase("waiting", "HALT", 2000.5))

    def test_touch_moves_the_time_and_keeps_the_phase(self):
        self.supervisor.start()
        st = self.stamp()
        st.set(Phase("repairing", "clone"))
        self.clock.now += 7
        st.touch()
        self.assertEqual((self.read()["phase"], self.read()["mono"]), ("repairing", 1007.0))

    def test_touch_before_a_phase_is_an_error(self):
        self.supervisor.start()
        with self.assertRaises(RuntimeError):
            self.stamp().touch()

    def test_an_unknown_phase_is_refused(self):
        for name in ("", "Running", "idle", None):
            with self.assertRaises(ValueError):
                Phase(name)
        with self.assertRaises(ValueError):
            Phase("waiting")  # a wait without a reason says nothing
        for name in ("running", "ready", "repairing"):
            Phase(name)

    def test_a_failed_stamp_is_not_the_end_of_the_cycle(self):
        # A reader on Windows can hold the file; the next stamp comes.
        self.supervisor.start()
        st = self.stamp()
        st.set(Phase("running"))
        with mock.patch.object(A.State, "write", side_effect=PermissionError("in use")):
            self.clock.now += 5
            st.touch()
        self.assertEqual(self.read()["mono"], 1000.0)
        st.touch()
        self.assertEqual(self.read()["mono"], 1005.0)


class HungTests(AliveCase):
    def hung(self) -> bool:
        return hung(self.home, PLATFORM, LIMIT, self.clock)

    def test_hung(self):
        self.assertFalse(self.hung())
        self.supervisor.start()
        self.clock.now += LIMIT
        self.assertFalse(self.hung())
        self.clock.now += 1
        self.assertTrue(self.hung())
        st = self.stamp()
        st.set(Phase("running"))
        self.assertFalse(self.hung())
        self.clock.now += LIMIT
        self.assertFalse(self.hung())
        self.clock.now += 1
        self.assertTrue(self.hung())
        st.touch()
        self.assertFalse(self.hung())

    def test_a_leftover_stamp_counts_for_nothing(self):
        self.supervisor.start()
        me = self.supervisor.process
        for other in (dict(process=Process(me.pid + 1, me.started, me.boot)),
                      dict(process=Process(me.pid, "0", me.boot)), dict(process=Process(me.pid, me.started, "old")),
                      dict(nonce="another")):
            self.clock.now += LIMIT + 1
            self.stamp(**other).set(Phase("running"))
            self.assertTrue(self.hung(), other)
            self.assertEqual(last_sign(self.home, PLATFORM), 1000.0)

    def test_a_stamp_from_the_future_of_this_clock_is_not_believed(self):
        self.supervisor.start()
        self.clock.now += LIMIT + 1
        self.stamp(monotonic=Clock(10 ** 9)).set(Phase("running"))
        self.assertTrue(self.hung())

    def test_an_unreadable_stamp_counts_from_the_start(self):
        self.supervisor.start()
        self.stamp().set(Phase("running"))
        for text in ("", "{", '{"mono": "x"}', "[]"):
            (self.home / "supervisor" / "alive").write_text(text, encoding="utf-8")
            self.assertEqual(last_sign(self.home, PLATFORM), 1000.0, text)

    def test_no_living_holder_is_never_hung(self):
        self.supervisor.start()
        self.supervisor.close()
        self.clock.now += 10 * LIMIT
        self.assertFalse(self.hung())
        self.supervisor.state.write("holder", {"pid": 2 ** 30, "started": "1", "boot": M.boot_id(PLATFORM), "mono": 1.0})
        self.assertFalse(self.hung())
        self.assertIsNone(last_sign(self.home, PLATFORM))

    def test_a_sidecar_without_a_time_is_not_judged(self):
        # Written by another version: not knowing is no proof of a hang.
        self.supervisor.start()
        self.supervisor.state.write("holder", self.supervisor.process.to_dict())
        self.clock.now += 10 * LIMIT
        self.assertFalse(self.hung())

    def test_a_sidecar_without_a_time_is_not_judged_by_a_stamp_either(self):
        self.supervisor.start()
        self.stamp().set(Phase("running"))
        self.supervisor.state.write("holder", self.supervisor.process.to_dict())
        self.clock.now += 10 * LIMIT
        self.assertFalse(self.hung())
        self.assertIsNone(last_sign(self.home, PLATFORM))

    def test_a_clock_step_changes_nothing(self):
        self.supervisor.start()
        self.stamp().set(Phase("running"))
        with mock.patch.object(time, "time", lambda: 0.0):
            self.assertFalse(self.hung())
        with mock.patch.object(time, "time", lambda: 10.0 ** 12):
            self.assertFalse(self.hung())


class EndTests(unittest.TestCase):
    def child(self, code="import time; time.sleep(60)") -> tuple[subprocess.Popen, Process]:
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
        return p, Process(p.pid, M.started(p.pid, PLATFORM), M.boot_id(PLATFORM))

    def test_end(self):
        p, named = self.child()
        self.assertTrue(M.end(named, PLATFORM))
        self.assertFalse(named.alive(PLATFORM))
        p.wait(timeout=10)

    def test_an_ended_process_is_ended(self):
        p, named = self.child()
        p.kill()
        p.wait()
        self.assertTrue(M.end(named, PLATFORM))

    def test_a_recycled_id_is_never_hit(self):
        p, named = self.child()
        self.assertTrue(M.end(Process(named.pid, named.started + "0", named.boot), PLATFORM))
        time.sleep(0.3)
        self.assertIsNone(p.poll())

    def test_the_kill_itself_proves_the_start_time(self):
        # As when the id passes to another process after the first look.
        p, named = self.child()
        M._kill(Process(named.pid, named.started + "0", named.boot), PLATFORM)
        time.sleep(0.3)
        self.assertIsNone(p.poll())
        M._kill(named, PLATFORM)
        p.wait(timeout=10)

    def test_a_process_of_another_boot_is_never_hit(self):
        p, named = self.child()
        self.assertTrue(M.end(Process(named.pid, named.started, "another"), PLATFORM))
        time.sleep(0.3)
        self.assertIsNone(p.poll())

    def test_a_process_that_ignores_the_polite_signal(self):
        p, named = self.child("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                              "print('ready', flush=True); time.sleep(60)")
        self.assertEqual(p.stdout.readline().strip(), "ready")
        self.assertTrue(M.end(named, PLATFORM))
        p.wait(timeout=10)

    def test_it_never_ends_itself(self):
        with self.assertRaises(ValueError):
            M.end(Process.me(PLATFORM), PLATFORM)

    def test_a_process_that_does_not_end_is_false(self):
        p, named = self.child()
        with mock.patch.object(M, "_kill", lambda process, platform: None):
            self.assertFalse(M.end(named, PLATFORM, wait_s=0.3))


if __name__ == "__main__":
    unittest.main()
