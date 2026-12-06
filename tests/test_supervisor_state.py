import json
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from supervisor import state as S
from supervisor.state import State

HOLDER = Path(__file__).resolve().parent / "supervisor_holder.py"


class StateTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-state-"))
        self.state = State(self.home)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_round_trip(self):
        self.assertIsNone(self.state.read("a"))
        self.state.write("a", {"x": 1})
        self.assertEqual(self.state.read("a"), {"x": 1})
        self.assertTrue((self.home / "supervisor" / "a").is_file())
        self.state.write_text("t", "word")
        self.assertEqual(self.state.read_text("t"), "word")

    def test_remove_is_harmless_twice(self):
        self.state.write("a", {})
        self.state.remove("a")
        self.state.remove("a")
        self.assertIsNone(self.state.read("a"))

    def test_a_file_another_reader_holds_for_a_moment_is_removed(self):
        # On Windows a file open for reading cannot be removed until the reader closes it.
        self.state.write("a", {})
        reader = open(self.state.path("a"), encoding="utf-8")
        closer = threading.Timer(0.2, reader.close)
        closer.start()
        try:
            self.state.remove("a")
        finally:
            closer.join()
            reader.close()
        self.assertFalse(self.state.path("a").exists())

    def test_a_refused_removal_waits_only_on_windows(self):
        self.state.write("a", {})
        for name, waits in (("posix", False), ("nt", True)):
            with self.subTest(os=name), mock.patch.object(S.os, "name", name), \
                    mock.patch.object(Path, "unlink", side_effect=PermissionError("refused")):
                began = time.monotonic()
                with self.assertRaises(PermissionError):
                    self.state.remove("a", patience_s=0.3)
                self.assertEqual(time.monotonic() - began >= 0.3, waits)

    @unittest.skipUnless(sys.platform == "win32", "only Windows refuses to remove a file that is open")
    def test_a_file_held_past_the_patience_is_not_removed(self):
        self.state.write("a", {})
        with open(self.state.path("a"), encoding="utf-8"):
            with self.assertRaises(PermissionError):
                self.state.remove("a", patience_s=0.1)
        self.assertTrue(self.state.path("a").exists())

    def test_an_unreadable_file_is_none(self):
        (self.home / "supervisor").mkdir()
        for text in (b"", b"{", b"[]", b"7", b"\xff\xfe", b"null"):
            (self.home / "supervisor" / "a").write_bytes(text)
            self.assertIsNone(self.state.read("a"), text)

    def test_a_name_with_a_folder(self):
        self.state.write("effects/key", {"x": 1})
        self.assertEqual(self.state.read("effects/key"), {"x": 1})

    def test_a_name_cannot_leave_the_folder(self):
        for name in ("../x", "/x", "a/../../x", "", "C:/x", "a" + chr(92) + ".." + chr(92) + "x"):
            with self.assertRaises(ValueError, msg=name):
                self.state.write(name, {})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_a_write_is_forced_to_disk(self):
        with mock.patch.object(S, "write_durably") as forced:
            self.state.write("a", {"x": 1})
            self.state.write_text("b", "t")
        self.assertEqual(forced.call_count, 2)

    def test_a_write_is_whole_or_absent(self):
        rng = random.Random(7)
        for _ in range(6):
            p = subprocess.Popen([sys.executable, str(HOLDER), "write", str(self.home), "linux"],
                                 stdout=subprocess.PIPE, text=True)
            self.assertEqual(p.stdout.readline().strip(), "writing")
            time.sleep(0.05 + rng.random() * 0.3)
            p.kill()
            p.communicate()
            path = self.home / "supervisor" / "big"
            if path.exists():
                got = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(got["n"], got["end"])

    def test_a_reader_never_stops_a_write(self):
        self.state.write("a", {"x": 1})
        with open(self.home / "supervisor" / "a", encoding="utf-8"):
            with self.assertRaises(OSError) if sys.platform == "win32" else mock.MagicMock():
                self.state.write("a", {"x": 2}, patience_s=0.1)
        self.state.write("a", {"x": 3})
        self.assertEqual(self.state.read("a"), {"x": 3})

    def test_a_short_read_is_waited_for(self):
        import threading
        self.state.write("a", {"x": 1})
        fh = open(self.home / "supervisor" / "a", encoding="utf-8")
        threading.Timer(0.3, fh.close).start()
        self.state.write("a", {"x": 2})
        self.assertEqual(self.state.read("a"), {"x": 2})


if __name__ == "__main__":
    unittest.main()
