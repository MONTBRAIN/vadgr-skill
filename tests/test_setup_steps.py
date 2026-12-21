import contextlib
import getpass
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import VERSION_ONE
from tests.test_awake import GOOD as SET, Machine as Awake, right
from tests.fake_github import BOT, CEILING, DOCS, NAMED, PRODUCTS, SETTINGS, SKILL, STORE, FakeGitHub, empty_home
from tests.support import SET_ONE, discard, full_constants, git
from tests.test_clones import HubCase
from tests.test_toolchain import Machine

from commands import setup
from commands.admission import Outcome
from commands.probes import Call
from commands.toolchain import TOOLS, Missing
from ledger.store import Ledger, LedgerUnreachable
from supervisor.pairs import PairStore, SkillClone
from supervisor.process import read_config

# The machine lock is the one of the system the test runs on, whatever
# platform a test gives setup.
LOCK_PLATFORM = "windows" if os.name == "nt" else "linux"


class FullMachine:
    """GitHub, the tailnet, the tools and the forks of one protected machine."""

    def __init__(self, case, node="M1"):
        self.case, self.github = case, FakeGitHub()
        self.machine = Machine()
        self.node, self.joined, self.key_works = node, True, True
        self.upped: list[list[str]] = []
        self.checks = [c for t in TOOLS for c in t.check.values()]
        self.is_set, self.repaired = right(getpass.getuser()), []

    def __call__(self, args, timeout_s, cwd=None, env=None, alone=False):
        if args[:2] == ["tailscale", "status"]:
            state = {"BackendState": "Running" if self.joined else "NeedsLogin",
                     "Self": {"HostName": self.node, "TailscaleIPs": ["100.64.0.1"], "Online": True}}
            return Call(0, json.dumps(state), "")
        if args[:2] == ["tailscale", "up"]:
            self.upped.append(args)
            self.joined = self.key_works
            return Call(0 if self.key_works else 1, "", "" if self.key_works else "refused")
        if args[:3] == ["gh", "repo", "fork"]:
            answer = self.case.run_tool(args, timeout_s)
            name = args[3].rpartition("/")[2]
            self.github.answers[f"repos/{BOT}/{name}"] = {"fork": True, "parent": {"full_name": args[3]}}
            return answer
        if args[0] == "powercfg.exe":
            self.repaired.append(args)
            self.is_set["powershell"] = json.dumps(SET)
            return Call(0, "", "")
        if args[0] in ("powershell.exe", "pmset", "defaults", "fdesetup"):
            return Awake(**self.is_set)(args, timeout_s)
        home = self.case.home.as_posix()
        if args[:3] in (["claude", "mcp", "get"], ["claude", "mcp", "add"]):
            said = self.machine([part.replace(home, "{home}") for part in args], timeout_s)
            return Call(said.code, said.out.replace("{home}", home), said.why)
        # What the owner's credentials check reads: git's credential helpers and a Mac's keychain.
        if args[0] in ("gh", "claude", "cmdkey", "security") or args[:2] == ["git", "config"]:
            if args in self.checks:
                return self.machine(args, timeout_s)
            return self.github(args, timeout_s)
        return self.machine([part.replace(home, "{home}") for part in args], timeout_s)


class StepsCase(HubCase):
    def setUp(self):
        super().setUp()
        self.user = empty_home(self.tmp)
        self.windows_home = {"schema": 1, "host_id": "vadgr-win-01", "machine_id": "m1", "platform": "windows"}  # C:\vadgr\host.json
        # The control branch lives in the docs repository of the hub.
        self.owner = self.tmp / "owner"
        git(self.tmp, "clone", "-q", self.url(DOCS), str(self.owner))
        git(self.owner, "config", "user.name", "o")
        git(self.owner, "config", "user.email", "o@vadgr.invalid")
        git(self.owner, "checkout", "-q", "--orphan", "control")
        git(self.owner, "rm", "-q", "-rf", ".")
        (self.owner / "authority").mkdir()
        for name, obj in (("hosts.json", VERSION_ONE), ("constants.json", full_constants(repositories={**SET_ONE["repositories"], **NAMED})),
                          ("authority/ceiling.json", CEILING), ("authority/settings.json", SETTINGS)):
            (self.owner / name).write_text(json.dumps(obj), encoding="utf-8")
        self.publish()
        self.skill = self.home / "skill"
        self.machine = FullMachine(self)
        self.outcomes = [Outcome("package", "blocked", "no script yet")]
        self.units, self.unit_problem, self.supervised, self.up = [], None, [], "supervisor started"
        self.throughs = []

    def admit(self, work, platform, products):
        # The cells themselves are proved in test_admission.
        return self.outcomes

    def unit(self, platform, host_id, home, run, **kw):
        case = self

        class Unit:
            def install(self):
                case.units.append((platform, host_id, "install"))
                return case.unit_problem

            def start(self):
                case.units.append((platform, host_id, "start"))
                return None
        return Unit()

    def supervise(self, home, through=None):
        self.supervised.append(home)
        self.throughs.append(through)
        return self.up

    def publish(self):
        git(self.owner, "add", "-A")
        git(self.owner, "commit", "-q", "-m", "records")
        git(self.owner, "push", "-q", "origin", "control")

    def run_setup(self, *extra, platform="windows", hostname="M1", elevated=True) -> tuple[int, list[str]]:
        docs = self.home / "repos" / "docs"
        for path, repo in ((self.skill, SKILL), (docs, DOCS)):      # the bootstrap's two clones
            if not path.exists():
                git(self.tmp, "clone", "-q", self.url(repo), str(path))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(setup, "host_platform", lambda: platform), \
                mock.patch("commands.machine_lock.host_platform", lambda: LOCK_PLATFORM), \
                mock.patch.object(setup, "os_hostname", lambda p: hostname), \
                mock.patch("commands.windows_lock.home_identity", lambda: self.windows_home), \
                mock.patch.object(setup, "run_tool", self.machine), \
                mock.patch.object(setup, "user_home", lambda: self.user), \
                mock.patch.object(setup, "is_elevated", lambda run, platform: elevated), \
                mock.patch.object(setup, "sleep", self.clock.sleep), \
                mock.patch.object(setup, "Unit", self.unit), mock.patch.object(setup, "supervise", self.supervise), \
                mock.patch.object(setup.admission, "admit", self.admit):
            code = setup.main(["--home", str(self.home), "--clone", str(docs),
                               "--github-url", self.hub.as_uri(), *extra])
        return code, out.getvalue().splitlines()

    def states(self) -> dict[int, str]:
        log = json.loads((self.home / "logs" / "setup.json").read_text(encoding="utf-8"))
        return {s["step"]: s["state"] for s in log["steps"]}

    def reasons(self, step: int) -> list[str]:
        log = json.loads((self.home / "logs" / "setup.json").read_text(encoding="utf-8"))
        return next(s["reasons"] for s in log["steps"] if s["step"] == step)

    def record(self, host_id="vadgr-win-01") -> list[dict]:
        bare = self.hub / f"{DOCS}.git"
        shown = git(bare, "show", f"ledger:hosts/{host_id}/records.jsonl", check=False).stdout
        return [json.loads(l) for l in shown.split(chr(10)) if l]


class FullRunTests(StepsCase):
    def test_setup_runs_every_step_on_a_protected_machine(self):
        code, out = self.run_setup()
        self.assertEqual(self.states(), {1: "pass", 2: "pass", 3: "pass", 4: "pass", 5: "pass", 6: "pass", 7: "pass",
                                         8: "pass", 9: "pass", 10: "blocked"}, out)
        self.assertEqual(code, 1)
        for name in ("vadgr", "vadgr-mobile", "docs", "skill"):
            self.assertTrue((self.home / "repos" / name / ".git").exists(), name)
            self.assertEqual(git(self.home / "repos" / name, "config", "core.fsync").stdout.strip(), "all")
        self.assertEqual(git(self.skill, "config", "core.fsync").stdout.strip(), "all")
        self.assertTrue((self.home / "ledger" / "lease.json").exists())

    def test_the_first_host_creates_the_ledger_with_the_lease_of_the_constants(self):
        self.run_setup()
        lease = json.loads(git(self.hub / f"{DOCS}.git", "show", "ledger:lease.json").stdout)
        self.assertEqual((lease["holder"], lease["fencing_number"], lease["duration_s"]), ("vadgr-win-01", 1, 900))

    def test_the_supervisor_gets_what_a_start_needs(self):
        self.run_setup()
        config = read_config(self.home)
        self.assertEqual((config.ledger_url, config.control_branch), (self.url(DOCS), "control"))
        self.assertEqual((config.home_repo, config.store_url), (DOCS, self.url(STORE)))
        origins = {c.path: (c.origin, c.upstream) for c in config.clones}
        # A host works in its fork of the skill repository, as in a product's.
        self.assertEqual((origins["skill"], origins["repos/skill"], origins["repos/docs"]),
                         ((self.url(SKILL), None), (self.url(f"{BOT}/skill"), self.url(SKILL)), (self.url(DOCS), None)))
        for clone in config.clones:
            self.assertEqual(git(self.home / clone.path, "remote", "get-url", "origin").stdout.strip(), clone.origin)
            if clone.upstream is not None:
                self.assertEqual(git(self.home / clone.path, "remote", "get-url", "upstream").stdout.strip(), clone.upstream)
        self.assertEqual(len(config.clones), 5)
        self.assertEqual(sum(c.upstream is not None for c in config.clones), 3)

    def test_step_8_leaves_everything_that_a_revival_needs(self):
        self.run_setup()
        tip = git(self.skill, "rev-parse", "HEAD").stdout.strip()
        store = PairStore(self.home, SkillClone(self.skill))
        self.assertEqual(store.read().installed, tip)
        self.assertTrue(store.sound(tip))
        self.assertTrue((self.home / "revival" / "app").is_dir())
        self.assertEqual((self.home / "revival" / "path").read_text(encoding="utf-8"), os.environ["PATH"])
        settings = json.loads((self.home / "agent" / ".claude" / "settings.json").read_text())
        self.assertIn("hook.py", json.dumps(settings))
        self.assertIn("meter.py", settings["statusLine"]["command"])
        self.assertTrue((self.home / "agent" / ".claude" / "skills" / "vadgr" / "supervisor" / "process.py").exists())
        self.assertEqual(self.units, [("windows", "vadgr-win-01", "install")])
        self.assertEqual(self.supervised, [])                 # not admitted, so nothing is started

    def test_step_8_puts_the_machine_right(self):
        self.machine.is_set["powershell"] = json.dumps({**SET, "STANDBYIDLE": 1800})
        self.run_setup()
        self.assertEqual((self.states()[8], self.machine.repaired), ("pass", [["powercfg.exe", "/change", "standby-timeout-ac", "0"]]))

    def test_the_folders_of_this_host_are_looked_at(self):
        asked = []
        with mock.patch("commands.steps.shelf.needs", lambda run, platform, homes: asked.append(homes) or [Missing("shelf", "shelf: none", [], False, True)]):
            self.run_setup()
        self.assertEqual((self.states()[8], asked[0]), ("blocked", (Path.home(), self.home)))

    def test_what_only_a_person_can_set_blocks_step_8_and_stops_nothing_else_of_it(self):
        self.machine.is_set["powershell"] = json.dumps({**SET, "auto": "0"})
        self.run_setup()
        self.assertEqual((self.states()[8], len(self.reasons(8))), ("blocked", 1))
        self.assertIn("log on", self.reasons(8)[0])
        self.assertNotIn("run:", self.reasons(8)[0])
        self.assertEqual(self.units, [("windows", "vadgr-win-01", "install")])

    def test_the_owner_accepts_a_login_by_hand(self):
        self.machine.is_set["powershell"] = json.dumps({**SET, "auto": "0"})
        for hosts, state in ((["vadgr-win-01"], "pass"), (["vadgr-macos-01"], "blocked"), ("vadgr-win-01", "blocked")):
            (self.owner / "authority" / "settings.json").write_text(json.dumps({**SETTINGS, "login_by_hand": hosts}), encoding="utf-8")
            self.publish()
            self.run_setup()
            self.assertEqual(self.states()[8], state, hosts)

    def test_a_skill_clone_of_another_repository_is_refused_and_left_alone(self):
        git(self.tmp, "clone", "-q", self.url(DOCS), str(self.skill))
        self.run_setup()
        self.assertEqual(self.states()[7], "refused")
        self.assertTrue(any("skill" in r for r in self.reasons(7)), self.reasons(7))
        self.assertEqual(git(self.skill, "remote", "get-url", "origin").stdout.strip(), self.url(DOCS))

    def test_step_8_starts_no_commit_that_a_host_marked_bad(self):
        self.run_setup()
        good = git(self.skill, "rev-parse", "HEAD").stdout.strip()
        (self.skill / "more.py").write_text("x = 1\n")
        git(self.skill, "add", "-A")
        git(self.skill, "-c", "user.name=w", "-c", "user.email=w@vadgr.invalid", "commit", "-q", "-m", "one more")
        tip = git(self.skill, "rev-parse", "--abbrev-ref", "origin/HEAD").stdout.strip().removeprefix("origin/")
        git(self.skill, "push", "-q", "origin", f"HEAD:{tip}")
        bad = git(self.skill, "rev-parse", "HEAD").stdout.strip()
        other = Ledger(self.tmp / "other", "vadgr-linux-01", self.url(DOCS), lock_path=self.tmp / "other.lock")
        other.create_or_join(None)
        other.append("canary", {"commit": bad, "result": "taken", "date": "2026-12-13T12:00:00Z"})
        other.append("canary", {"commit": bad, "result": "bad", "why": "x"})
        other.push()
        discard(self.home / "supervisor")        # a host that never ran a pair
        self.run_setup()
        self.assertEqual(PairStore(self.home, SkillClone(self.skill)).read().installed, good)

    def test_a_ledger_that_goes_away_after_step_7_blocks_step_8(self):
        with mock.patch.object(setup, "_ledger_now", mock.Mock(side_effect=LedgerUnreachable("no route"))):
            self.run_setup()
        self.assertEqual(self.states()[8], "blocked")
        self.assertIn("no route", " ".join(self.reasons(8)))

    def test_a_unit_that_cannot_be_installed_blocks_and_the_rest_runs(self):
        self.unit_problem = "the scheduler says no"
        code, out = self.run_setup()
        self.assertEqual((self.states()[8], self.states()[9]), ("blocked", "pass"))
        self.assertIn("the scheduler says no", "\n".join(out))

    def test_an_admitted_host_starts_its_loop(self):
        self.outcomes = [Outcome("package", "pass", "")]
        code, out = self.run_setup()
        self.assertEqual((code, self.states()[10], len(self.supervised)), (0, "pass", 1), out)
        self.assertIn("supervisor started", "\n".join(out))

    def test_a_loop_that_does_not_start_is_not_a_pass(self):
        self.outcomes, self.up = [Outcome("package", "pass", "")], None
        code, out = self.run_setup()
        self.assertEqual(code, 1)
        self.assertTrue((self.home / "enabled").exists())       # admitted all the same: the revival will try

    def test_the_host_is_registered_as_waiting(self):
        self.run_setup()
        records = self.record()
        self.assertEqual([r["kind"] for r in records], ["expiry", "setup-steps", "setup", "admission", "setup"])
        self.assertEqual({r["body"]["state"] for r in records if r["kind"] == "setup"}, {"waiting"})
        self.assertEqual([s["step"] for s in records[1]["body"]["steps"]], [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertFalse((self.home / "enabled").exists())

    def test_a_ledger_that_refuses_the_registration_is_a_blocked_step_not_a_crash(self):
        def append(ledger, kind, body):
            raise setup.LedgerConflict("a stray file in the ledger clone")

        with mock.patch.object(setup.Ledger, "append", append):
            self.run_setup()
        self.assertEqual((self.states()[9], self.states()[10]), ("blocked", "blocked"))
        self.assertIn("a stray file in the ledger clone", " ".join(self.reasons(9)))

    def test_the_heartbeat_is_in_the_snapshot_store_and_never_in_the_docs_repository(self):
        # A beat every 2 minutes per host would take most of the push rate of
        # the repository that holds the ledger.
        self.run_setup()

        def refs(repo):
            return git(self.hub / f"{repo}.git", "for-each-ref", "--format=%(refname)", "refs/vadgr").stdout.split()

        self.assertEqual(refs(STORE), ["refs/vadgr/heartbeat/vadgr-win-01"])
        self.assertEqual(refs(DOCS), [])

    def test_a_second_run_forks_and_lists_the_steps_once(self):
        self.run_setup()
        before = self.record()
        self.run_setup()
        self.assertEqual(self.record()[:len(before)], before)
        self.assertEqual([r["kind"] for r in self.record()].count("setup-steps"), 1)
        self.assertEqual(len(self.fork_calls), len(PRODUCTS) + 1)

    def test_a_second_host_joins_the_ledger(self):
        self.run_setup()
        self.home = self.tmp / "home2"
        self.skill = self.home / "skill"
        self.machine = FullMachine(self, node="M2")
        for name in ("vadgr", "vadgr-mobile", "skill"):
            self.machine.github.answers[f"repos/{BOT}/{name}"] = {"fork": True, "parent": {"full_name": f"ORG/{name}"}}
        self.run_setup(platform="macos", hostname="M2")
        self.assertEqual(self.states()[9], "pass", self.reasons(9))
        self.assertEqual(len(self.record("vadgr-macos-01")), 5)
        self.assertEqual(len(self.record("vadgr-win-01")), 5)

    def test_on_macos_the_first_supervisor_is_started_by_its_unit(self):
        self.outcomes = [Outcome("package", "pass", "")]
        self.run_setup()
        self.assertEqual(self.throughs, [None])                 # on Windows setup starts it itself
        self.home = self.tmp / "home2"
        self.skill = self.home / "skill"
        self.machine = FullMachine(self, node="M2")
        for name in ("vadgr", "vadgr-mobile", "skill"):
            self.machine.github.answers[f"repos/{BOT}/{name}"] = {"fork": True, "parent": {"full_name": f"ORG/{name}"}}
        self.run_setup(platform="macos", hostname="M2")
        self.assertEqual(len(self.throughs), 2, self.reasons(10))
        self.assertIsNone(self.throughs[1]())
        self.assertIn(("macos", "vadgr-macos-01", "start"), self.units)

    def test_on_linux_and_macos_and_nowhere_else_the_unit_starts_it(self):
        from types import SimpleNamespace
        unit = SimpleNamespace(start=lambda: None)
        with mock.patch.object(setup, "_unit", lambda context: unit):
            for platform, by_unit in (("linux", True), ("macos", True), ("windows", False), ("wsl", False)):
                self.assertEqual(setup._starter(SimpleNamespace(platform=platform)) is unit.start, by_unit, platform)

    def test_no_credential_reaches_the_log_the_ledger_or_the_screen(self):
        (self.home / "credentials").mkdir(parents=True)
        (self.home / "credentials" / "tailscale.key").write_text("tskey-" + "secret", encoding="utf-8")
        self.machine.joined = False
        _, out = self.run_setup()
        text = chr(10).join(out) + json.dumps(self.record()) + (self.home / "logs" / "setup.json").read_text()
        self.assertNotIn("tskey-", text)
        self.assertFalse(any("tskey-" in part for args in self.machine.upped for part in args))


class RefusalTests(StepsCase):
    def test_nothing_runs_on_an_unprotected_machine(self):
        self.machine.github.scopes = "repo"
        self.machine.joined = False
        self.machine.machine = Machine(absent=["rust"])
        self.run_setup()
        self.assertEqual(self.states(), {1: "pass", 2: "refused"})
        self.assertEqual(self.machine.machine.ran, [])
        self.assertEqual(self.machine.upped, [])
        self.assertEqual(self.fork_calls, [])
        self.assertEqual([p.name for p in (self.home / "repos").iterdir()], ["docs"])     # the bootstrap's only
        self.assertEqual(self.record(), [])

    def test_tailnet_join(self):
        self.machine.joined = False
        self.run_setup()
        self.assertEqual(self.states()[3], "refused")
        self.assertEqual(self.machine.upped, [])
        self.assertNotIn(4, self.states())
        (self.home / "credentials").mkdir(parents=True)
        key = self.home / "credentials" / "tailscale.key"
        key.write_text("k", encoding="utf-8")
        self.machine.key_works = False
        self.run_setup()
        self.assertEqual(self.states()[3], "refused")
        self.assertEqual(len(self.machine.upped), 1)
        self.machine.key_works = True
        self.run_setup()
        self.assertEqual(self.states()[3], "pass")
        self.assertEqual(self.machine.upped[-1], ["tailscale", "up", f"--auth-key=file:{key}", "--hostname=M1"])

    def test_a_joined_machine_is_not_joined_again(self):
        (self.home / "credentials").mkdir(parents=True)
        (self.home / "credentials" / "tailscale.key").write_text("k", encoding="utf-8")
        self.run_setup()
        self.assertEqual((self.states()[3], self.machine.upped), ("pass", []))

    def test_a_node_with_another_name_is_refused(self):
        self.machine.node = "SOMETHING"
        self.run_setup()
        self.assertEqual(self.states()[3], "refused")
        self.assertFalse(any("SOMETHING" in r for r in self.reasons(3)))

    def test_a_blocked_tool_lets_the_rest_run_and_is_recorded_exactly(self):
        self.machine.machine = Machine(absent=["node"])
        code, out = self.run_setup(elevated=False)
        self.assertEqual(code, 1)
        self.assertEqual({k: v for k, v in self.states().items() if v != "pass"},
                         {4: "blocked", 10: "blocked"})
        self.assertIn("winget install --exact --id OpenJS.NodeJS.LTS", self.reasons(4)[0])
        records = self.record()
        self.assertEqual(records[2]["body"]["state"], "waiting")
        self.assertIn("node", records[2]["body"]["reason"])
        self.assertIn("winget install", json.dumps(records[1]))

    def test_the_ledger_has_no_folder_of_the_account(self):
        # On Linux and macOS the account's folder names the account, and GitHub keeps the record.
        folder = self.user / "x"
        missing = [Missing("x", f"{folder} cannot be read", [["fix", folder.as_posix()]], False, False)]
        with mock.patch.object(setup.toolchain, "ensure", lambda run, platform, step, *rest: missing if step == 4 else []):
            self.run_setup(elevated=False)
        self.assertIn(str(folder), self.reasons(4)[0])
        steps = json.dumps(self.record()[1])
        self.assertNotIn(self.user.name, steps)
        self.assertIn("~", steps)

    def test_the_command_to_type_is_quoted(self):
        self.machine.machine = Machine(absent=["c compiler"])
        self.run_setup(elevated=False)
        self.assertIn('"--quiet --wait --add', self.reasons(5)[0])

    def test_a_clone_that_is_not_right_is_refused_and_nothing_is_registered(self):
        (self.home / "repos" / "vadgr").mkdir(parents=True)
        self.run_setup()
        self.assertEqual(self.states()[7], "refused")
        self.assertNotIn(9, self.states())
        self.assertEqual(self.record(), [])
        # Not even the ledger branch: a host that is refused creates nothing.
        self.assertEqual(git(self.hub / f"{DOCS}.git", "branch", "--list", "ledger").stdout.strip(), "")
        self.assertFalse((self.home / "ledger").exists())

    def test_a_store_that_refuses_is_refused(self):
        (self.hub / f"{STORE}.git").rename(self.tmp / "gone")
        self.run_setup()
        self.assertEqual(self.states()[7], "refused")
        self.assertEqual(self.record(), [])

    def test_invalid_constants_create_no_ledger(self):
        (self.owner / "constants.json").write_text("{", encoding="utf-8")
        self.publish()
        self.run_setup()
        self.assertEqual((self.states()[2], "constants" in self.reasons(2)[0]), ("refused", True), self.reasons(2))
        self.assertEqual(git(self.hub / f"{DOCS}.git", "branch", "--list", "ledger").stdout.strip(), "")

    def test_wsl_gets_no_device_tools_and_the_same_registration(self):
        self.run_setup(platform="wsl")
        self.assertEqual(self.states()[9], "pass", self.reasons(9) if 9 in self.states() else self.states())
        self.assertEqual([r["kind"] for r in self.record("vadgr-wsl-01")], ["expiry", "setup-steps", "setup", "admission", "setup"])


if __name__ == "__main__":
    unittest.main()
