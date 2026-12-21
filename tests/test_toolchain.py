import hashlib
import http.client
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from commands import toolchain as T
from commands.probes import Call, run_tool

GOOD = {"git": "git version 2.53.0.windows.2", "gh": "gh version 2.95.0 (2026-06-17)", "python": "Python 3.12.10",
        "python3": "Python 3.12.3", "rustc": "rustc 1.97.1 (8bab26f4f 2026-07-14)", "node": "v22.12.0",
        "java": 'openjdk 17.0.20 2026-07-15', "dotnet": "8.0.424 [C:\\sdk]", "flutter": "Flutter 3.44.0 - channel stable",
        "adb": "Android Debug Bridge version 1.0.41", "xcodebuild": "Xcode 16.2", "swift": "Swift version 6.0.3",
        "cc": "cc (Ubuntu 13.2.0) 13.2.0", "curl": "curl 8.5.0", "tar": "tar (GNU tar) 1.35",
        "go": "go version go1.24.0 linux/amd64", "dpkg": "Package: xvfb", "brew": "Homebrew 5.0.1", "fusermount3": "fusermount3 version: 3.14.0", "cl": "17.12.3",
        "vadgr-cua": "vadgr-cua 0.7.8", "claude": "Command: {home}/tools/desktop/Scripts/vadgr-cua.exe or {home}/tools/desktop/bin/vadgr-cua"}
PLATFORMS = ("windows", "linux", "macos", "wsl")


class Machine:
    """The tools that are there, and what an install command adds."""

    def __init__(self, out=None, absent=(), installs=True):
        self.out = dict(GOOD if out is None else out)
        self.absent = set(absent)
        self.installs = installs
        self.ran: list[list[str]] = []
        self.fetched: list = []

    def fetch(self, item, home):
        self.fetched.append(item)
        return True

    def __call__(self, args, timeout_s, cwd=None):
        for tool in T.TOOLS:
            for check in tool.check.values():
                if args == check:
                    name = self.name(check)
                    if name in self.absent or tool.name in self.absent:
                        return Call(None, "", "not installed")
                    return Call(0, self.out.get(name, "version 99.0"), "")
        self.ran.append(args)
        if self.installs:
            for tool in T.TOOLS:
                if any(args in i.commands for i in tool.install.values()):
                    self.absent.discard(tool.name)
                    for check in tool.check.values():
                        self.absent.discard(self.name(check))
                        self.out[self.name(check)] = GOOD[self.name(check)]
        return Call(0, "", "")

    @staticmethod
    def name(check):
        if check[-1] == "android-sdk-license":
            return "android licences"
        last = check[0].replace(chr(92), "/").rpartition("/")[2].removesuffix(".bat")
        return {"vswhere.exe": "cl", "python3.12": "python3", "vadgr-cua.exe": "vadgr-cua"}.get(last, last)


def all_missing(run, platform):
    return [m for step in (4, 5, 6) for m in T.missing(run, platform, step)]


class TableTests(unittest.TestCase):
    def test_every_tool_has_an_install_for_each_platform_it_names(self):
        for tool in T.TOOLS:
            self.assertTrue(tool.platforms, tool.name)
            for platform in tool.platforms:
                self.assertIn(platform, tool.check, tool.name)
                self.assertIn(platform, tool.install, tool.name)
                for command in tool.install[platform].commands:
                    self.assertIsInstance(command, list)
                    self.assertNotIn(command[0], ("sh", "bash", "cmd", "powershell", "pwsh"))
                    self.assertFalse(any(c in part for part in command for c in "|;&<>`$"), command)
            self.assertIn(tool.step, (4, 5, 6))

    def test_names_are_unique(self):
        names = [t.name for t in T.TOOLS]
        self.assertEqual(len(names), len(set(names)))

    def test_wsl_gets_no_compiler(self):
        mine = {t.name for t in T.TOOLS if T.applies(t, "wsl")}
        self.assertTrue({"git", "gh", "python"} <= mine)
        self.assertFalse(mine & {"rust", "node", "java", "flutter", "adb", "dotnet", "c compiler"})
        self.assertEqual([t for t in T.TOOLS if T.applies(t, "wsl") and t.step == 6], [])

    def test_native_hosts_get_the_product_toolchain(self):
        for platform in ("windows", "linux", "macos"):
            mine = {t.name for t in T.TOOLS if T.applies(t, platform)}
            self.assertTrue({"git", "gh", "python", "rust", "node", "go", "java", "flutter", "adb"} <= mine, platform)
        self.assertIn("dotnet", {t.name for t in T.TOOLS if T.applies(t, "windows")})
        self.assertIn("xcode", {t.name for t in T.TOOLS if T.applies(t, "macos")})


class MissingTests(unittest.TestCase):
    def test_a_complete_machine_misses_nothing(self):
        for platform in PLATFORMS:
            self.assertEqual(all_missing(Machine(), platform), [], platform)

    def test_each_absent_tool_is_missing_alone(self):
        for platform in PLATFORMS:
            for tool in T.TOOLS:
                if T.applies(tool, platform):
                    got = all_missing(Machine(absent=[tool.name]), platform)
                    self.assertEqual([m.tool for m in got], [tool.name], (platform, tool.name))
                    self.assertTrue(got[0].commands)

    def test_a_version_below_the_need_is_missing(self):
        cases = {"rustc": "rustc 1.96.9", "node": "v20.11.0", "python": "Python 3.11.9", "java": "openjdk 11.0.2",
                 "flutter": "Flutter 3.43.9", "dotnet": "7.0.100 [x]"}
        for name, text in cases.items():
            got = all_missing(Machine(dict(GOOD, **{name: text})), "windows")
            self.assertEqual(len(got), 1, name)
            self.assertIn("needs", got[0].why)

    def test_a_newer_version_is_enough_where_the_table_says_so(self):
        for name, text in {"node": "v25.8.1", "git": "git version 3.0.0", "python": "Python 3.13.1"}.items():
            self.assertEqual(all_missing(Machine(dict(GOOD, **{name: text})), "windows"), [], name)

    def test_a_pinned_version_is_exact(self):
        for name, text in {"rustc": "rustc 1.98.0", "flutter": "Flutter 3.45.0"}.items():
            self.assertEqual(len(all_missing(Machine(dict(GOOD, **{name: text})), "windows")), 1, name)

    def test_an_unreadable_version_is_missing(self):
        for text in ("", "no numbers here", "rustc x.y"):
            self.assertEqual(len(all_missing(Machine(dict(GOOD, rustc=text)), "windows")), 1)

    def test_one_of_several_dotnet_versions_is_enough(self):
        text = "6.0.100 [a]" + chr(10) + "8.0.424 [b]" + chr(10) + "9.0.1 [c]"
        self.assertEqual(all_missing(Machine(dict(GOOD, dotnet=text)), "windows"), [])

    def test_a_tool_that_fails_is_missing(self):
        for platform in PLATFORMS:
            for tool in T.TOOLS:
                if T.applies(tool, platform):
                    good = Machine()
                    run = lambda a, t, x=tool, cwd=None: (Call(1, good(a, t).out, "failed")  # noqa: E731
                                                if a == x.check[platform] else good(a, t))
                    self.assertEqual([m.tool for m in all_missing(run, platform)], [tool.name])


class HomeTests(unittest.TestCase):
    def test_the_hosts_own_folder_is_filled_in(self):
        home = Path("/w ork/vadgr")
        seen = []

        def run(args, timeout_s):
            seen.append(args)
            return Call(None, "", "absent")

        left = T.ensure(run, "linux", 6, lambda: True, home)
        flutter = next(m for m in left if m.tool == "flutter")
        self.assertEqual(flutter.commands[0][-1], "/w ork/vadgr/tools/flutter")
        self.assertIn(["/w ork/vadgr/tools/flutter/bin/flutter", "--version"], seen)
        self.assertFalse(any("{home}" in part for args in seen for part in args))

    def test_only_the_licence_of_xcode_and_its_tools_are_left_to_a_person(self):
        by_hand = {(t.name, p) for t in T.TOOLS for p, i in t.install.items() if i.by_hand}
        self.assertEqual(by_hand, {("xcode", "macos"), ("c compiler", "macos"), *(("android licences", p) for p in T.NATIVE)})

    def test_the_android_licences_are_a_file_of_the_hosts_own_sdk(self):
        home = Path(tempfile.mkdtemp(prefix="vadgr-sdk-"))
        self.addCleanup(__import__("shutil").rmtree, home, True)
        def left():
            # Only git runs, which reads the licence file; no other tool of this machine is run.
            def only_git(args, timeout):
                return run_tool(args, timeout) if args[0] == "git" else Call(1, "", "")
            return [m for m in T.missing(only_git, "windows" if os.name == "nt" else "linux", 6, home) if m.tool == "android licences"]
        (one,) = left()
        self.assertIn("not accepted", one.why)
        self.assertIn(f"--sdk_root={home.as_posix()}/tools/android-sdk", one.commands[0])
        # No step installs `sdkmanager`, so the other way is said too.
        self.assertIn("copy of the folder `licenses`", one.why)
        held = home / "tools" / "android-sdk" / "licenses" / "android-sdk-license"
        held.parent.mkdir(parents=True)
        for text in ("", "\n", "accepted"):
            held.write_text(text)
            self.assertEqual(len(left()), 1, text)
        held.write_text(40 * "a")
        self.assertEqual(left(), [])

    def test_each_command_carries_its_own_elevation(self):
        # rustup as root would install for root, and Homebrew refuses root.
        for tool in T.TOOLS:
            for platform, install in tool.install.items():
                for command in install.commands:
                    if platform == "windows":
                        self.assertNotIn("sudo", command)
                    if command[0] in ("rustup", "brew", "git", "curl") or "brew" in command[0] or "rustup" in command[0]:
                        self.assertNotIn("sudo", command, tool.name)
                    if "apt-get" in command or "snap" in command or "installer" in command:
                        self.assertEqual(command[:2], ["sudo", "-n"], tool.name)
                if platform != "windows" and not install.by_hand:
                    self.assertEqual(install.elevated, any(c[0] == "sudo" for c in install.commands), tool.name)

    def test_the_mac_has_homebrew_before_anything_needs_it(self):
        names = [t.name for t in T.TOOLS if "macos" in t.platforms]
        self.assertEqual(names[0], "homebrew")

    def test_no_mac_check_relies_on_a_formula_that_is_not_on_the_path(self):
        rust = next(t for t in T.TOOLS if t.name == "rust")
        self.assertEqual(rust.check["macos"][0], "/opt/homebrew/opt/rustup/bin/rustc")
        node = next(t for t in T.TOOLS if t.name == "node")
        self.assertEqual(node.install["macos"].commands, [["/opt/homebrew/bin/brew", "install", "node"]])

    def test_rust_can_be_installed_where_there_is_no_rustup(self):
        for platform in ("windows", "linux", "macos"):
            commands = next(t for t in T.TOOLS if t.name == "rust").install[platform].commands
            self.assertNotEqual(commands[0][0], "rustup")
            self.assertEqual(commands[-1][1:], ["default", "1.97.1"])
            self.assertTrue(commands[-1][0].endswith(("rustup", "rustup.exe")))

    def test_rustup_on_windows_is_named_by_its_path_as_winget_does_not_change_this_ones(self):
        commands = next(t for t in T.TOOLS if t.name == "rust").install["windows"].commands
        self.assertEqual(commands[0][0], "winget")
        for command in commands[1:]:
            path = T._fill(command, None)[0]
            self.assertTrue(path.endswith(".cargo\\bin\\rustup.exe") and path.startswith(str(Path.home())), path)


class DesktopToolsTests(unittest.TestCase):
    """What a session works a screen with."""
    HOME = Path("/w ork/vadgr")

    def left(self, platform, answers):
        def run(args, timeout_s, cwd=None):
            for word, call in answers.items():
                if word in args[0]:
                    return call
            return Call(0, "version 99.0", "")
        return {m.tool: m for m in T.missing(run, platform, 5, self.HOME) if m.tool.startswith("desktop server")}

    def ran(self, platform):
        return "/w ork/vadgr/tools/desktop/" + ("Scripts/vadgr-cua.exe" if platform == "windows" else "bin/vadgr-cua")

    def test_a_native_host_has_them_and_wsl_which_has_no_screen_does_not(self):
        for platform in PLATFORMS:
            mine = {t.name for t in T.TOOLS if T.applies(t, platform) and t.name.startswith("desktop server")}
            self.assertEqual(mine, set() if platform == "wsl" else {"desktop server", "desktop server of the sessions"}, platform)

    def test_a_host_that_has_both_misses_neither(self):
        for platform in T.NATIVE:
            good = {"vadgr-cua": Call(0, "vadgr-cua 0.7.8", ""), "claude": Call(0, f"  Command: {self.ran(platform)}\n", "")}
            self.assertEqual(self.left(platform, good), {}, platform)
            for other in ("vadgr-cua 0.7.7", "vadgr-cua 0.7.10", "vadgr-cua 0.8.0"):
                self.assertEqual(set(self.left(platform, {**good, "vadgr-cua": Call(0, other, "")})), {"desktop server"}, other)

    def test_they_are_the_released_ones_in_a_folder_of_their_own(self):
        for platform in T.NATIVE:
            one = self.left(platform, {"vadgr-cua": Call(None, "", ""), "claude": Call(0, self.ran(platform), "")})["desktop server"]
            made, filled = one.commands
            self.assertEqual(made[1:], ["-m", "venv", "--clear", "/w ork/vadgr/tools/desktop"])
            self.assertEqual(Path(filled[0]).parent, Path(self.ran(platform)).parent)
            self.assertEqual(filled[1:-1], ["-m", "pip", "install", "-q", "--require-hashes", "--only-binary", ":all:", "-r"])
            self.assertTrue(Path(filled[-1]).is_file())
            self.assertFalse(one.elevated or one.by_hand)

    def test_each_file_of_it_is_pinned_to_a_version_and_a_digest(self):
        text = (Path(T.__file__).parent / "desktop.txt").read_text(encoding="utf-8").replace("\\\n", " ")
        rows = [line for line in text.splitlines() if line and not line.startswith("#")]
        for row in rows:
            self.assertRegex(row, r"\A[a-z0-9-]+==[0-9][0-9a-z.]*( ; sys_platform == \"\w+\"( or sys_platform == \"\w+\")?)? ( *--hash=sha256:[0-9a-f]{64})+\Z")
        names = {row.partition("==")[0]: row for row in rows}
        self.assertEqual(len(names), len(rows))
        self.assertIn("==" + next(t for t in T.TOOLS if t.name == "desktop server").version[2:] + " ", names["vadgr-computer-use"])
        self.assertTrue({"mcp", "pillow", "pywinauto", "dbus-fast", "pyobjc-framework-quartz"} <= set(names))

    def test_the_folder_that_setup_starts_in_does_not_answer_for_the_sessions(self):
        seen = {}

        def run(args, timeout_s, cwd=None):
            if args[0] == "claude":
                seen["cwd"], seen["held"] = Path(cwd), list(Path(cwd).iterdir())
                return Call(0, self.ran("linux"), "")
            return Call(0, "vadgr-cua 0.7.8", "")
        T.missing(run, "linux", 5, self.HOME)
        self.assertEqual(seen["held"], [])
        self.assertNotEqual(seen["cwd"], Path.cwd())
        self.assertFalse(seen["cwd"].exists())

    def test_a_machine_that_makes_no_empty_folder_has_a_reason(self):
        good = {"vadgr-cua": Call(0, "vadgr-cua 0.7.8", ""), "claude": Call(0, self.ran("linux"), "")}
        with mock.patch.object(T.tempfile, "TemporaryDirectory", side_effect=OSError("no space")):
            left = self.left("linux", good)
        self.assertEqual(set(left), {"desktop server of the sessions"})
        self.assertIn("no empty folder", left["desktop server of the sessions"].why)

    def test_the_sessions_run_this_hosts_copy(self):
        for platform in T.NATIVE:
            have = {"vadgr-cua": Call(0, "vadgr-cua 0.7.8", "")}
            one = self.left(platform, {**have, "claude": Call(1, "", "")})["desktop server of the sessions"]
            self.assertEqual(one.commands, [["claude", "mcp", "add", "--scope", "user", "vadgr-computer-use", "--", self.ran(platform),
                                             "--transport", "stdio"]])
            self.assertIn("is not added", one.why)
            other = self.left(platform, {**have, "claude": Call(0, "  Command: /opt/x/vadgr-cua", "")})["desktop server of the sessions"]
            self.assertIn("claude mcp remove vadgr-computer-use -s user", other.why)

    def test_they_come_before_what_adds_them(self):
        names = [t.name for t in T.TOOLS]
        self.assertLess(names.index("desktop server"), names.index("desktop server of the sessions"))


class EnsureTests(unittest.TestCase):
    def test_nothing_runs_when_nothing_is_missing(self):
        machine = Machine()
        for step in (4, 5, 6):
            self.assertEqual(T.ensure(machine, "windows", step, lambda: True), [])
        self.assertEqual(machine.ran, [])

    def test_a_missing_tool_is_installed_when_elevated(self):
        for platform in PLATFORMS:
            for tool in T.TOOLS:
                if not T.applies(tool, platform) or tool.install[platform].by_hand:
                    continue
                machine = Machine(absent=[tool.name])
                self.assertEqual(T.ensure(machine, platform, tool.step, lambda: True, fetch=machine.fetch), [],
                                 (platform, tool.name))
                self.assertEqual(machine.ran, [T._fill(c, None) for c in tool.install[platform].commands])
                self.assertEqual(machine.fetched, list(tool.install[platform].fetch))

    def test_without_elevation_only_the_commands_that_need_none_run(self):
        for platform in PLATFORMS:
            for tool in T.TOOLS:
                if not T.applies(tool, platform):
                    continue
                machine = Machine(absent=[tool.name])
                left = T.ensure(machine, platform, tool.step, lambda: False, fetch=machine.fetch)
                install = tool.install[platform]
                if install.elevated or install.by_hand:
                    self.assertEqual([m.tool for m in left], [tool.name], (platform, tool.name))
                    self.assertEqual(machine.ran, [])
                else:
                    self.assertEqual(left, [], (platform, tool.name))

    def test_an_install_that_says_it_worked_and_did_not_stays_missing(self):
        machine = Machine(absent=["rust"], installs=False)
        left = T.ensure(machine, "linux", 4, lambda: True)
        self.assertEqual([m.tool for m in left], ["rust"])

    def test_a_failed_command_stops_that_install_and_not_the_next_tool(self):
        machine = Machine(absent=["rust", "node"])

        def run(args, timeout_s):
            rust = next(t for t in T.TOOLS if t.name == "rust").install["linux"].commands
            if args in rust:
                machine.ran.append(args)
                return Call(1, "", "refused")
            return machine(args, timeout_s)

        left = T.ensure(run, "linux", 4, lambda: True)
        self.assertEqual([m.tool for m in left], ["rust"])
        self.assertEqual(sum(a in next(t for t in T.TOOLS if t.name == "rust").install["linux"].commands
                             for a in machine.ran), 1)

    def test_elevation_is_asked_once_and_only_when_needed(self):
        asked = []
        T.ensure(Machine(), "linux", 4, lambda: asked.append(1) or True)
        self.assertEqual(asked, [])
        T.ensure(Machine(absent=["rust", "node", "git", "gh"]), "linux", 4, lambda: asked.append(1) or False)
        self.assertEqual(len(asked), 1)

    def test_a_failed_download_runs_none_of_that_install(self):
        machine = Machine(absent=["homebrew"])
        left = T.ensure(machine, "macos", 4, lambda: True, fetch=lambda item, home: False)
        self.assertEqual([m.tool for m in left], ["homebrew"])
        self.assertEqual(machine.ran, [])


class VersionTests(unittest.TestCase):
    def test_gh_needs_the_version_that_reads_its_logins_as_json(self):
        # Step 2 reads the stored logins with gh auth status --json, from gh 2.81.0.
        for platform in PLATFORMS:
            self.assertEqual([m.tool for m in all_missing(Machine(dict(GOOD, gh="gh version 2.80.0")), platform)],
                             ["gh"], platform)
            self.assertEqual(all_missing(Machine(dict(GOOD, gh="gh version 2.81.0 (2025-10-01)")), platform), [])

    def test_the_gh_that_linux_installs_is_new_enough(self):
        for platform in ("linux", "wsl"):
            fetch = next(t for t in T.TOOLS if t.name == "gh").install[platform].fetch
            self.assertEqual(len(fetch), 1)
            version = re.search(r"gh_(\d+(?:\.\d+)+)_linux_amd64\.deb\Z", fetch[0].url).group(1)
            self.assertGreaterEqual(tuple(int(n) for n in version.split(".")), (2, 81))

    def test_a_java_version_without_a_minor_number_is_read(self):
        self.assertEqual(all_missing(Machine(dict(GOOD, java="openjdk 17 2021-09-14")), "linux"), [])

    def test_java_is_read_from_its_first_line_only(self):
        # The third line names a 64-Bit VM, which is no version.
        lines = ["openjdk 11.0.22 2024-01-16", "OpenJDK Runtime Environment Temurin-11.0.22+7 (build 11.0.22+7)",
                 "OpenJDK 64-Bit Server VM Temurin-11.0.22+7 (build 11.0.22+7, mixed mode)"]
        old = all_missing(Machine(dict(GOOD, java=chr(10).join(lines))), "linux")
        self.assertEqual([m.tool for m in old], ["java"])
        new = [line.replace("11.0.22", "17.0.20") for line in lines]
        self.assertEqual(all_missing(Machine(dict(GOOD, java=chr(10).join(new))), "linux"), [])
        oracle = "java 21.0.2 2024-01-16 LTS" + chr(10) + "Java HotSpot(TM) 64-Bit Server VM (build 21.0.2+13-LTS-58)"
        self.assertEqual(all_missing(Machine(dict(GOOD, java=oracle)), "linux"), [])


class InstallShapeTests(unittest.TestCase):
    def installs(self):
        return [(t.name, p, i) for t in T.TOOLS for p, i in t.install.items()]

    def test_every_apt_install_reads_the_package_lists_first(self):
        # A fresh image has empty lists, and every install would fail.
        for name, platform, install in self.installs():
            for n, command in enumerate(install.commands):
                if "apt-get" in command and "install" in command:
                    self.assertIn(["sudo", "-n", "apt-get", "update"], install.commands[:n], (name, platform))

    def test_every_download_is_pinned_to_a_version_and_a_digest(self):
        for name, platform, install in self.installs():
            for item in install.fetch:
                self.assertNotIn("latest", item.url, name)
                self.assertTrue(item.url.startswith("https://"), name)
                self.assertRegex(item.sha256, r"\A[0-9a-f]{64}\Z", name)
            for command in install.commands:
                self.assertNotIn(command[0], ("curl", "wget"), (name, platform))

    def test_a_cut_flutter_install_is_repaired_by_running_it_again(self):
        tmp = Path(tempfile.mkdtemp(prefix="vadgr-flutter-"))
        try:
            source = tmp / "flutter-src"
            support.git(tmp, "init", "-q", str(source))
            (source / "bin").mkdir()
            (source / "bin" / "flutter").write_text("3.44.0\n", encoding="utf-8")
            support.git(source, "add", "-A")
            support.git(source, "commit", "-q", "-m", "release")
            support.git(source, "tag", "3.44.0")
            home = tmp / "home"
            install = next(t for t in T.TOOLS if t.name == "flutter").install["linux"]
            commands = [[part.replace(T.FLUTTER_URL, source.as_uri()) for part in T._fill(c, home)]
                        for c in install.commands]

            def run_all():
                for command in commands:
                    if command[0] == "git":
                        support.git(tmp, *command[1:])

            # A cut after the folder was made, with a stray half file in it.
            (home / "tools" / "flutter" / "bin").mkdir(parents=True)
            (home / "tools" / "flutter" / "bin" / "flutter").write_text("half", encoding="utf-8")
            run_all()
            run_all()
            self.assertEqual((home / "tools" / "flutter" / "bin" / "flutter").read_text(encoding="utf-8"), "3.44.0\n")
            self.assertEqual(support.git(home / "tools" / "flutter", "describe", "--tags").stdout.strip(), "3.44.0")
            self.assertEqual(support.git(home / "tools" / "flutter", "config", "remote.origin.url").stdout.strip(),
                             source.as_uri())
            for command in install.commands[:-1]:
                self.assertEqual(command[0], "git")
        finally:
            support.discard(tmp)

    def test_flutter_fetches_its_own_sdk_under_the_install_time_limit(self):
        # Its first run downloads the Dart SDK, longer than a check may take.
        for platform in ("windows", "linux", "macos"):
            tool = next(t for t in T.TOOLS if t.name == "flutter")
            last = tool.install[platform].commands[-1]
            self.assertEqual(last, tool.check[platform] + ["--machine"], platform)

    def test_the_locks_a_killed_git_leaves_are_removed_before_the_flutter_install(self):
        home = Path(tempfile.mkdtemp(prefix="vadgr-flutter-"))
        try:
            git_dir = home / "tools" / "flutter" / ".git"
            git_dir.mkdir(parents=True)
            for name in ("index.lock", "shallow.lock"):
                (git_dir / name).write_text("", encoding="utf-8")
            machine = Machine(absent=["flutter"])
            seen = []

            def run(args, timeout_s):
                if args[:2] == ["git", "init"]:
                    seen.append(sorted(p.name for p in git_dir.iterdir()))
                return machine(args, timeout_s)

            T.ensure(run, "linux", 6, lambda: True, home, fetch=machine.fetch)
            self.assertEqual(seen, [[]])
        finally:
            support.discard(home)

    def test_every_lock_a_flutter_fetch_can_leave_is_listed(self):
        stale = next(t for t in T.TOOLS if t.name == "flutter").install["linux"].stale
        names = {s.rpartition("/.git/")[2] for s in stale}
        self.assertTrue({"index.lock", "shallow.lock", "packed-refs.lock", "refs/tags/3.44.0.lock"} <= names)

    def test_a_lock_that_cannot_be_removed_skips_that_install_and_raises_nothing(self):
        home = Path(tempfile.mkdtemp(prefix="vadgr-flutter-"))
        try:
            (home / "tools" / "flutter" / ".git" / "index.lock").mkdir(parents=True)
            machine = Machine(absent=["flutter"])
            left = T.ensure(machine, "linux", 6, lambda: True, home, fetch=machine.fetch)
            self.assertIn("flutter", [m.tool for m in left])
            self.assertFalse(any(c[0] == "git" and "android-sdk-license" not in c for c in machine.ran))
        finally:
            support.discard(home)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vadgr-fetch-"))
        self.source = self.tmp / "source.bin"
        self.source.write_bytes(b"the package")
        self.digest = hashlib.sha256(b"the package").hexdigest()

    def tearDown(self):
        support.discard(self.tmp)

    def test_a_download_with_its_digest_is_kept(self):
        item = T.Fetch(self.source.as_uri(), "{home}/tools/p.bin", self.digest)
        self.assertTrue(T.download(item, self.tmp / "home"))
        self.assertEqual((self.tmp / "home" / "tools" / "p.bin").read_bytes(), b"the package")

    def test_a_download_with_another_digest_is_refused_and_leaves_nothing(self):
        item = T.Fetch(self.source.as_uri(), "{home}/tools/p.bin", "0" * 64)
        self.assertFalse(T.download(item, self.tmp / "home"))
        self.assertEqual([p.name for p in (self.tmp / "home" / "tools").iterdir()], [])

    def test_a_download_that_cannot_be_read_is_refused(self):
        item = T.Fetch((self.tmp / "absent.bin").as_uri(), "{home}/tools/p.bin", self.digest)
        self.assertFalse(T.download(item, self.tmp / "home"))

    def test_a_broken_http_answer_is_refused_and_leaves_nothing(self):
        item = T.Fetch(self.source.as_uri(), "{home}/tools/p.bin", self.digest)

        class Broken:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read1(self, size):
                raise http.client.IncompleteRead(b"part")

        with mock.patch.object(T.urllib.request, "urlopen", lambda url, timeout: Broken()):
            self.assertFalse(T.download(item, self.tmp / "home"))
        self.assertEqual(list((self.tmp / "home" / "tools").iterdir()), [])

    def test_a_trickle_is_ended_by_the_whole_time_limit(self):
        # One byte at a time: a read of a large block would wait for all of it.
        item = T.Fetch(self.source.as_uri(), "{home}/tools/p.bin", self.digest)
        clock = support.FakeClock()

        class Trickle:
            def __init__(self):
                self.left = b"the package"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, size=-1):
                data, self.left = self.left, b""
                return data

            def read1(self, size=-1):
                clock.sleep(1)
                data, self.left = self.left[:1], self.left[1:]
                return data

        with mock.patch.object(T.urllib.request, "urlopen", lambda url, timeout: Trickle()), \
                mock.patch.object(T.time, "monotonic", clock.monotonic), mock.patch.object(T, "_FETCH_TOTAL_S", 5):
            self.assertFalse(T.download(item, self.tmp / "home"))
        self.assertEqual(list((self.tmp / "home" / "tools").iterdir()), [])

    def test_a_download_past_its_whole_time_limit_is_refused(self):
        # The read timeout alone lets a trickle run for ever.
        item = T.Fetch(self.source.as_uri(), "{home}/tools/p.bin", self.digest)
        with mock.patch.object(T, "_FETCH_TOTAL_S", -1):
            self.assertFalse(T.download(item, self.tmp / "home"))
        self.assertEqual(list((self.tmp / "home" / "tools").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
