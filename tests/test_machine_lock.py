import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from commands import machine_lock
from commands.machine_lock import Holder, MachineLock, host_platform, read_holder

WORKER = Path(__file__).resolve().parent / "lock_holder.py"
# WSL's kernel is Linux, so there the suite proves the flock branch.
PLATFORM = "linux" if host_platform() == "wsl" else host_platform()


def holder(name: str) -> Holder:
    return Holder(host_id=name, session="s1", cell="install", started_at="2026-11-30T00:00:00Z", pid=os.getpid())


class LockCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-lock-"))
        self.addCleanup(__import__("shutil").rmtree, self.home, True)
        self.procs = []

    def tearDown(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()
        shutil.rmtree(self.home, ignore_errors=True)

    def lock(self, name: str = "vadgr-win-01", **kwargs) -> MachineLock:
        kwargs.setdefault("poll_s", 0.02)
        return MachineLock(self.home, holder(name), platform=PLATFORM, **kwargs)

    def spawn(self, name: str, mode: str, *extra: str) -> subprocess.Popen:
        p = subprocess.Popen(
            [sys.executable, str(WORKER), str(self.home), PLATFORM, name, mode, *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.procs.append(p)
        return p

    def held_by_process(self, mode: str = "hold") -> tuple[subprocess.Popen, int]:
        p = self.spawn("vadgr-other-01", mode)
        word, child = p.stdout.readline().split()
        self.assertEqual(word, "held")
        return p, int(child)


class MachineLockTests(LockCase):
    def test_second_holder_waits_until_release(self):
        p, _ = self.held_by_process()
        mine = self.lock()
        self.assertFalse(mine.acquire(timeout_s=0.3))
        p.stdin.write("stop\n")
        p.stdin.flush()
        self.assertTrue(mine.acquire(timeout_s=20))
        mine.release()

    def test_two_processes_never_hold_it_at_once(self):
        (self.home / "counter").write_text("0")
        procs = [self.spawn(f"vadgr-race-0{n}", "count", "40") for n in (1, 2)]
        for p in procs:
            out, err = p.communicate(timeout=120)
            self.assertEqual((p.returncode, out.strip()), (0, "done"), err)
        self.assertEqual((self.home / "counter").read_text(), "80")

    def test_lock_is_released_when_the_holder_dies(self):
        p, _ = self.held_by_process()
        p.kill()
        p.wait(timeout=20)
        self.assertEqual(read_holder(self.home, PLATFORM).host_id, "vadgr-other-01")
        mine = self.lock()
        self.assertTrue(mine.acquire(timeout_s=20))
        self.assertEqual(read_holder(self.home, PLATFORM).host_id, "vadgr-win-01")
        mine.release()

    def test_a_child_of_a_killed_holder_does_not_keep_the_lock(self):
        p, child = self.held_by_process("child")
        try:
            p.kill()
            p.wait(timeout=20)
            mine = self.lock()
            self.assertTrue(mine.acquire(timeout_s=20))
            mine.release()
        finally:
            try:
                os.kill(child, signal.SIGTERM)
            except OSError:
                pass

    def test_holder_file_names_the_holder_only_while_held(self):
        mine = self.lock()
        self.assertIsNone(read_holder(self.home, PLATFORM))
        with mine:
            self.assertEqual(read_holder(self.home, PLATFORM), holder("vadgr-win-01"))
        self.assertIsNone(read_holder(self.home, PLATFORM))

    def test_timeout_returns_false(self):
        self.held_by_process()
        mine = self.lock()
        start = time.monotonic()
        self.assertFalse(mine.acquire(timeout_s=0.2))
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(read_holder(self.home, PLATFORM).host_id, "vadgr-other-01")
        with self.assertRaises(RuntimeError):
            mine.release()

    def test_zero_timeout_tries_once(self):
        mine = self.lock(sleep=lambda s: self.fail("slept"))
        self.assertTrue(mine.acquire(timeout_s=0))
        mine.release()

    def test_acquire_twice_is_an_error_not_a_second_hold(self):
        mine = self.lock()
        with mine:
            with self.assertRaises(RuntimeError):
                mine.acquire(timeout_s=0)

    def test_two_locks_in_one_process_exclude_each_other(self):
        with self.lock("vadgr-a-01"):
            self.assertFalse(self.lock("vadgr-b-01").acquire(timeout_s=0))

    def test_a_reader_never_stops_the_release(self):
        mine = self.lock()
        mine.acquire()
        with open(self.home / "machine.holder", encoding="utf-8"):
            mine.release()
            self.assertTrue(self._try_lock_only())

    def _try_lock_only(self) -> bool:
        handle = machine_lock.open_exclusive(self.home / "machine.lock", PLATFORM)
        if handle is None:
            return False
        machine_lock.close_handle(handle, PLATFORM)
        return True

    def test_a_failed_holder_write_frees_the_lock(self):
        mine = self.lock()
        with mock.patch.object(machine_lock, "_write_holder", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                mine.acquire()
        self.assertTrue(self._try_lock_only())
        self.assertTrue(mine.acquire(timeout_s=0))
        mine.release()

    def test_unreadable_holder_file_is_none(self):
        for text in ("", "not json", "[]", '{"host_id": "x"}', '{"host_id": 1, "session": "s", "cell": "c", '
                     '"started_at": "t", "pid": 1}'):
            (self.home / "machine.holder").write_text(text, encoding="utf-8")
            self.assertIsNone(read_holder(self.home, PLATFORM), text)

    def test_the_home_is_created(self):
        home = self.home / "new" / "home"
        lock = MachineLock(home, holder("vadgr-win-01"), platform=PLATFORM)
        with lock:
            self.assertTrue((home / "machine.lock").exists())

    def test_a_wsl_host_takes_the_lock_of_windows_and_never_one_of_its_home(self):
        kept, calls, alive = object(), [], [True]
        answers = iter([None, kept])
        with mock.patch.object(machine_lock.windows_lock, "take", lambda text: calls.append(text) or next(answers)), \
                mock.patch.object(machine_lock.windows_lock, "held", lambda k: k is kept and alive[0]), \
                mock.patch.object(machine_lock.windows_lock, "holder", lambda: calls[0]), \
                mock.patch.object(machine_lock.windows_lock, "release", lambda k: calls.append(k)):
            mine = MachineLock(self.home / "wsl", holder("vadgr-wsl-01"), platform="wsl", sleep=lambda s: None)
            self.assertFalse(mine.held())
            self.assertTrue(mine.acquire(timeout_s=60))
            self.assertTrue(mine.held())
            self.assertEqual(read_holder(self.home, "wsl"), holder("vadgr-wsl-01"))
            alive[0] = False
            self.assertFalse(mine.held())
            mine.release()
        self.assertEqual((len(calls), calls[0] == calls[1], calls[2] is kept), (3, True, True))
        self.assertFalse((self.home / "wsl").exists())

    def test_a_native_lock_is_held_until_its_release(self):
        mine = self.lock()
        self.assertFalse(mine.held())
        with mine:
            self.assertTrue(mine.held())
        self.assertFalse(mine.held())

    def test_an_unknown_platform_is_refused(self):
        with self.assertRaises(ValueError):
            MachineLock(self.home, holder("vadgr-x-01"), platform="plan9")


class HostPlatformTests(unittest.TestCase):
    def test_each_platform_is_recognised(self):
        cases = [("win32", "", "windows"), ("darwin", "", "macos"),
                 ("linux", "6.8.0-48-generic", "linux"),
                 ("linux", "5.15.167.4-microsoft-standard-WSL2", "wsl")]
        for system, kernel, want in cases:
            self.assertEqual(machine_lock._platform_of(system, kernel), want)

    def test_an_unsupported_system_is_refused(self):
        with self.assertRaises(ValueError):
            machine_lock._platform_of("freebsd14", "")


if __name__ == "__main__":
    unittest.main()
