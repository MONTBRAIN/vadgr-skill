import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from commands.machine_lock import host_platform
from commands.probes import Call
from supervisor import machine as M
from supervisor.machine import Process

PLATFORM = host_platform()


class BootTests(unittest.TestCase):
    def test_boot_id_is_the_systems_own(self):
        first = M.boot_id(PLATFORM)
        self.assertTrue(first)
        self.assertEqual(M.boot_id(PLATFORM), first)

    def test_the_source_of_each_platform(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d, True)
        f = d / "boot_id"
        f.write_text("abc-1" + chr(10), encoding="utf-8")
        for platform in ("linux", "wsl"):
            self.assertEqual(M.boot_id(platform, proc=f), "abc-1")
            self.assertIsNone(M.boot_id(platform, proc=d / "none"))
            f.write_text("", encoding="utf-8")
            self.assertIsNone(M.boot_id(platform, proc=f))
            f.write_text("abc-1" + chr(10), encoding="utf-8")
        run = lambda out: (lambda args, t: Call(0, out, "") if args == ["sysctl", "-n", "kern.bootsessionuuid"]  # noqa: E731
                           else Call(1, "", ""))
        self.assertEqual(M.boot_id("macos", run=run("UUID-1" + chr(10))), "UUID-1")
        self.assertIsNone(M.boot_id("macos", run=run("")))
        self.assertIsNone(M.boot_id("macos", run=lambda a, t: Call(None, "", "absent")))

    def test_an_unknown_platform_is_refused(self):
        with self.assertRaises(ValueError):
            M.boot_id("plan9")


class MacTimeTests(unittest.TestCase):
    def test_the_time_is_one_text_whoever_asks(self):
        # ps writes it in the language and the time zone of who asks, and the launcher has others than a terminal.
        with mock.patch.object(M.probes, "run_tool", return_value=Call(0, "S    Mon Dec 14 20:00:00 2026\n", "")) as asked:
            self.assertEqual(M.started(7, "macos"), "Mon Dec 14 20:00:00 2026")
        self.assertEqual(asked.call_args.args[0][:4], ["/usr/bin/env", "LC_ALL=C", "TZ=UTC", "ps"])


class ProcessTests(unittest.TestCase):
    def child(self) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def test_process_identity(self):
        me = Process.me(PLATFORM)
        self.assertEqual(me.pid, os.getpid())
        self.assertTrue(me.alive(PLATFORM))
        self.assertEqual(Process.me(PLATFORM), me)

    @unittest.skipIf(os.name == "nt", "a process descriptor is a Linux thing")
    def test_a_kernel_with_no_process_descriptor_still_ends_the_process(self):
        # A kernel before 5.3, or WSL 1, refuses pidfd_open.
        p = self.child()
        child = Process(p.pid, M.started(p.pid, PLATFORM), M.boot_id(PLATFORM))

        def refused(pid, flags=0):
            raise OSError(38, "Function not implemented")

        with mock.patch.object(M.os, "pidfd_open", refused, create=True):
            self.assertTrue(M.end(child, PLATFORM, wait_s=10))
        self.assertIsNotNone(p.wait(timeout=10))

    def test_an_unreadable_boot_id_is_no_proof_of_death(self):
        # A session closed, a key released or a worktree swept on an unknown
        # cannot be undone; the next look reads the boot id again.
        me = Process.me(PLATFORM)
        with mock.patch.object(M, "boot_id", lambda platform: None):
            self.assertTrue(me.alive(PLATFORM))
        self.assertFalse(Process(me.pid, me.started, "another boot").alive(PLATFORM))

    def test_a_child_is_alive_until_it_ends(self):
        p = self.child()
        started = M.started(p.pid, PLATFORM)
        self.assertTrue(started)
        child = Process(p.pid, started, M.boot_id(PLATFORM))
        self.assertTrue(child.alive(PLATFORM))
        p.kill()
        p.wait()
        self.assertFalse(child.alive(PLATFORM))
        self.assertIsNone(M.started(p.pid, PLATFORM))

    def test_an_ended_child_that_is_not_reaped_is_not_alive(self):
        # Windows keeps the object while a handle is open, Linux a zombie.
        p = self.child()
        child = Process(p.pid, M.started(p.pid, PLATFORM), M.boot_id(PLATFORM))
        p.kill()
        deadline = time.monotonic() + 10
        while child.alive(PLATFORM) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(child.alive(PLATFORM))

    def test_two_processes_have_their_own_start(self):
        a = self.child()
        time.sleep(1.1)  # the coarsest source counts whole seconds
        b = self.child()
        self.assertNotEqual(M.started(a.pid, PLATFORM), M.started(b.pid, PLATFORM))

    def test_a_recycled_id_is_not_the_same_process(self):
        me = Process.me(PLATFORM)
        self.assertFalse(Process(me.pid, me.started + "1", me.boot).alive(PLATFORM))

    def test_a_process_of_another_boot_is_dead_whatever_its_id(self):
        me = Process.me(PLATFORM)
        self.assertFalse(Process(me.pid, me.started, "another-boot").alive(PLATFORM))

    def test_no_such_process(self):
        for pid in (0, -1, 2 ** 30):
            self.assertIsNone(M.started(pid, PLATFORM), pid)

    def test_it_goes_through_a_file_and_back(self):
        me = Process.me(PLATFORM)
        self.assertEqual(Process.from_dict(me.to_dict()), me)
        for bad in ({}, {"pid": "1", "started": "x", "boot": "y"}, {"pid": 1, "started": 5, "boot": "y"},
                    {"pid": 1, "started": "", "boot": "y"}, {"pid": True, "started": "x", "boot": "y"}, None, []):
            self.assertIsNone(Process.from_dict(bad), bad)

    @unittest.skipUnless(PLATFORM in ("linux", "wsl"), "the kernel's own file")
    def test_a_program_name_with_spaces_and_brackets_is_read(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d, True)  # after the process below ends: cleanups run last first
        target = d / "a) b (c"
        target.symlink_to(sys.executable)
        p = subprocess.Popen([str(target), "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        time.sleep(0.3)
        text = Path(f"/proc/{p.pid}/stat").read_text()
        self.assertIn(") ", text)
        self.assertEqual(M.started(p.pid, PLATFORM), text.rpartition(")")[2].split()[19])


class SupervisorTests(unittest.TestCase):
    """Which processes run the supervisor of a home: whole arguments, never a part of a line."""

    HOME = "/h/vadgr"

    def test_the_arguments_of_a_supervisor(self):
        ok = ["py", "-B", "/h/vadgr/skill/supervisor/process.py", "--home", self.HOME]
        self.assertTrue(M.runs_supervisor(ok, "", self.HOME, "linux"))
        self.assertTrue(M.runs_supervisor(ok + ["--handover", "r", "--old", "{}"], "", self.HOME, "linux"))
        self.assertTrue(M.runs_supervisor(["py", "supervisor/process.py", "--home", self.HOME], "", self.HOME, "linux"))
        for no in (["py", "/s/supervisor/process.py", "--home", "/h/vadgr2"],
                   ["vim", "/h/vadgr/skill/supervisor/process.py"],
                   ["py", "/s/supervisor/other.py", "--home", self.HOME],
                   ["py", "/s/process.py", "--home", self.HOME],
                   ["py", "/s/supervisor/process.py.orig", "--home", self.HOME],
                   ["py", "/s/mysupervisor/process.py", "--home", self.HOME],
                   ["py", "/s/supervisor/process.py", "--old", self.HOME],
                   ["sh", "-c", "py /s/supervisor/process.py --home /h/vadgr"]):
            self.assertFalse(M.runs_supervisor(no, "", self.HOME, "linux"), no)

    def test_the_line_of_a_supervisor(self):
        mac = "/usr/bin/python3 -B /h/vadgr/skill/supervisor/process.py --home /h/vadgr"
        self.assertTrue(M.runs_supervisor(None, mac, self.HOME, "macos"))
        self.assertTrue(M.runs_supervisor(None, mac + " --handover r", self.HOME, "macos"))
        self.assertFalse(M.runs_supervisor(None, mac + "2", self.HOME, "macos"))
        self.assertTrue(M.runs_supervisor(None, "python supervisor/process.py --home /h/vadgr", self.HOME, "macos"))
        self.assertFalse(M.runs_supervisor(None, "python /s/mysupervisor/process.py --home /h/vadgr", self.HOME, "macos"))
        self.assertFalse(M.runs_supervisor(None, "less /h/vadgr/skill/supervisor/process.py", self.HOME, "macos"))
        home = r"D:\vadgr homes\a b\vadgr"
        win = r'"C:\py.exe" -B "D:\vadgr homes\a b\vadgr\skill\supervisor\process.py" --home "D:\vadgr homes\a b\vadgr"'
        self.assertTrue(M.runs_supervisor(None, win, home, "windows"))
        self.assertFalse(M.runs_supervisor(None, win[:-1] + '2"', home, "windows"))
        self.assertFalse(M.runs_supervisor(None, win.replace(r"supervisor\process.py", r"supervisor\x.py"), home, "windows"))

    def test_a_real_process_of_a_longer_home_is_not_this_homes(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        script = tmp / "supervisor" / "process.py"
        script.parent.mkdir()
        script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        home = str(tmp / "vadgr")
        p = subprocess.Popen([sys.executable, "-B", str(script), "--home", home + "2"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        for _ in range(100):
            if p.pid in (M.supervisors(home + "2", PLATFORM) or []):
                break
            time.sleep(0.1)
        self.assertIn(p.pid, M.supervisors(home + "2", PLATFORM))
        self.assertNotIn(p.pid, M.supervisors(home, PLATFORM))


if __name__ == "__main__":
    unittest.main()
