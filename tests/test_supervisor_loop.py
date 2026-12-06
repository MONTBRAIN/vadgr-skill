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
from supervisor import loop as L
from supervisor import machine as M
from supervisor.loop import CannotBeNamed, Supervisor, holder, holder_alive, is_current
from supervisor.machine import Process

PLATFORM = host_platform()
HOLDER = Path(__file__).resolve().parent / "supervisor_holder.py"


class LoopCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-loop-"))
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()
        shutil.rmtree(self.home, ignore_errors=True)

    def spawn(self, mode: str) -> tuple[subprocess.Popen, dict]:
        p = subprocess.Popen([sys.executable, str(HOLDER), mode, str(self.home), PLATFORM], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p, json.loads(p.stdout.readline())

    def supervisor(self) -> Supervisor:
        s = Supervisor(self.home, PLATFORM)
        self.addCleanup(s.close)
        return s

    def files(self) -> dict[str, bytes]:
        folder = self.home / "supervisor"
        return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.exists() else {}


class StartTests(LoopCase):
    def test_start_and_close(self):
        s = self.supervisor()
        self.assertTrue(s.start())
        self.assertEqual(holder(self.home), s.process)
        self.assertTrue(holder_alive(self.home, PLATFORM))
        self.assertTrue(is_current(self.home, s.nonce))
        s.close()
        self.assertIsNone(holder(self.home))
        self.assertFalse(holder_alive(self.home, PLATFORM))
        self.assertTrue(is_current(self.home, s.nonce))

    def test_the_start_order(self):
        seen = []
        real_open, real_text = L.open_exclusive, L.State.write_text

        def opened(path, platform):
            seen.append(("lock", sorted(self.files())))
            return real_open(path, platform)

        def text(state, name, *args):
            seen.append((name, sorted(self.files())))
            return real_text(state, name, *args)

        with mock.patch.object(L, "open_exclusive", opened), mock.patch.object(L.State, "write_text", text):
            self.supervisor().start()
        # Every write goes through write_text, so these are all of them.
        self.assertEqual(seen, [("lock", []), ("nonce", []), ("holder", ["nonce"])])

    def test_each_start_has_its_own_nonce(self):
        nonces = set()
        for _ in range(5):
            s = self.supervisor()
            s.start()
            self.assertRegex(s.nonce, r"^[0-9a-f]{32}$")
            nonces.add(s.nonce)
            s.close()
        self.assertEqual(len(nonces), 5)

    def test_a_second_supervisor_changes_nothing(self):
        p, first = self.spawn("hold")
        self.assertTrue(first["started"])
        before = self.files()
        s = self.supervisor()
        t0 = time.monotonic()
        self.assertFalse(s.start())
        self.assertLess(time.monotonic() - t0, 20)
        self.assertEqual(self.files(), before)
        s.close()
        self.assertEqual(self.files(), before)
        self.assertEqual(holder(self.home).pid, first["pid"])
        self.assertTrue(holder_alive(self.home, PLATFORM))

    def test_a_killed_supervisor_frees_the_lock_and_its_nonce_dies(self):
        p, first = self.spawn("hold")
        p.kill()
        p.wait(timeout=20)
        self.assertFalse(holder_alive(self.home, PLATFORM))
        self.assertTrue(is_current(self.home, first["nonce"]))
        s = self.supervisor()
        self.assertTrue(s.start())
        self.assertFalse(is_current(self.home, first["nonce"]))
        self.assertEqual(holder(self.home), s.process)

    def test_of_many_at_once_one_starts(self):
        procs = [subprocess.Popen([sys.executable, str(HOLDER), "hold", str(self.home), PLATFORM],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(6)]
        self.procs += procs
        got = [json.loads(p.stdout.readline()) for p in procs]
        self.assertEqual(sum(g["started"] for g in got), 1)
        winner = next(g for g in got if g["started"])
        self.assertTrue(is_current(self.home, winner["nonce"]))
        self.assertEqual(holder(self.home).pid, winner["pid"])

    def test_it_refuses_when_it_cannot_be_named(self):
        for name in ("boot_id", "started"):
            with mock.patch.object(M, name, lambda *a, **k: None):
                s = self.supervisor()
                with self.assertRaises(CannotBeNamed):
                    s.start()
            self.assertEqual(self.files(), {})
        self.assertTrue(self.supervisor().start())

    def test_a_failed_write_frees_the_lock(self):
        with mock.patch.object(L.State, "write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.supervisor().start()
        self.assertTrue(self.supervisor().start())

    def test_start_twice_is_an_error(self):
        s = self.supervisor()
        s.start()
        with self.assertRaises(RuntimeError):
            s.start()

    def test_close_before_start_and_twice_is_harmless(self):
        s = self.supervisor()
        s.close()
        s.start()
        s.close()
        s.close()

    def test_close_never_removes_a_later_supervisors_sidecar(self):
        a = self.supervisor()
        a.start()
        # As after a kill: the lock is free while the object still thinks it holds.
        L.close_handle(a._handle, PLATFORM)
        a._handle = None
        b = self.supervisor()
        b.start()
        a.close()
        self.assertEqual(holder(self.home), b.process)


class ReadTests(LoopCase):
    def test_no_sidecar_is_no_holder(self):
        self.assertIsNone(holder(self.home))
        self.assertFalse(holder_alive(self.home, PLATFORM))

    def test_an_unreadable_sidecar_is_no_holder(self):
        (self.home / "supervisor").mkdir()
        for text in ("", "{", '{"pid": 1}'):
            (self.home / "supervisor" / "holder").write_text(text, encoding="utf-8")
            self.assertIsNone(holder(self.home))
            self.assertFalse(holder_alive(self.home, PLATFORM))

    def test_a_holder_of_another_boot_is_not_alive(self):
        me = Process.me(PLATFORM)
        L.State(self.home).write("holder", Process(me.pid, me.started, "old").to_dict())
        self.assertFalse(holder_alive(self.home, PLATFORM))

    def test_is_current_needs_the_exact_nonce(self):
        s = self.supervisor()
        s.start()
        for bad in ("", s.nonce[:-1], s.nonce.upper() if s.nonce.upper() != s.nonce else s.nonce + "a", None):
            self.assertFalse(is_current(self.home, bad), bad)
        (self.home / "supervisor" / "nonce").write_text("", encoding="utf-8")
        self.assertFalse(is_current(self.home, ""))
        (self.home / "supervisor" / "nonce").unlink()
        self.assertFalse(is_current(self.home, s.nonce))
        self.assertFalse(is_current(self.home, ""))


if __name__ == "__main__":
    unittest.main()
