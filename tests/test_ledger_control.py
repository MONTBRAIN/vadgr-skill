import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import SKILL_ROOT, full_constants
from tests.test_verify_control import host_map

from ledger.control import ControlCopy, write_durably


class ControlCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="vadgr-control-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_valid_file_is_used_and_kept(self):
        text = json.dumps(full_constants())
        loaded = ControlCopy(self.dir).load("constants.json", text)
        self.assertEqual(loaded.value, full_constants())
        self.assertEqual(loaded.problems, [])
        self.assertFalse(loaded.from_copy)
        self.assertEqual(json.loads((self.dir / "constants.json").read_text(encoding="utf-8")), full_constants())

    def test_a_copy_is_written_only_when_the_file_changed(self):
        store = ControlCopy(self.dir)
        with mock.patch("ledger.control.write_durably", side_effect=write_durably) as write:
            for value in (5, 5, 6):
                store.load("constants.json", json.dumps(full_constants(failed_start_limit=value)))
        self.assertEqual(write.call_count, 2)

    def test_a_file_too_deep_to_read_keeps_last_valid(self):
        store = ControlCopy(self.dir)
        store.load("constants.json", json.dumps(full_constants()))
        loaded = store.load("constants.json", "[" * 200000)
        self.assertTrue(loaded.from_copy)
        self.assertEqual(loaded.value, full_constants())

    def test_bad_control_file_keeps_last_valid(self):
        store = ControlCopy(self.dir)
        store.load("constants.json", json.dumps(full_constants()))
        bad = full_constants(holder_safety_window_s=1000)
        loaded = store.load("constants.json", json.dumps(bad))
        self.assertEqual(loaded.value, full_constants())
        self.assertTrue(loaded.problems)
        self.assertTrue(loaded.from_copy)
        self.assertEqual(json.loads((self.dir / "constants.json").read_text(encoding="utf-8")), full_constants())

    def test_unparsable_and_missing_files_keep_last_valid(self):
        store = ControlCopy(self.dir)
        store.load("hosts.json", json.dumps(host_map()))
        for text in ("{oops", None):
            with self.subTest(text=text):
                loaded = store.load("hosts.json", text)
                self.assertEqual(loaded.value, host_map())
                self.assertTrue(loaded.problems)
                self.assertTrue(loaded.from_copy)

    def test_no_valid_copy_at_all_fails_closed(self):
        loaded = ControlCopy(self.dir).load("constants.json", "{oops")
        self.assertIsNone(loaded.value)
        self.assertTrue(loaded.problems)
        self.assertFalse(loaded.from_copy)

    def test_unknown_control_file_name_is_refused(self):
        with self.assertRaises(ValueError):
            ControlCopy(self.dir).load("no-such-file", "{}")


class DurableWriteTests(unittest.TestCase):
    """Two processes may keep the same file at the same time."""

    WRITER = "\n".join((
        "import sys; sys.path.insert(0, sys.argv[1])",
        "from pathlib import Path; from ledger.control import write_durably",
        "for n in range(40): write_durably(Path(sys.argv[2]), sys.argv[3] * 20000 + chr(10))"))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vadgr-durable-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_writers_at_the_same_time_never_mix_and_never_fail(self):
        target = self.tmp / "file"
        running = [subprocess.Popen([sys.executable, "-B", "-c", self.WRITER, str(SKILL_ROOT), str(target), mark],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for mark in "abcd"]
        seen = set()
        while any(p.poll() is None for p in running):
            try:
                seen.add(target.read_text(encoding="utf-8"))
            except OSError:
                pass
        for p in running:
            out, _ = p.communicate()
            self.assertEqual((p.returncode, out), (0, ""))
        seen.add(target.read_text(encoding="utf-8"))
        self.assertLessEqual(seen, {mark * 20000 + "\n" for mark in "abcd"})
        self.assertEqual([f.name for f in self.tmp.iterdir()], ["file"])

    def test_a_write_that_fails_leaves_the_old_file_and_nothing_else(self):
        target = self.tmp / "file"
        write_durably(target, "old")
        with mock.patch("ledger.control.os.replace", side_effect=OSError("no")), self.assertRaises(OSError):
            write_durably(target, "new")
        self.assertEqual((target.read_text(), [f.name for f in self.tmp.iterdir()]), ("old", ["file"]))

    def test_a_rename_that_a_reader_stops_is_tried_again_and_not_for_ever(self):
        target, real, calls = self.tmp / "file", os.replace, []

        def busy(source, to):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("in use")
            return real(source, to)

        with mock.patch("ledger.control.os.replace", busy):
            write_durably(target, "x")
        self.assertEqual((target.read_text(), len(calls)), ("x", 3))
        with mock.patch("ledger.control.os.replace", side_effect=PermissionError("in use")),                 self.assertRaises(PermissionError):
            write_durably(target, "y", patience_s=0.2)
        self.assertEqual(target.read_text(), "x")


if __name__ == "__main__":
    unittest.main()
