"""setup --check: every step is verified and nothing is changed."""
import contextlib
import io
import json
import unittest
from unittest import mock

from tests.fake_github import BOT, DOCS, STORE
from tests.support import git, retirement
from tests.test_awake import GOOD as SET
from tests.test_setup_steps import LOCK_PLATFORM, StepsCase
from tests.test_toolchain import Machine

from commands import check, machine_lock, setup
from commands.admission import Outcome
from revival import units
from supervisor.pairs import PairStore, SkillClone

NAMES = ["identity", "credentials and protections", "the tailnet", "common toolchain", "profile toolchain",
         "device toolchain", "forks, clones and the ledger", "supervisor and revival", "register and heartbeat",
         "the admission test"]


class CheckCase(StepsCase):
    def setUp(self):
        super().setUp()
        self.read_back = None

    def unit(self, platform, host_id, home, run, **kw):
        case, unit = self, super().unit(platform, host_id, home, run, **kw)
        type(unit).problem = lambda _: case.read_back
        return unit

    def admitted(self):
        self.outcomes = [Outcome("package", "pass", "")]
        code, out = self.run_setup()
        self.assertEqual(code, 0, out)
        self.with_flutter()

    def with_flutter(self):
        """The fake machine installs nothing in the home."""
        self.flutter = self.home / "tools" / "flutter" / "bin" / "cache" / "flutter.version.json"
        self.flutter.parent.mkdir(parents=True)
        self.flutter.write_text('{"flutterVersion": "3.44.0"}', encoding="utf-8")

    def check(self, *extra, platform="windows", hostname="M1") -> tuple[int, dict[int, tuple[str, list[str]]]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(setup, "host_platform", lambda: platform), \
                mock.patch("commands.machine_lock.host_platform", lambda: LOCK_PLATFORM), \
                mock.patch.object(setup, "run_tool", self.machine), \
                mock.patch.object(check, "os_hostname", lambda p: hostname), \
                mock.patch("commands.windows_lock.home_identity", lambda: self.windows_home), \
                mock.patch.object(check, "user_home", lambda: self.user), \
                mock.patch.object(check, "Unit", self.unit):
            code = setup.main(["--home", str(self.home), "--clone", str(self.owner),
                               "--github-url", self.hub.as_uri(), "--check", *extra])
        self.out, steps, step = out.getvalue().splitlines(), {}, 0
        for line in self.out:
            if line.startswith("  - "):
                steps[step][1].append(line[4:])
            else:
                number, _, rest = line.partition(" ")
                step = int(number)
                name = NAMES[step - 1]
                self.assertTrue(rest.startswith(name + " "), line)
                steps[step] = (rest.removeprefix(name + " "), [])
        return code, steps

    def files(self, root) -> dict:
        """Every file, folder and link under a folder, with its bytes."""
        return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


class CheckTests(CheckCase):
    def only(self, step: int, state: str, text: str, **kw) -> None:
        """That step alone does not pass, and it says why."""
        code, steps = self.check(**kw)
        self.assertEqual({n: s for n, (s, _) in steps.items() if s != "pass"}, {step: state}, self.out)
        self.assertIn(text, " ".join(steps[step][1]))
        self.assertEqual((code, len(steps)), (1, 10))

    def test_an_admitted_host_passes_every_step(self):
        self.admitted()
        code, steps = self.check()
        self.assertEqual((code, steps), (0, {n: ("pass", []) for n in range(1, 11)}))

    def test_a_host_that_waits_says_so_at_its_last_step(self):
        self.run_setup()
        self.with_flutter()
        self.only(10, "blocked", "not admitted")

    def test_the_identity_file(self):
        self.admitted()
        path = self.home / "host.json"
        held = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
        self.only(1, "refused", "host.json is not there")
        path.write_text(json.dumps({**held, "host_id": "vadgr-macos-01"}), encoding="utf-8")
        self.only(1, "refused", "names another host")
        path.write_text("{", encoding="utf-8")
        self.only(1, "refused", "cannot be read")

    def test_a_wsl_host_whose_windows_host_is_not_set_up(self):
        self.run_setup(platform="wsl")
        self.assertEqual(self.check(platform="wsl")[1][1][0], "pass", self.out)
        for home in (None, {**self.windows_home, "machine_id": "m2"}):
            self.windows_home = home
            step = self.check(platform="wsl")[1][1]
            self.assertEqual(step[0], "refused", home)
            self.assertIn("C:\\vadgr\\host.json", " ".join(step[1]), home)

    def test_the_connectors(self):
        self.admitted()
        path = self.user / ".claude" / "settings.json"
        path.write_text("{}", encoding="utf-8")
        self.only(2, "refused", "connectors")
        path.write_text("[", encoding="utf-8")
        self.only(2, "refused", "cannot be read")

    def test_a_protection(self):
        self.admitted()
        self.machine.github.scopes = "repo"
        _, steps = self.check()
        self.assertEqual(steps[2][0], "refused")
        self.assertEqual({steps[n][0] for n in (1, 3, 4, 5, 6, 7, 8, 9, 10)}, {"pass"})

    def test_an_agent_that_is_not_logged_in(self):
        self.admitted()
        self.machine.github.agent = {"loggedIn": False}
        self.only(2, "refused", "not logged in")

    def test_the_connectors_of_another_account_are_neither_judged_nor_changed(self):
        # With a login that is not the agents', the settings can be the owner's own.
        path = self.user / ".claude" / "settings.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        self.machine.github.scopes = "repo"
        self.assertNotEqual(self.run_setup()[0], 0)
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")
        _, steps = self.check()
        self.assertEqual(steps[2][0], "refused")
        self.assertNotIn("connectors", " ".join(steps[2][1]))

    def test_the_tailnet_is_read_and_never_joined(self):
        self.admitted()
        (self.home / "credentials").mkdir(parents=True)
        (self.home / "credentials" / "tailscale.key").write_text("k", encoding="utf-8")
        self.machine.joined = False
        self.only(3, "refused", "NeedsLogin")
        self.assertEqual(self.machine.upped, [])
        self.machine.joined, self.machine.node = True, "OTHER"
        self.only(3, "refused", "name on the tailnet")

    def test_a_tool_that_is_missing_is_named_with_its_command_and_not_installed(self):
        self.admitted()
        for step, tool in ((4, "node"), (5, "dotnet"), (6, "java")):
            with self.subTest(tool):
                self.machine.machine = Machine(absent=[tool])
                self.only(step, "blocked", tool)
                self.assertIn("winget install", " ".join(self.out))
                self.assertEqual(self.machine.machine.ran, [])

    def test_flutter_is_read_and_never_started(self):
        # Its command fetches an SDK on its first run, and locks its folder on each.
        self.admitted()
        seen = []
        run, self.machine.machine = self.machine.machine, lambda args, timeout_s, **kw: seen.append(args) or run(args, timeout_s, **kw)
        self.assertEqual(self.check()[0], 0)
        self.assertTrue(seen)
        self.assertFalse([args for args in seen if "flutter" in args[0]])
        self.machine.machine = run
        for text, why in (('{"flutterVersion": "3.43.9"}', "needs ==3.44.0"), ("{", "is not installed"), ("[]", "is not installed"),
                          ("{}", "is not installed"), ('{"flutterVersion": 5}', "gives no version"), (None, "is not installed")):
            with self.subTest(text):
                self.flutter.unlink() if text is None else self.flutter.write_text(text, encoding="utf-8")
                self.only(6, "blocked", f"flutter {why}")

    def test_the_constants_are_read_from_the_control_branch_itself(self):
        self.admitted()
        for text in ("{", "{}", None):
            with self.subTest(text):
                path = self.owner / "constants.json"
                held = path.read_bytes()
                path.unlink() if text is None else path.write_text(text, encoding="utf-8")
                self.publish()
                steps = self.check()[1]
                self.assertEqual({n: state for n, (state, _) in steps.items() if state != "pass"}, {2: "refused", 7: "refused"})
                self.assertIn("nobody knows what only the owner may change", steps[2][1][0])
                self.assertIn("constants.json on the control branch is missing or not valid", steps[7][1][0])
                path.write_bytes(held)
                self.publish()
        self.assertEqual(self.check()[0], 0)

    def test_each_part_of_step_7(self):
        self.admitted()
        product, docs, config = self.home / "repos" / "vadgr", self.home / "repos" / "docs", self.home / "supervisor" / "config"
        fork = f"repos/{BOT}/vadgr"
        answers = self.machine.github.answers

        def away(path):
            return (lambda: path.rename(path.with_name("away"))), (lambda: path.with_name("away").rename(path))

        def remote(path, name):
            url = git(path, "remote", "get-url", name).stdout.strip()
            return (lambda: git(path, "remote", "set-url", name, "elsewhere")), (lambda: git(path, "remote", "set-url", name, url))

        def unset(path):
            return (lambda: git(path, "config", "core.fsync", "none")), (lambda: git(path, "config", "core.fsync", "all"))

        held, kept = answers[fork], config.read_bytes()
        for name, (harm, mend), text in (
                ("fork", ((lambda: answers.pop(fork)), (lambda: answers.update({fork: held}))), "no fork"),
                ("other fork", ((lambda: answers.update({fork: {"fork": False}})), (lambda: answers.update({fork: held}))), "not a fork"),
                ("clone", away(product), "vadgr is not there"),
                ("docs", away(docs), "docs is not there"),
                ("skill", away(self.skill), "skill is not there"),
                ("origin", remote(product, "origin"), "another origin"),
                ("upstream", remote(product, "upstream"), "another upstream"),
                ("settings", unset(product), "core.fsync"),
                ("config", ((lambda: config.write_text("{}", encoding="utf-8")), (lambda: config.write_bytes(kept))), "config"),
                ("ledger", away(self.home / "ledger"), "the ledger"),
                ("store", away(self.hub / f"{STORE}.git"), "the snapshot store")):
            with self.subTest(name):
                harm()
                try:
                    _, steps = self.check()
                    self.assertEqual(steps[7][0], "refused")
                    self.assertIn(text, " ".join(steps[7][1]))
                    self.assertEqual(len(steps), 10)
                    self.assertTrue(all(line.startswith("  - ") or line[0].isdigit() for line in self.out), self.out)
                finally:
                    mend()
        self.assertEqual(self.check()[0], 0)

    def test_a_config_of_other_clones_is_not_this_hosts(self):
        self.admitted()
        path = self.home / "supervisor" / "config"
        held = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**held, "store_url": "elsewhere"}), encoding="utf-8")
        self.only(7, "refused", "config")

    def test_each_part_of_step_8(self):
        self.admitted()
        commit = PairStore(self.home, SkillClone(self.skill)).read().installed
        pair = next(p for p in (self.home / "supervisor" / "bin" / commit).rglob("*") if p.is_file())
        launcher = self.home / "revival" / "app" / "revival" / "launcher.py"
        for path, text in ((pair, "the copy"), (launcher, "the launcher"),
                           (self.home / "agent" / ".claude" / "settings.json", "the hook"),
                           (self.home / "revival" / "path", "path")):
            with self.subTest(str(path)):
                held = path.read_bytes()
                path.unlink()
                self.only(8, "blocked", text)
                path.write_bytes(held)
        settings, book = self.home / "agent" / ".claude" / "settings.json", PairStore(self.home, SkillClone(self.skill))._state.path("pairs")
        for path, text, why in ((settings, "{}", "the hook"), (settings, '{"hooks": {}}', "the hook"), (book, "{", "the record of the pairs")):
            with self.subTest(text):
                held = path.read_bytes()
                path.write_text(text, encoding="utf-8")
                self.only(8, "blocked", why)
                path.write_bytes(held)
        self.machine.is_set["powershell"] = json.dumps({**SET, "STANDBYIDLE": 1800})
        self.only(8, "blocked", "this machine sleeps after 1800 s")
        self.assertEqual(self.machine.repaired, [])          # it reads, and setup repairs
        self.machine.is_set["powershell"] = json.dumps(SET)
        self.read_back = "the revival unit is not there: gone"
        self.only(8, "blocked", "the revival unit is not there: gone")

    def test_the_link_of_the_skill(self):
        self.admitted()
        link = self.home / "agent" / ".claude" / "skills" / "vadgr"
        link.rmdir() if LOCK_PLATFORM == "windows" else link.unlink()
        self.only(8, "blocked", "the skill is not linked")
        units.link_skill(self.home, self.owner)
        self.only(8, "blocked", "the skill is not linked")

    def test_a_host_that_the_ledger_does_not_know(self):
        self.admitted()
        git(self.home / "ledger", "checkout", "-q", "--orphan", "other")
        git(self.home / "ledger", "rm", "-q", "-rf", ".")
        git(self.home / "ledger", "commit", "-q", "--allow-empty", "-m", "empty")
        self.only(9, "blocked", "no setup record")

    def test_the_ledger_and_the_host_say_the_same_of_its_admission(self):
        self.admitted()
        enabled = self.home / "enabled"
        held = enabled.read_bytes()
        enabled.unlink()
        _, steps = self.check()
        self.assertEqual((steps[9][0], steps[10][0]), ("blocked", "blocked"))
        self.assertIn("admitted", " ".join(steps[9][1]))
        enabled.write_bytes(held)
        ledger = setup.Ledger(self.home / "ledger", "vadgr-win-01", self.url(DOCS), lock_path=self.home / "ledger.lock")
        ledger.append("setup", {"state": "waiting", "reason": "x"})
        self.only(9, "blocked", "waiting")

    def test_a_retirement_that_this_clone_has(self):
        self.admitted()
        ledger = setup.Ledger(self.home / "ledger", "vadgr-win-01", self.url(DOCS), lock_path=self.home / "ledger.lock")
        retirement(ledger, "vadgr-win-01")
        self.only(9, "blocked", "retired")

    def test_no_refusal_hides_a_later_fault(self):
        code, steps = self.check()
        self.assertEqual(code, 1)
        self.assertEqual({n for n, (s, _) in steps.items() if s == "pass"}, {3, 4, 5})
        self.assertEqual(len(steps), 10)

    def test_without_the_signed_settings_the_clones_are_not_guessed(self):
        self.admitted()
        (self.owner / "authority" / "settings.json").unlink()
        self.publish()
        _, steps = self.check()
        self.assertEqual((steps[2][0], steps[7][0]), ("refused", "refused"))
        self.assertIn("settings", " ".join(steps[7][1]))

    def test_a_machine_that_is_no_host_stops_at_the_first_step(self):
        code, steps = self.check(hostname="NOBODY")
        self.assertEqual((code, list(steps)), (5, [1]))


class NothingChangesTests(CheckCase):
    def same(self):
        def seen():
            owner = {name: held for name, held in self.files(self.owner).items() if name.replace("\\", "/").split("/")[0] != ".git"}
            return self.files(self.home) if self.home.exists() else None, self.files(self.user), self.files(self.hub), owner
        before = seen()
        forks, records = list(self.fork_calls), list(self.units)
        self.machine.machine.ran.clear()
        result = self.check()
        for a, b in zip(before, seen()):
            self.assertEqual(a, b)
        self.assertEqual((self.fork_calls, self.units), (forks, records))
        self.assertEqual((self.machine.machine.ran, self.machine.upped, self.machine.machine.fetched), ([], [], []))
        return result

    def test_a_whole_host_is_the_same_after(self):
        self.admitted()
        self.assertEqual(self.same()[0], 0)

    def test_a_broken_host_is_the_same_after(self):
        self.admitted()
        (self.home / "host.json").unlink()
        (self.home / "enabled").unlink()
        (self.user / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
        self.machine.machine = Machine(absent=["node", "java"])
        self.same()

    def test_a_machine_that_setup_never_saw_gets_no_folder(self):
        self.same()
        self.assertFalse(self.home.exists())

    def test_it_answers_while_the_machine_lock_is_held(self):
        self.admitted()
        with mock.patch("commands.machine_lock.host_platform", lambda: LOCK_PLATFORM):
            lock = machine_lock.MachineLock(self.home, machine_lock.Holder("vadgr-win-01", "s", "cell", "2026-12-13T00:00:00Z", 1))
            self.assertTrue(lock.acquire(timeout_s=0))
        try:
            self.assertEqual(self.check()[0], 0)
        finally:
            lock.release()

    def test_it_is_not_given_with_readmit(self):
        self.admitted()
        with self.assertRaises(SystemExit) as stop:
            self.check("--readmit")
        self.assertNotEqual(stop.exception.code, 0)
        self.assertTrue((self.home / "enabled").exists())


if __name__ == "__main__":
    unittest.main()
