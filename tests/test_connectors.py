import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_setup import SetupCase

from commands import connectors

KEY = "disableClaudeAiConnectors"


class TurnOffTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.user = Path(folder.name)
        self.file = self.user / ".claude" / "settings.json"

    def holds(self, text: str) -> None:
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_bytes(text.encode("utf-8"))

    def test_the_file_is_made_when_there_is_none(self):
        self.assertIsNone(connectors.turn_off(self.user))
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), {KEY: True})

    def test_every_other_setting_stays(self):
        self.holds(json.dumps({"model": "opus", "env": {"A": "\u00f1"}, KEY: False}))
        self.assertIsNone(connectors.turn_off(self.user))
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")),
                         {"model": "opus", "env": {"A": "\u00f1"}, KEY: True})

    def test_only_true_itself_is_already_off(self):
        for value in (1, "true", None, [True]):
            self.holds(json.dumps({KEY: value}))
            self.assertIsNone(connectors.turn_off(self.user))
            self.assertIs(json.loads(self.file.read_text(encoding="utf-8"))[KEY], True, value)

    def test_a_file_that_has_it_is_not_written_again(self):
        self.holds('{ "disableClaudeAiConnectors" : true }')
        before = self.file.read_bytes()
        self.assertIsNone(connectors.turn_off(self.user))
        self.assertEqual(self.file.read_bytes(), before)

    def test_a_byte_order_mark_is_read(self):
        self.holds("\ufeff" + json.dumps({"model": "opus"}))
        self.assertIsNone(connectors.turn_off(self.user))
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), {"model": "opus", KEY: True})

    def test_a_file_it_cannot_understand_is_a_reason_and_stays(self):
        for text in ("{", "[]", "3", "", "[" * 100_000):
            self.holds(text)
            self.assertIn("~/.claude/settings.json", connectors.turn_off(self.user))
            self.assertEqual(self.file.read_bytes(), text.encode("utf-8"))
        self.file.write_bytes(b"\xff\xfe{")
        self.assertIn("~/.claude/settings.json", connectors.turn_off(self.user))
        self.assertEqual(self.file.read_bytes(), b"\xff\xfe{")

    def test_a_folder_in_its_place_is_a_reason(self):
        self.file.mkdir(parents=True)
        self.assertIn("~/.claude/settings.json", connectors.turn_off(self.user))

    @unittest.skipIf(os.name == "nt", "Windows has no file mode")
    def test_the_file_keeps_its_mode_and_a_new_one_is_private(self):
        self.assertIsNone(connectors.turn_off(self.user))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        for mode in (0o600, 0o640, 0o664):
            self.holds("{}")
            self.file.chmod(mode)
            self.assertIsNone(connectors.turn_off(self.user))
            self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), mode)

    @unittest.skipUnless(os.name == "nt", "elsewhere a file that is read only can be replaced")
    def test_a_read_only_file_is_a_reason_and_nothing_is_left(self):
        self.holds("{}")
        self.file.chmod(stat.S_IREAD)
        self.addCleanup(self.file.chmod, stat.S_IWRITE)
        self.assertIn("~/.claude/settings.json", connectors.turn_off(self.user))
        self.assertEqual([p.name for p in self.file.parent.iterdir()], ["settings.json"])

    def test_a_link_stays_a_link(self):
        real = self.user / "kept.json"
        real.write_text("{}", encoding="utf-8")
        self.file.parent.mkdir()
        try:
            self.file.symlink_to(real)
        except OSError:
            self.skipTest("this account may not make a link")
        self.assertIsNone(connectors.turn_off(self.user))
        self.assertTrue(self.file.is_symlink())
        self.assertEqual(json.loads(real.read_text(encoding="utf-8")), {KEY: True})

    @unittest.skipIf(os.name == "nt", "a link needs a right on Windows")
    def test_a_link_to_itself_is_a_reason(self):
        self.file.parent.mkdir()
        self.file.symlink_to(self.file)
        self.assertIn("~/.claude/settings.json", connectors.turn_off(self.user))

    def test_a_write_that_fails_is_a_reason(self):
        with mock.patch.object(connectors, "write_durably", side_effect=PermissionError("no")):
            self.assertIn("~/.claude/settings.json", connectors.turn_off(self.user))


class SetupTurnsThemOffTests(SetupCase):
    def setUp(self):
        super().setUp()
        self.file = self.user / ".claude" / "settings.json"

    def protections(self) -> dict:
        return self.log()["steps"][1]

    def test_the_vadgr_account_has_them_off_before_the_check(self):
        self.protect()
        github, seen = self.github, []

        def run(args, *more, **named):
            if args[:3] == ["claude", "mcp", "list"]:
                seen.append(json.loads(self.file.read_text(encoding="utf-8")))
            return github(args, *more, **named)

        self.github = run
        self.run_setup()
        self.assertEqual(self.protections()["state"], "pass")
        self.assertEqual(seen, [{KEY: True}])

    def test_an_account_that_is_not_the_agents_is_not_changed(self):
        self.protect()
        for change in (lambda g: setattr(g, "logins", ["the-owner"]),
                       lambda g: g.answers.update({"user": {"login": "the-owner"}})):
            self.github = type(self.github)()
            change(self.github)
            self.run_setup()
            self.assertEqual(self.protections()["state"], "refused")
            self.assertFalse(self.file.exists())

    def test_a_connector_that_still_shows_is_refused(self):
        self.protect()
        self.github.mcp = "claude.ai X: y" + chr(10)
        self.run_setup()
        self.assertTrue(self.file.exists())
        self.assertEqual(self.protections()["reasons"], ["the agent login has a connector"])

    def test_a_file_it_cannot_understand_refuses_the_host(self):
        self.protect()
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text("{", encoding="utf-8")
        self.run_setup()
        self.assertEqual(self.protections()["state"], "refused")
        [reason] = self.protections()["reasons"]
        self.assertIn("~/.claude/settings.json", reason)
        self.assertEqual(self.file.read_text(encoding="utf-8"), "{")


if __name__ == "__main__":
    unittest.main()
