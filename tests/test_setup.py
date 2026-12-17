import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import ControlCase
from tests.fake_github import CEILING, NAMED, SETTINGS, FakeGitHub, empty_home
from tests.set_one import SET_ONE, full_constants

from commands import identity, setup

# The machine lock is the one of the system the test runs on, whatever
# platform a test gives setup.
LOCK_PLATFORM = "windows" if os.name == "nt" else "linux"


class SetupCase(ControlCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "vadgr-home"
        self.user = empty_home(self.tmp)
        self.github = FakeGitHub()
        self.windows_home = {"schema": 1, "host_id": "vadgr-win-01", "machine_id": "m1", "platform": "windows"}  # C:\vadgr\host.json

    def protect(self):
        self.owner_writes("authority/ceiling.json", json.dumps(CEILING), "ceiling")
        self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")
        self.owner_writes("constants.json", json.dumps(full_constants(repositories={**SET_ONE["repositories"], **NAMED})), "constants")

    def run_setup(self, *extra, platform="windows", hostname="M1") -> tuple[int, list[str]]:
        out = io.StringIO()
        clone = self.tmp / "skill"
        if not clone.exists():
            self.any_clone("skill")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.dict(os.environ), \
                mock.patch.object(setup, "host_platform", lambda: platform), \
                mock.patch("commands.machine_lock.host_platform", lambda: LOCK_PLATFORM), \
                mock.patch.object(setup, "os_hostname", lambda p: hostname), \
                mock.patch("commands.windows_lock.home_identity", lambda: self.windows_home), \
                mock.patch.object(setup, "run_tool", self.github), \
                mock.patch.object(setup, "user_home", lambda: self.user):
            code = setup.main(["--home", str(self.home), "--clone", str(clone), *extra])
        return code, out.getvalue().splitlines()

    def log(self) -> dict:
        return json.loads((self.home / "logs" / "setup.json").read_text(encoding="utf-8"))


class SetupTests(SetupCase):
    def test_the_ledger_has_no_folder_of_the_account(self):
        told = setup._told(setup.Result(4, "shelf", "blocked", [f"others can read the files; run: chmod o-rwx {self.user.as_posix()}",
                                                               f"{self.user / 'vadgr'} cannot be read"]), self.user)
        self.assertEqual(told["reasons"], ["others can read the files; run: chmod o-rwx ~", f"~{os.sep}vadgr cannot be read"])
        self.assertEqual((told["step"], told["state"]), (4, "blocked"))

    def test_every_check_reads_the_login_that_a_reboot_keeps(self):
        # A token in the environment is not what a supervisor that a reboot starts has.
        self.protect()
        seen, real = [], self.github

        def run(args, timeout_s, cwd=None, env=None):
            if args[0] == "gh":
                given = env if env is not None else os.environ
                seen.append((given.get("GH_TOKEN"), given.get("GITHUB_TOKEN")))
            return real(args, timeout_s, cwd, env)
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t", "GITHUB_TOKEN": "u"}):
            self.github = run
            self.run_setup()
        self.assertTrue(seen)
        self.assertEqual(set(seen), {(None, None)})

    def test_a_protected_machine_passes_both_steps(self):
        self.protect()
        code, out = self.run_setup()
        self.assertEqual(code, 1)
        self.assertEqual([(s["step"], s["state"]) for s in self.log()["steps"]],
                         [(1, "pass"), (2, "pass"), (3, "refused")])
        self.assertEqual(self.log()["host_id"], "vadgr-win-01")
        self.assertIn("1 identity pass", out)

    def test_a_home_given_from_the_folder_it_is_run_in_is_one_path_for_every_step(self):
        # What setup writes, the units and the hook, is read later from another folder.
        self.any_clone("skill")
        back = os.getcwd()
        os.chdir(self.tmp)
        here = Path(os.getcwd())        # a Mac names its temporary folder by where its link leads
        try:
            with mock.patch.object(setup.check, "check", return_value=[]) as asked, mock.patch.object(setup, "_said", return_value=0):
                self.home = Path("vadgr-home")
                self.assertEqual(self.run_setup("--check")[0], 0)
        finally:
            os.chdir(back)
        self.assertEqual(asked.call_args.args[0].home, here / "vadgr-home")

    def test_a_home_keeps_the_name_it_was_given(self):
        # A temporary folder of a Mac is a link, and a Windows one may have a short name: a home that
        # setup resolved would name another folder than the one that every later step is given.
        real = self.tmp / "real"
        real.mkdir()
        try:
            (self.tmp / "link").symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("this system makes no link without a right that the test does not have")
        self.any_clone("skill")
        with mock.patch.object(setup.check, "check", return_value=[]) as asked, mock.patch.object(setup, "_said", return_value=0):
            self.home = self.tmp / "link" / "vadgr-home"
            self.assertEqual(self.run_setup("--check")[0], 0)
        self.assertEqual(asked.call_args.args[0].home, self.tmp / "link" / "vadgr-home")

    def test_it_needs_no_ledger_branch(self):
        self.protect()
        self.assertEqual(self.run_setup()[0], 1)
        self.assertEqual(self.log()["steps"][0]["state"], "pass")

    def test_setup_stops_at_the_first_refusal(self):
        self.protect()
        code, out = self.run_setup(hostname="OTHER")
        self.assertEqual(code, 5)
        self.assertEqual([(s["step"], s["state"]) for s in self.log()["steps"]], [(1, "refused")])
        self.assertEqual(self.github.asked, [])
        self.assertFalse((self.home / "host.json").exists())

    def test_a_missing_protection_stops_at_step_2_with_every_reason(self):
        self.github.scopes = "repo"
        self.github.mcp = "claude.ai X: y" + chr(10)
        self.protect()
        code, out = self.run_setup()
        self.assertEqual(code, 1)
        steps = self.log()["steps"]
        self.assertEqual([(s["step"], s["state"]) for s in steps], [(1, "pass"), (2, "refused")])
        self.assertEqual(len(steps[1]["reasons"]), 2)
        for reason in steps[1]["reasons"]:
            self.assertTrue(any(reason in line for line in out), reason)

    def test_each_group_of_checks_can_refuse_alone(self):
        self.protect()
        repo = SETTINGS["docs"]
        for change in (lambda g: g.answers.update({f"repos/{repo}/rules/branches/control?per_page=100": []}),
                       lambda g: setattr(g, "logins", ["the-owner"]), lambda g: setattr(g, "scopes", "repo"),
                       lambda g: setattr(g, "mcp", "claude.ai X: y")):
            self.github = FakeGitHub()
            change(self.github)
            self.run_setup()
            self.assertEqual(self.log()["steps"][-1]["state"], "refused")
        self.github = FakeGitHub()
        self.owner_writes("authority/ceiling.json", json.dumps(dict(CEILING, ceiling="L5")), "no such level")
        self.run_setup()
        self.assertEqual(self.log()["steps"][-1]["state"], "refused")

    def test_a_map_that_parses_but_is_not_valid_exits_7(self):
        self.owner_writes("hosts.json", json.dumps({"schema": 1, "machine_account": "b", "hosts": []}), "bad")
        self.assertEqual(self.run_setup()[0], 7)

    def test_missing_records_do_not_hide_the_machine_reasons(self):
        self.github.scopes = "repo"
        code, out = self.run_setup()
        reasons = self.log()["steps"][1]["reasons"]
        self.assertFalse(any("ceiling" in r for r in reasons))     # no ceiling is the default, L4
        self.assertTrue(any("settings" in r for r in reasons))
        self.assertTrue(any("scope" in r for r in reasons))

    def test_wsl_finds_its_own_row_by_the_same_line(self):
        self.protect()
        self.assertEqual(self.run_setup(platform="wsl")[0], 1)
        self.assertEqual(self.log()["host_id"], "vadgr-wsl-01")

    def test_wsl_takes_the_lock_of_its_windows(self):
        self.protect()
        taken = []
        with mock.patch.object(setup.machine_lock.MachineLock, "acquire", lambda lock, timeout_s: taken.append(lock)):
            code, out = self.run_setup(platform="wsl")
        self.assertEqual((code, len(taken)), (1, 1))
        self.assertIn("another heavy cell holds the machine lock", out[0])
        with mock.patch.object(setup.machine_lock.MachineLock, "acquire", side_effect=FileNotFoundError("no folder")):
            self.assertIn("setup of the Windows host", self.run_setup(platform="wsl")[1][0])
            self.assertNotIn("setup of the Windows host", self.run_setup()[1][0])

    def test_wsl_is_refused_until_its_windows_host_is_set_up(self):
        self.protect()
        for home in (None, {**self.windows_home, "platform": "linux"}, {**self.windows_home, "machine_id": "m2"}):
            self.windows_home = home
            code, out = self.run_setup(platform="wsl")
            self.assertEqual((code, self.log()["steps"][0]["state"]), (1, "refused"), home)
            self.assertIn("C:\\vadgr\\host.json", "\n".join(out), home)
            self.assertFalse((self.home / "host.json").exists())
        self.windows_home = {"schema": 1, "host_id": "vadgr-win-01", "machine_id": "m1", "platform": "windows"}
        self.run_setup(platform="wsl")
        self.assertEqual(self.log()["steps"][0]["state"], "pass")

    def test_windows_reads_no_such_file(self):
        self.protect()
        self.windows_home = None
        self.run_setup()
        self.assertEqual(self.log()["steps"][0]["state"], "pass")

    def test_the_second_run_verifies_again_and_keeps_the_identity(self):
        self.protect()
        self.run_setup()
        first = (self.home / "host.json").read_bytes()
        self.run_setup()
        self.assertEqual((self.home / "host.json").read_bytes(), first)
        self.github.scopes = "repo"
        self.run_setup()
        self.assertEqual(self.log()["steps"][-1]["state"], "refused")

    def test_another_identity_on_this_machine_is_refused(self):
        self.protect()
        self.run_setup()
        code, _ = self.run_setup(platform="macos", hostname="M2")
        self.assertEqual(code, 1)
        self.assertEqual(self.log()["steps"][0]["state"], "refused")

    def test_no_control_branch_exits_7_and_records_nothing(self):
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_setup()
        self.assertEqual(code, 7)
        self.assertFalse((self.home / "host.json").exists())
        self.assertFalse((self.home / "logs").exists())

    def test_no_valid_host_map_exits_7(self):
        self.owner_writes("hosts.json", "{", "bad")
        self.assertEqual(self.run_setup()[0], 7)

    def test_a_stale_host_map_never_admits(self):
        # The last valid copy is for reading; admission needs the tip itself.
        self.protect()
        self.run_setup()
        self.owner_writes("hosts.json", "{", "bad")
        self.assertEqual(self.run_setup()[0], 7)

    def test_an_unreachable_remote_never_admits_from_the_last_fetch(self):
        self.protect()
        self.run_setup()
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.run_setup()[0], 7)

    def test_no_value_is_printed(self):
        self.github.logins = ["the-owner"]
        self.github.agent = {"loggedIn": False, "email": "fleet@secret.example"}
        self.github.answers["user"] = {"login": "the-owner"}
        _, out = self.run_setup()
        text = chr(10).join(out) + json.dumps(self.log())
        for secret in ("the-owner", "secret.example"):
            self.assertNotIn(secret, text)

    def test_output_is_printable(self):
        self.protect()
        self.github.answers[f"repos/{SETTINGS['docs']}/contents/.github/workflows"] = [
            {"path": ".github/workflows/x" + chr(27) + "[2J.yml", "type": "file"}]
        _, out = self.run_setup()
        self.assertTrue(all(32 <= ord(c) < 127 for l in out for c in l))


if __name__ == "__main__":
    unittest.main()
