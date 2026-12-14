import json
import sys
import unittest

from commands import awake
from commands.machine_lock import host_platform
from commands.probes import Call, run_tool

ME = "vadgr"
GOOD = {"saver": None, "rule": None, "limit": None, "auto": "1", "mine": True, "counted": False, "notice": False, "clear": False, "ruled": False,
        "STANDBYIDLE": 0, "HIBERNATEIDLE": 0}
PMSET = """Battery Power:
 displaysleep         2
 sleep                1
AC Power:
 displaysleep         {display}
 autorestart          {restart}
 sleep                {sleep} (sleep prevented by powerd)
"""
GDM = "[daemon]\nAutomaticLoginEnable = {on}\nAutomaticLogin={user}\n[security]\nAutomaticLogin=other\n"


class Machine:
    """Answers each command by its first words, and keeps the ones that change something."""

    def __init__(self, **answers):
        self.answers, self.asked = answers, []

    def __call__(self, args, timeout_s, cwd=None):
        self.asked.append(args)
        line = " ".join(args)
        for words, out in self.answers.items():
            if words.replace("_", " ") in line:
                return Call(0, out, "") if out is not None else Call(1, "", "no answer")
        return Call(1, "", "no answer")


def right(user: str) -> dict[str, str]:
    """What every system answers when nothing is wrong, for the fake machine of setup."""
    return {"powershell": json.dumps(GOOD), **LinuxTests.RIGHT, "cat": GDM.format(on="true", user=user), **MacosTests.RIGHT, "autoLoginUser": f"{user}\n"}


class AwakeCase(unittest.TestCase):
    def needs(self, platform, login_by_hand=False, **answers):
        return awake.needs(Machine(**answers), platform, login_by_hand, lambda: ME)

    def whys(self, *a, **kw):
        return [m.why for m in self.needs(*a, **kw)]


class WindowsTests(AwakeCase):
    def seen(self, platform="windows", login_by_hand=False, **changed):
        return self.needs(platform, login_by_hand, powershell=json.dumps({**GOOD, **changed}))

    def test_a_machine_that_is_right_needs_nothing(self):
        for platform in ("windows", "wsl"):
            self.assertEqual(self.seen(platform), [])
        self.assertEqual(self.seen(limit="0", saver=""), [])

    def test_each_wrong_setting_is_one_need(self):
        sleep = ["powercfg.exe", "/change", "standby-timeout-ac", "0"]
        for changed, word, commands in (({"STANDBYIDLE": 1800}, "sleeps after 1800 s", [sleep]),
                                        ({"HIBERNATEIDLE": 60}, "hibernates after 60 s", [[*sleep[:2], "hibernate-timeout-ac", "0"]]),
                                        ({"STANDBYIDLE": None}, "cannot be read", []),
                                        ({"saver": "a.scr"}, "screen saver", [["reg.exe", "delete", r"HKCU\Control Panel\Desktop", "/v", "SCRNSAVE.EXE", "/f"]]),
                                        ({"saver": "a.scr", "rule": "a.scr"}, "a policy", []), ({"limit": "600"}, "600 s", []),
                                        ({"auto": "0"}, "AutoAdminLogon", []), ({"auto": None}, "AutoAdminLogon", []), ({"mine": False}, "another account", []),
                                        ({"counted": True}, "AutoLogonCount", []), ({"notice": True}, "LegalNotice", []), ({"ruled": True}, "a policy", []), ({"clear": True}, "in clear", [])):
            with self.subTest(changed=changed):
                found = self.seen(**changed)
                self.assertEqual(len(found), 1, found)
                self.assertIn(word, found[0].why)
                self.assertEqual((found[0].commands, found[0].by_hand, found[0].elevated), (commands, not commands, False))

    def test_the_owner_accepts_a_login_by_hand_and_never_a_password_in_clear(self):
        self.assertEqual(self.seen(login_by_hand=True, auto="0", mine=False, notice=True), [])
        self.assertEqual(len(self.seen(login_by_hand=True, clear=True)), 1)

    def test_wsl_puts_nothing_right_and_names_the_host_that_does(self):
        found = self.seen("wsl", STANDBYIDLE=1800)
        self.assertEqual((found[0].commands, found[0].by_hand), ([], True))
        self.assertIn("setup of the Windows host", found[0].why)

    def test_no_answer_or_another_form_is_a_need_and_never_a_pass(self):
        for answer in (None, "", "[]", "{}", *(json.dumps({k: v for k, v in GOOD.items() if k != gone}) for gone in ("clear", "STANDBYIDLE"))):
            with self.subTest(answer=answer):
                found = self.needs("windows", powershell=answer)
                self.assertEqual([(m.by_hand, "cannot be read" in m.why) for m in found], [(True, True)])


class LinuxTests(AwakeCase):
    RIGHT = {"systemctl": "masked\n", "idle-delay": "uint32 0\n", "lock-enabled": "false\n", "cat": GDM.format(on="true", user=ME)}

    def test_a_machine_that_is_right_needs_nothing(self):
        self.assertEqual(self.needs("linux", **self.RIGHT), [])

    def test_each_wrong_setting_is_one_need(self):
        every = [f"{n}.target" for n in ("sleep", "suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate")]
        for changed, word, commands, elevated in (
                ({"systemctl": "static\n"}, "can start", [["sudo", "-n", "systemctl", "mask", *every]], True),
                ({"idle-delay": "uint32 300\n"}, "idle-delay", [["gsettings", "set", "org.gnome.desktop.session", "idle-delay", "0"]], False),
                ({"lock-enabled": "true\n"}, "lock-enabled", [["gsettings", "set", "org.gnome.desktop.screensaver", "lock-enabled", "false"]], False),
                ({"lock-enabled": None}, "cannot be read", [], False),
                ({"cat": GDM.format(on="false", user=ME)}, "log in", [], False), ({"cat": GDM.format(on="true", user="other")}, "log in", [], False),
                ({"cat": GDM.format(on="maybe", user=ME)}, "log in", [], False), ({"cat": GDM.format(on="true", user="%(x)s\nx=" + ME)}, "log in", [], False), ({"cat": "no section\n"}, "log in", [], False), ({"cat": None}, "log in", [], False)):
            with self.subTest(changed=changed):
                found = self.needs("linux", **{**self.RIGHT, **changed})
                self.assertEqual(len(found), 1, found)
                self.assertIn(word, found[0].why)
                self.assertEqual((found[0].commands, found[0].by_hand, found[0].elevated), (commands, not commands, elevated))

    def test_a_section_that_comes_twice_is_read(self):
        self.assertEqual(self.needs("linux", **{**self.RIGHT, "cat": f"[daemon]\nAutomaticLoginEnable=true\n[chooser]\n[daemon]\nAutomaticLogin={ME}\n"}), [])

    def test_only_the_targets_that_can_start_are_masked(self):
        found = self.needs("linux", **{"enabled suspend.target": "static\n", **self.RIGHT})
        self.assertEqual(found[0].commands, [["sudo", "-n", "systemctl", "mask", "suspend.target"]])


class MacosTests(AwakeCase):
    RIGHT = {"pmset": PMSET.format(display=0, restart=1, sleep=0), "idleTime": "0\n", "autoLoginUser": f"{ME}\n", "fdesetup": "FileVault is Off.\n"}

    def test_a_machine_that_is_right_needs_nothing_and_its_battery_is_not_read(self):
        self.assertEqual(self.needs("macos", **self.RIGHT), [])
        battery, _, mains = self.RIGHT["pmset"].partition("AC Power:")
        self.assertEqual(self.needs("macos", **{**self.RIGHT, "pmset": f"AC Power:{mains}{battery}"}), [])
        self.assertEqual(self.needs("macos", **{**self.RIGHT, "pmset": self.RIGHT["pmset"] + "UPS Power:\n sleep 5\n"}), [])
        laptop = self.RIGHT["pmset"].replace(" autorestart          1\n", "")
        self.assertEqual(self.needs("macos", **{**self.RIGHT, "pmset": laptop}), [])

    def test_each_wrong_setting_is_one_need(self):
        for changed, word, commands, elevated in (
                ({"pmset": PMSET.format(display=10, restart=0, sleep=1)}, "displaysleep is 10",
                 [["sudo", "-n", "pmset", "-c", "sleep", "0", "displaysleep", "0", "autorestart", "1"]], True),
                ({"pmset": "Battery Power:\n sleep 0\n displaysleep 0\n"}, "cannot be read", [], False), ({"pmset": None}, "cannot be read", [], False),
                ({"idleTime": "600\n"}, "screen saver", [["defaults", "-currentHost", "write", "com.apple.screensaver", "idleTime", "-int", "0"]], False),
                ({"idleTime": None}, "screen saver", [["defaults", "-currentHost", "write", "com.apple.screensaver", "idleTime", "-int", "0"]], False),
                ({"autoLoginUser": None}, "FileVault", [], False), ({"autoLoginUser": "other\n"}, "FileVault", [], False),
                ({"fdesetup": "FileVault is On.\n"}, "FileVault", [], False), ({"fdesetup": None}, "FileVault", [], False)):
            with self.subTest(changed=changed):
                found = self.needs("macos", **{**self.RIGHT, **changed})
                self.assertEqual(len(found), 1, found)
                self.assertIn(word, found[0].why)
                self.assertEqual((found[0].commands, found[0].by_hand, found[0].elevated), (commands, not commands, elevated))

    def test_the_owner_accepts_a_login_by_hand(self):
        self.assertEqual(self.needs("macos", True, **{**self.RIGHT, "autoLoginUser": None}), [])


class RealReadTests(unittest.TestCase):
    """This machine's own answer has the form that the reader knows. What it says is not judged."""

    @unittest.skipUnless(sys.platform in ("win32", "darwin"), "a Linux test machine has no desktop")
    def test_the_real_commands_are_read(self):
        found = awake.needs(run_tool, host_platform())
        self.assertEqual([m.why for m in found if "cannot be read" in m.why], [])

    @unittest.skipUnless(sys.platform == "win32", "the reader of Windows")
    def test_a_notice_of_blanks_is_no_notice(self):
        for text, want in (("[string][char]0", False), ("' '", False), ("'Only for work'", True)):
            script = awake._WINDOWS.replace("$w = ", f"function Read-Value($path, $name) {{ if ($name -like 'Legal*') {{ {text} }} }}\n$w = ", 1)
            self.assertIs(json.loads(run_tool(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], 60).out)["notice"], want, text)
