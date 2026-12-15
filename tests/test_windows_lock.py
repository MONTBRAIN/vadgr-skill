import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from commands import machine_lock, windows_lock
from commands.machine_lock import Holder, MachineLock, read_holder

ROOT = Path(__file__).resolve().parents[1]
MINE = Holder("vadgr-wsl-01", "s1", "W01", "2026-12-12T00:00:00Z", 7)
OTHER = Holder("vadgr-win-01", "s2", "H01", "2026-12-12T00:00:00Z", 8)
# A process of its own that takes the lock, starts a child that outlives it, and waits to be killed.
_HOLDS = """
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from commands import windows_lock
windows_lock.HOME = sys.argv[2]
kept = windows_lock.take("{}")
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], close_fds=False,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print("held" if kept else "busy", child.pid, flush=True)
time.sleep(300)
"""


@unittest.skipUnless(os.name == "nt", "the script is of Windows; the live run takes the same lock from WSL")
class WindowsLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vadgr-winlock-"))
        self.home = self.tmp / "vadgr"
        self.home.mkdir()
        patch = mock.patch.object(windows_lock, "HOME", str(self.home))
        patch.start()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(patch.stop)

    def lock(self, holder=MINE, platform="wsl") -> MachineLock:
        return MachineLock(self.home if platform == "windows" else self.tmp / "never", holder, platform=platform, poll_s=0.02)

    def native(self) -> MachineLock:
        return self.lock(OTHER, "windows")

    def test_it_excludes_the_lock_of_windows_and_names_the_holder(self):
        mine = self.lock()
        self.assertTrue(mine.acquire(timeout_s=0))
        self.assertTrue(mine.held())
        self.assertFalse(self.native().acquire(timeout_s=0))
        self.assertFalse(self.lock().acquire(timeout_s=0))
        self.assertEqual((read_holder(self.home, "windows"), read_holder(self.tmp, "wsl")), (MINE, MINE))
        mine.release()
        self.assertFalse(mine.held())
        self.assertIsNone(read_holder(self.tmp, "wsl"))
        with self.native():
            self.assertFalse(self.lock().acquire(timeout_s=0))
            self.assertEqual(read_holder(self.tmp, "wsl"), OTHER)
        self.assertFalse((self.tmp / "never").exists())

    def test_the_identity_of_the_windows_home_is_read_and_nothing_else(self):
        self.assertIsNone(windows_lock.home_identity())
        (self.home / "host.json").write_text('{"schema": 1, "host_id": "vadgr-win-01", "platform": "windows"}')
        self.assertEqual(windows_lock.home_identity(), {"schema": 1, "host_id": "vadgr-win-01", "platform": "windows"})
        for text in ("{", "[1]", ""):
            (self.home / "host.json").write_text(text)
            self.assertIsNone(windows_lock.home_identity(), text)
        self.assertEqual(windows_lock.holder(), "")

    def test_it_waits_for_the_lock_of_windows(self):
        native, mine = self.native(), self.lock()
        native.acquire()
        mine._sleep = lambda s: native.release() if native.held() else None
        self.assertTrue(mine.acquire(timeout_s=60))
        mine.release()

    def test_the_lock_ends_with_the_process_that_holds_it(self):
        p = subprocess.Popen([sys.executable, "-B", "-c", _HOLDS, str(ROOT), str(self.home)], stdout=subprocess.PIPE, text=True)
        word, child = p.stdout.readline().split()
        try:
            self.assertEqual(word, "held")
            self.assertFalse(self.native().acquire(timeout_s=0))
            p.kill()
            p.wait(20)
            with_child = self.native()
            self.assertTrue(with_child.acquire(timeout_s=20))
            with_child.release()
        finally:
            p.kill()
            subprocess.run(["taskkill", "/F", "/PID", child], capture_output=True)     # it has the pipe open too
            p.communicate()

    def test_an_end_of_the_process_of_windows_is_seen(self):
        mine = self.lock()
        mine.acquire()
        mine._handle.kill()
        mine._handle.wait(20)
        self.assertFalse(mine.held())
        mine.release()
        after = self.native()
        self.assertTrue(after.acquire(timeout_s=20))
        after.release()

    def test_a_reader_never_stops_the_release(self):
        mine = self.lock()
        mine.acquire()
        with open(self.home / machine_lock.HOLDER_FILE, encoding="utf-8"):
            self.assertEqual(read_holder(self.tmp, "wsl"), MINE)
            mine.release()
            handle = machine_lock.open_exclusive(self.home / machine_lock.LOCK_FILE, "windows")
        self.assertIsNotNone(handle)
        machine_lock.close_handle(handle, "windows")

    def test_a_machine_with_no_windows_host_is_an_error_and_gets_no_folder(self):
        self.home.rmdir()
        with self.assertRaises(OSError):
            self.lock().acquire(timeout_s=0)
        self.assertIsNone(read_holder(self.tmp, "wsl"))
        self.assertFalse(self.home.exists())

    def test_a_holder_file_that_cannot_be_written_frees_the_lock(self):
        (self.home / machine_lock.HOLDER_FILE).mkdir()
        with self.assertRaises(OSError):
            self.lock().acquire(timeout_s=0)
        (self.home / machine_lock.HOLDER_FILE).rmdir()
        with self.lock():
            self.assertEqual(read_holder(self.tmp, "wsl"), MINE)


class AnswerTests(unittest.TestCase):
    """What the process of Windows may answer, with one that stands for it."""

    def start(self, code: str, ended: bool = False):
        real, self.made = subprocess.Popen, []

        def popen(args, **kw):
            self.made.append(real([sys.executable, "-c", code], **kw))
            if ended:
                self.made[-1].wait(60)
            return self.made[-1]
        return mock.patch.object(windows_lock.subprocess, "Popen", popen)

    def test_no_answer_in_time_is_an_error_and_ends_it(self):
        start = time.monotonic()
        with self.start("import time; time.sleep(300)"), mock.patch.object(windows_lock, "ANSWER_S", 0.5), \
                self.assertRaises(OSError):
            windows_lock.take("{}")
        self.assertLess(time.monotonic() - start, 60)
        self.assertIsNotNone(self.made[0].poll())

    def test_any_other_answer_is_an_error(self):
        for code in ("pass", "print('error no such disk')", "print('Held')", "raise SystemExit(1)"):
            with self.start(code), self.assertRaises(OSError, msg=code):
                windows_lock.take("{}")
            self.assertIsNotNone(self.made[0].poll(), code)

    def test_one_that_ended_before_it_read_is_an_error(self):
        with self.start("pass", ended=True), self.assertRaisesRegex(OSError, "no answer"):
            windows_lock.take("{}")

    def test_an_answer_in_time_stops_the_clock(self):
        # Or the lock would end under its holder.
        timers, real = [], windows_lock.threading.Timer
        with self.start("print('held', flush=True); input()"), \
                mock.patch.object(windows_lock.threading, "Timer", lambda *a: timers.append(real(*a)) or timers[-1]):
            kept = windows_lock.take("{}")
        self.assertTrue(timers[0].finished.is_set())
        windows_lock.release(kept)

    def test_a_busy_answer_is_no_lock(self):
        with self.start("print('busy')"):
            self.assertIsNone(windows_lock.take("{}"))
        self.assertIsNotNone(self.made[0].poll())

    def test_one_that_does_not_end_is_ended_by_the_release(self):
        with self.start("print('held', flush=True); import time; time.sleep(300)"):
            kept = windows_lock.take("{}")
        self.assertTrue(windows_lock.held(kept))
        with mock.patch.object(windows_lock, "ANSWER_S", 0.5):
            windows_lock.release(kept)
        self.assertFalse(windows_lock.held(kept))

    def test_the_holder_is_told_in_ascii_after_the_folder(self):
        code = "import sys; a = sys.stdin.readline(), sys.stdin.readline(); print('held' if a == (%r, %r) else 'error')"
        text = json.dumps({"cell": "\u00e9"})
        with self.start(code % (windows_lock.HOME + "\n", text + "\n")):
            kept = windows_lock.take(text)
        windows_lock.release(kept)

    def test_the_folder_is_the_one_of_the_machine(self):
        self.assertEqual(windows_lock.HOME, "C:\\vadgr")


if __name__ == "__main__":
    unittest.main()
