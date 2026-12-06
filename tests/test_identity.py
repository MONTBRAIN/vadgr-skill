import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import VERSION_ONE

from commands import identity as I


class IdentifyTests(unittest.TestCase):
    def test_identify(self):
        for platform, name, host_id, want in (
            ("windows", "M1", None, "vadgr-win-01"), ("windows", "m1", None, "vadgr-win-01"),
            ("wsl", "M1", "vadgr-wsl-01", "vadgr-wsl-01"), ("linux", "m1-guest", None, "vadgr-linux-01"),
            ("macos", "M2", None, "vadgr-macos-01"),
        ):
            row, reason = I.identify(VERSION_ONE, platform, name, host_id)
            self.assertEqual((row or {}).get("host_id"), want, reason)

    def test_refusals(self):
        for platform, name, host_id in (
            ("windows", "OTHER", None), ("linux", "M1", None), ("macos", "M1", None), ("windows", "", None),
            ("windows", None, None), ("windows", "M1 ", None), ("windows", "M1", "vadgr-win-01"),
            ("linux", "M1-GUEST", "vadgr-linux-01"), ("wsl", "M1", None), ("wsl", "M1", "vadgr-win-01"),
            ("wsl", "OTHER", "vadgr-wsl-01"), ("wsl", "M1", "vadgr-wsl-02"), ("wsl", None, "vadgr-wsl-01"),
        ):
            row, reason = I.identify(VERSION_ONE, platform, name, host_id)
            self.assertIsNone(row, (platform, name, host_id))
            self.assertTrue(reason)

    def test_this_machine_has_a_host_name(self):
        from commands.machine_lock import host_platform
        platform = host_platform()
        if platform == "macos":
            self.skipTest("HostName is set by the owner")
        self.assertTrue(I.os_hostname(platform))

    def test_an_absent_source_is_none(self):
        self.assertIsNone(I.os_hostname("linux", etc_hostname=Path("/nonexistent/hostname")))
        self.assertIsNone(I.os_hostname("windows", gethostname=lambda: ""))

        def refused():
            raise OSError("no name")

        self.assertIsNone(I.os_hostname("windows", gethostname=refused))

    def test_a_windows_name_longer_than_15_characters_is_read_whole(self):
        # COMPUTERNAME is the NetBIOS name, cut at 15; the tailnet shows the whole one.
        long = "vadgr-workstation-01"
        with mock.patch.dict(os.environ, {"COMPUTERNAME": long[:15].upper()}):
            self.assertEqual(I.os_hostname("windows", gethostname=lambda: long), long)

    def test_etc_hostname_comments_and_space(self):
        d = Path(tempfile.mkdtemp())
        try:
            f = d / "hostname"
            f.write_text("# set by the owner" + chr(10) + "  m1-guest  " + chr(10), encoding="utf-8")
            self.assertEqual(I.os_hostname("linux", etc_hostname=f), "m1-guest")
            f.write_text(chr(10), encoding="utf-8")
            self.assertIsNone(I.os_hostname("linux", etc_hostname=f))
        finally:
            shutil.rmtree(d)


class KeepTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-home-"))
        self.row = VERSION_ONE["hosts"][0]

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_the_id_is_written_once(self):
        self.assertIsNone(I.keep(self.home, self.row))
        first = (self.home / "host.json").read_bytes()
        self.assertEqual(json.loads(first), {"schema": 1, "host_id": "vadgr-win-01", "machine_id": "m1",
                                             "platform": "windows"})
        self.assertIsNone(I.keep(self.home, self.row))
        self.assertEqual((self.home / "host.json").read_bytes(), first)

    def test_another_id_is_refused_and_not_overwritten(self):
        I.keep(self.home, self.row)
        first = (self.home / "host.json").read_bytes()
        self.assertTrue(I.keep(self.home, VERSION_ONE["hosts"][3]))
        self.assertEqual((self.home / "host.json").read_bytes(), first)

    def test_an_unreadable_identity_is_refused_and_not_overwritten(self):
        for text in ("", "{", "[]", "{}"):
            (self.home / "host.json").write_text(text, encoding="utf-8")
            self.assertTrue(I.keep(self.home, self.row), text)
            self.assertEqual((self.home / "host.json").read_text(encoding="utf-8"), text)


if __name__ == "__main__":
    unittest.main()
