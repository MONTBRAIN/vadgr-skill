import os
import plistlib
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path
from tests.test_supervisor_pairs import SkillCase

from commands.probes import Call
from ledger.records import Record
from revival import launcher as R
from revival import units as U
from supervisor.pairs import Pairs

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
HOST = "vadgr-win-01"


class Machine:
    """The calls that the units make, with what they change."""

    def __init__(self):
        self.calls, self.fail, self.xml, self.enabled, self.told = [], None, None, False, {}

    def __call__(self, args, timeout_s, cwd=None):
        self.calls.append(args)
        tool = os.path.basename(args[0]).removesuffix(".exe")
        if self.fail is not None and self.fail in args:
            return Call(1, "", "refused")
        if tool == "whoami":
            return Call(0, "M1\\vadgr\r\n", "")
        if tool == "id":
            return Call(0, "501\n", "")
        if tool == "wslpath":
            self.told["\\\\wsl.localhost\\Ubuntu\\x"] = args[-1]     # the file that Windows is given
            return Call(0, "\\\\wsl.localhost\\Ubuntu\\x\n", "")
        if tool == "schtasks" and "/Create" in args:
            self.enabled = True
            named = args[args.index("/XML") + 1]
            given = Path(self.told.get(named, named))
            self.xml = given.read_bytes().decode("utf-16") if given.exists() else "<Task/>"
        if tool == "schtasks" and "/Query" in args:
            return Call(0, self.xml, "") if self.enabled else Call(1, "", "cannot find")
        if tool == "systemctl" and "enable" in args:
            self.enabled = True
        if tool == "systemctl" and "is-enabled" in args:
            return Call(0, "enabled\n", "") if self.enabled else Call(1, "disabled\n", "disabled")
        if tool == "launchctl" and "bootstrap" in args:
            self.enabled = True
        if tool == "launchctl" and "print" in args:
            return Call(0, "state", "") if self.enabled else Call(113, "", "not found")
        return Call(0, "", "")

    def ran(self, *words) -> bool:
        return any(all(w in c for w in words) for c in self.calls)


class TaskTests(unittest.TestCase):
    def task(self, **kw):
        values = dict(user="M1\\vadgr", command="C:\\Py & Co\\pythonw.exe", arguments='-B "C:\\vadgr\\x.py"', cadence_s=900,
                      parallel=True)
        return ET.fromstring(U.task_xml(**{**values, **kw}))

    def text(self, root, path):
        return root.find(path, NS).text

    def test_at_logon_and_on_the_cadence_for_ever(self):
        root = self.task()
        self.assertEqual(self.text(root, ".//t:LogonTrigger/t:UserId"), "M1\\vadgr")
        self.assertEqual(self.text(root, ".//t:LogonTrigger/t:Repetition/t:Interval"), "PT900S")
        self.assertEqual(self.text(root, ".//t:TimeTrigger/t:Repetition/t:Interval"), "PT900S")
        self.assertEqual(root.findall(".//t:Repetition/t:Duration", NS), [])          # no end

    def test_nothing_of_the_system_ends_it_or_holds_it_back(self):
        root = self.task()
        for name, want in (("ExecutionTimeLimit", "PT0S"), ("DisallowStartIfOnBatteries", "false"),
                           ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"), ("Enabled", "true"),
                           ("MultipleInstancesPolicy", "Parallel")):
            self.assertEqual(self.text(root, f".//t:Settings/t:{name}"), want, name)
        self.assertEqual(self.text(self.task(parallel=False), ".//t:Settings/t:MultipleInstancesPolicy"), "IgnoreNew")

    def test_at_the_normal_priority_that_the_supervisor_and_its_children_take(self):
        # With none, Task Scheduler gives 7, below normal, and every process after it takes that.
        self.assertEqual(self.text(self.task(), ".//t:Settings/t:Priority"), "4")

    def test_in_the_desktop_of_the_account_without_its_password(self):
        root = self.task()
        self.assertEqual(self.text(root, ".//t:Principal/t:LogonType"), "InteractiveToken")
        self.assertEqual(self.text(root, ".//t:Principal/t:RunLevel"), "LeastPrivilege")

    def test_the_command_is_kept_as_it_is(self):
        root = self.task()
        self.assertEqual(self.text(root, ".//t:Exec/t:Command"), "C:\\Py & Co\\pythonw.exe")
        self.assertEqual(self.text(root, ".//t:Exec/t:Arguments"), '-B "C:\\vadgr\\x.py"')


class UnitCase(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-units-")) / "vadgr"
        self.user = self.home.parent / "user"
        self.addCleanup(support.discard, self.home.parent)
        self.machine = Machine()

    def unit(self, platform, **kw):
        return U.Unit(platform, HOST, self.home, self.machine, cadence_s=900, user_home=self.user, python="/py/python3",
                      distro="Ubuntu-24.04", **kw)


class InstallTests(UnitCase):
    def test_windows(self):
        self.assertIsNone(self.unit("windows").install())
        (create,) = [c for c in self.machine.calls if "/Create" in c]
        self.assertEqual((create[create.index("/TN") + 1], "/F" in create), (f"vadgr\\{HOST}", True))
        xml = Path(create[create.index("/XML") + 1]).read_bytes()
        self.assertTrue(xml.startswith(b"\xff\xfe"))                 # what the tool reads
        root = ET.fromstring(xml.decode("utf-16"))
        arguments = root.find(".//t:Exec/t:Arguments", NS).text
        self.assertIn(str(self.home / "revival" / "app" / "revival" / "launcher.py"), arguments)
        self.assertIn(f'--home "{self.home}"', arguments)
        self.assertNotIn("--hold", arguments)

    def test_wsl_has_a_task_of_its_own_on_the_windows_side_that_holds_a_client(self):
        self.assertIsNone(self.unit("wsl").install())
        (create,) = [c for c in self.machine.calls if "/Create" in c]
        self.assertEqual(create[create.index("/XML") + 1], "\\\\wsl.localhost\\Ubuntu\\x")
        root = ET.fromstring((self.home / "revival" / "task.xml").read_bytes().decode("utf-16"))
        self.assertTrue(root.find(".//t:Exec/t:Command", NS).text.endswith("conhost.exe"))
        arguments = root.find(".//t:Exec/t:Arguments", NS).text
        for part in ("--headless", "wsl.exe", '-d "Ubuntu-24.04"', "--hold"):
            self.assertIn(part, arguments)
        self.assertEqual(root.find(".//t:Settings/t:MultipleInstancesPolicy", NS).text, "IgnoreNew")

    def test_wsl_with_no_distribution_name_is_a_reason_and_writes_no_task(self):
        # A task that runs wsl.exe -d with nothing after it starts the wrong distribution.
        unit = U.Unit("wsl", HOST, self.home, self.machine, cadence_s=900, user_home=self.user, python="/py/python3",
                      distro="")
        why = unit.install()
        self.assertIn("distribution", why)
        self.assertEqual([c for c in self.machine.calls if "/Create" in c], [])

    def test_wsl_quotes_a_python_path_with_a_space(self):
        unit = U.Unit("wsl", HOST, self.home, self.machine, cadence_s=900, user_home=self.user,
                      python="/opt/py thon/bin/python3", distro="Ubuntu-24.04")
        self.assertIsNone(unit.install())
        root = ET.fromstring((self.home / "revival" / "task.xml").read_bytes().decode("utf-16"))
        self.assertIn('--exec "/opt/py thon/bin/python3" -B', root.find(".//t:Exec/t:Arguments", NS).text)

    def test_linux(self):
        self.assertIsNone(self.unit("linux").install())
        folder = self.user / ".config" / "systemd" / "user"
        service, timer = ((folder / f"vadgr-revival.{n}").read_text() for n in ("service", "timer"))
        self.assertIn("KillMode=process", service)                   # or the supervisor would end with the launcher
        self.assertIn("Type=oneshot", service)
        self.assertIn(f'--home "{self.home.as_posix()}"', service)
        self.assertIn("OnUnitInactiveSec=900", timer)
        self.assertIn("WantedBy=graphical-session.target", timer)
        self.assertTrue(self.machine.ran("daemon-reload") and self.machine.ran("enable", "--now", "vadgr-revival.timer"))

    def test_macos(self):
        self.assertIsNone(self.unit("macos").install())
        plist = plistlib.loads((self.user / "Library" / "LaunchAgents" / "app.vadgr.revival.plist").read_bytes())
        self.assertEqual((plist["StartInterval"], plist["RunAtLoad"], plist["AbandonProcessGroup"]), (900, True, True))
        self.assertEqual(plist["ProgramArguments"][-2:], ["--home", str(self.home)])
        self.assertTrue(self.machine.ran("bootstrap", "gui/501"))

    def test_the_unit_is_run_once_on_asking(self):
        self.assertIsNone(self.unit("linux").start())
        self.assertTrue(self.machine.ran("systemctl", "--user", "start", "--no-block", "vadgr-revival.service"))
        self.assertIsNone(self.unit("macos").start())
        self.assertTrue(self.machine.ran("launchctl", "kickstart", "gui/501/app.vadgr.revival"))
        self.machine.fail = "kickstart"
        self.assertIsNotNone(self.unit("macos").start())

    def test_a_unit_of_another_home_is_refused_and_kept(self):
        # Two supervisors would run one host: the one of the old home goes on until a reboot.
        other = self.home.parent / "other-home"
        for platform in ("windows", "wsl", "linux", "macos"):
            self.machine = Machine()
            self.assertIsNone(self.unit(platform).install(), platform)
            moved = U.Unit(platform, HOST, other, self.machine, cadence_s=900, user_home=self.user, python="/py/python3",
                           distro="Ubuntu-24.04")
            self.assertIn("another home", moved.install() or "", platform)
            self.assertIn("another home", moved.problem() or "", platform)
            self.assertIsNone(self.unit(platform).problem(), platform)
            self.assertEqual(len([c for c in self.machine.calls if "/Create" in c or "bootstrap" in c or "enable" in c]), 1, platform)

    def test_twice_is_the_same_once(self):
        for platform in ("windows", "wsl", "linux", "macos"):
            self.machine = Machine()             # one machine is one platform
            unit = self.unit(platform)
            for _ in range(2):
                self.assertIsNone(unit.install(), platform)
            self.assertIsNone(unit.problem(), platform)

    def test_macos_replaces_one_that_is_loaded(self):
        self.unit("macos").install()
        self.machine.calls.clear()
        self.unit("macos").install()
        names = [c[1] for c in self.machine.calls if c[0] == "launchctl"]
        self.assertLess(names.index("bootout"), names.index("bootstrap"))

    def test_a_refusal_is_a_reason(self):
        for platform, word in (("windows", "/Create"), ("wsl", "/Create"), ("linux", "enable"), ("macos", "bootstrap")):
            self.machine = Machine()
            self.machine.fail = word
            self.assertIn("refused", self.unit(platform).install(), platform)

    def test_one_that_reads_back_as_absent_is_a_reason(self):
        for platform in ("windows", "wsl", "linux", "macos"):
            self.machine = Machine()
            self.assertIsNotNone(self.unit(platform).problem(), platform)

    def test_a_tool_that_says_yes_and_does_nothing_is_not_believed(self):
        for platform in ("windows", "wsl", "linux", "macos"):
            machine = self.machine = Machine()
            unit = self.unit(platform)
            real = machine.__call__
            unit._run = lambda args, timeout_s, cwd=None: (real(args, timeout_s), setattr(machine, "enabled", False))[0]
            self.assertIn("not there", unit.install() or "", platform)

    def test_remove(self):
        for platform, word in (("windows", "/Delete"), ("wsl", "/Delete"), ("linux", "disable"), ("macos", "bootout")):
            self.machine = Machine()
            unit = self.unit(platform)
            unit.install()
            unit.remove()
            self.assertTrue(self.machine.ran(word), platform)
            running = {"windows": "/End", "wsl": "/End", "linux": "stop"}.get(platform)
            self.assertTrue(running is None or self.machine.ran(running), platform)      # one in flight ends too

    def test_a_path_that_systemd_rewrites_is_refused_on_linux(self):
        # In ExecStart, systemd reads %h as a specifier, \\x41 as an escape and $V as a variable.
        service = self.user / ".config" / "systemd" / "user" / f"{U._NAME}.service"
        for name in ("va%hdgr", "va$HOMEdgr") + (() if os.name == "nt" else ("va\\x41dgr",)):
            self.home = self.home.parent / name
            self.assertIn("systemd", self.unit("linux").install() or "", name)
            self.assertFalse(service.exists(), name)
        self.home = self.home.parent / "vadgr"
        self.assertIn("systemd", U.Unit("linux", HOST, self.home, self.machine, cadence_s=900, user_home=self.user,
                                        python="/py%/python3", distro="Ubuntu-24.04").install() or "")

    def test_a_home_with_a_quote_is_refused(self):
        self.home = self.home.parent / 'va"dgr'
        for platform in ("windows", "wsl", "linux"):
            self.assertIsNotNone(self.unit(platform).install(), platform)


class AppTests(SkillCase):
    def test_the_launcher_is_a_copy_that_no_pin_replaces(self):
        self.clone.fetch()
        self.store.build(self.two)
        self.assertIsNone(U.copy_app(self.store.folder(self.two), self.home))
        app = self.home / "revival" / "app"
        self.assertEqual((app / "supervisor" / "process.py").read_text(), "WHO = 'two'\n")
        self.store.build(self.merge)
        (app / "stale.py").write_text("x")
        self.assertIsNone(U.copy_app(self.store.folder(self.merge), self.home))
        self.assertFalse((app / "stale.py").exists())
        self.assertEqual([p.name for p in (self.home / "revival").iterdir()], ["app"])

    def test_the_tests_and_the_bytecode_stay_behind(self):
        self.clone.fetch()
        self.store.build(self.two)
        (self.store.folder(self.two) / "supervisor" / "__pycache__").mkdir()
        U.copy_app(self.store.folder(self.two), self.home)
        self.assertFalse((self.home / "revival" / "app" / "supervisor" / "__pycache__").exists())

    def test_a_copy_that_fails_leaves_the_one_before(self):
        self.clone.fetch()
        self.store.build(self.two)
        U.copy_app(self.store.folder(self.two), self.home)
        app = self.home / "revival" / "app" / "supervisor" / "process.py"
        with mock.patch.object(U.shutil, "copytree", side_effect=OSError("full")):
            self.assertIsNotNone(U.copy_app(self.store.folder(self.two), self.home))
        self.assertTrue(app.exists())
        with mock.patch.object(U.os, "replace", side_effect=OSError("in use")):
            self.assertIsNotNone(U.copy_app(self.store.folder(self.two), self.home))
        self.assertTrue(app.exists())                 # a launcher that runs from it is never without one


class FirstPairTests(SkillCase):
    def install(self):
        return U.first_pair(self.store, self.clone, self.named, self.records, "vadgr-win-01")

    def setUp(self):
        super().setUp()
        self.named, self.records = None, []

    def test_with_no_pin_it_is_the_newest_that_passed(self):
        self.records = [Record("1", "vadgr-wsl-01", "canary", "", {"commit": self.two, "result": r}) for r in ("taken", "passed")]
        self.assertIsNone(self.install())
        self.assertEqual((self.store.read().installed, self.clone.head()), (self.two, self.two))

    def test_with_no_pin_it_is_the_tip_and_the_clone_is_there(self):
        self.assertIsNone(self.install())
        self.assertEqual((self.store.read().installed, self.clone.head()), (self.merge, self.merge))
        self.assertTrue(self.store.sound(self.merge))

    def test_a_pin_is_taken_before_the_first_start(self):
        self.named = self.one
        self.assertIsNone(self.install())
        self.assertEqual((self.store.read().installed, self.clone.head()), (self.one, self.one))

    def test_a_pin_to_an_unmerged_commit_refuses(self):
        self.named = self.side
        self.assertIn(self.side[:12], self.install())
        self.assertIsNone(self.store.read().installed)

    def test_a_host_that_runs_one_keeps_it_and_it_is_verified(self):
        self.install()
        path = self.store.folder(self.merge) / "supervisor" / "process.py"
        path.write_text("torn")
        self.store.write(Pairs(self.merge, [self.one], self.two))
        self.named = self.one                     # the supervisor takes it, by its handover
        self.assertIsNone(self.install())
        self.assertEqual(self.store.read(), Pairs(self.merge, [self.one], self.two))
        self.assertTrue(self.store.sound(self.merge))

    def test_an_unreachable_repository_refuses(self):
        self.docs.rename(self.tmp / "away.git")
        self.assertIsNotNone(self.install())


class PathTests(UnitCase):
    """A system starts a unit with a PATH of its own, where no tool of the account is."""

    def test_the_launcher_uses_the_path_that_setup_ran_with(self):
        with mock.patch.dict(os.environ, {"PATH": "/tools/bin"}):
            self.assertIsNone(U.keep_path(self.home))
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}):
            R.use_path(self.home)
            self.assertEqual(os.environ["PATH"], "/tools/bin")

    def test_with_none_kept_the_path_is_left(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}):
            R.use_path(self.home)
            self.assertEqual(os.environ["PATH"], "/usr/bin")

    def test_it_is_used_before_the_first_firing_and_before_the_hold(self):
        order = []
        with mock.patch.object(R, "use_path", lambda home: order.append("path")), \
                mock.patch.object(R, "fire", lambda home: order.append("fire")), \
                mock.patch.object(R, "hold", lambda *a, **kw: order.append("hold")):
            R.main(["--home", str(self.home)])
            R.main(["--home", str(self.home), "--hold"])
        self.assertEqual(order, ["path", "fire", "path", "hold"])

    def test_a_home_that_cannot_be_written_is_a_reason(self):
        self.home.parent.mkdir(parents=True, exist_ok=True)
        self.home.write_text("a file")
        self.assertIsNotNone(U.keep_path(self.home))


class HoldTests(unittest.TestCase):
    def test_it_fires_on_the_cadence_and_never_ends_by_itself(self):
        fired, slept = [], []

        def sleep(seconds):
            slept.append(seconds)
            if len(slept) == 3:
                raise KeyboardInterrupt

        def fire(home):
            fired.append(home)
            if len(fired) == 2:
                raise OSError("a bad firing")
        with self.assertRaises(KeyboardInterrupt):
            R.hold(Path("/home/x"), 900, fire=fire, sleep=sleep)
        self.assertEqual((len(fired), slept), (3, [900, 900, 900]))


class QuietTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "a window is a Windows thing")
    def test_no_tool_opens_a_window(self):
        from commands import probes, procs
        from ledger import gitcmd
        for name, module, call in (("probes", procs, lambda: probes.run_tool(["git", "--version"], 5)),
                                   ("gitcmd", gitcmd, lambda: gitcmd.run(Path("."), "--version", timeout=5))):
            seen = []

            def started(*args, **kwargs):
                seen.append(kwargs.get("creationflags", 0))
                raise OSError("not started in this test")

            with mock.patch.object(module.subprocess, "Popen", started):
                try:
                    call()
                except Exception:
                    pass
            self.assertEqual(len(seen), 1, name)
            self.assertTrue(seen[0] & subprocess.CREATE_NO_WINDOW, name)


if __name__ == "__main__":
    unittest.main()
