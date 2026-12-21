"""The self-test of a commit of the skill on this machine, and what `begin` does with its answer."""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.set_one import full_constants
from tests.support import git
from tests.test_effects_run import HOST, OTHER, PLATFORM
from tests.test_supervisor_tick import TOKEN, TickCase

from commands.machine_lock import Holder, MachineLock
from effects.hook import settings
from ledger.store import LedgerUnreachable, PushOutcome
from supervisor import selftest, tick
from supervisor.selftest import SelfTest

REAL = Path(selftest.__file__).resolve().parents[1]


class SelfTestCase(TickCase):
    """A skill clone of two modules and the real hook, with everything that a pass needs."""

    def setUp(self):
        super().setUp()
        self.owner_writes("constants.json", json.dumps(full_constants()), "constants")
        self.skill = self.home / "skill"
        git(self.tmp, "init", "-q", "-b", "main", str(self.skill))
        for k, v in (("user.name", "w"), ("user.email", "w@vadgr.invalid"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            git(self.skill, "config", k, v)
        (self.skill / "effects").mkdir()
        shutil.copy(REAL / "effects" / "hook.py", self.skill / "effects" / "hook.py")
        self.first = self.commit("lib/__init__.py", "")
        self.settings(settings(sys.executable, self.skill, self.home))
        patches = [mock.patch.object(tick, "SKILL", self.skill)]
        if PLATFORM == "wsl":          # the lock of the Windows machine is not this test's
            patches += [mock.patch.object(MachineLock, "acquire", lambda lock, wait_s: True), mock.patch.object(MachineLock, "release")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def commit(self, name, text) -> str:
        path = self.skill / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        git(self.skill, "add", "-A")
        git(self.skill, "commit", "-q", "-m", name)
        return git(self.skill, "rev-parse", "HEAD").stdout.strip()

    def settings(self, obj):
        path = self.home / "agent" / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding="utf-8")

    def rows(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "self-test"]

    def fails(self, *words):
        code, got = self.call("begin")
        self.assertEqual((code, got["state"], got["code"]), (1, "end", 1), got)
        for word in words:
            self.assertIn(word, got["why"])
        self.assertEqual((self.record().code, self.record().planned, self.record().ticks), (1, False, 0))
        self.assertNotIn("pass", [r["result"] for r in self.rows()])
        return got["why"]


class SelfTestTests(SelfTestCase):
    def test_a_pass_is_written_once_and_another_commit_runs_it_again(self):
        for _ in range(2):
            self.assertEqual(self.call("begin")[1]["state"], "go")
        self.assertEqual(self.rows(), [{"commit": self.first, "platform": PLATFORM, "result": "pass", "why": ""}])
        second = self.commit("lib/more.py", "x = 1\n")
        self.call("begin")
        self.assertEqual([r["commit"] for r in self.rows()], [self.first, second])

    def test_the_pass_of_another_host_is_none_of_this_one(self):
        other = self.joined(OTHER)
        other.append("self-test", {"commit": self.first, "platform": "linux", "result": "pass", "why": ""})
        other.push()
        self.call("begin")
        self.assertEqual(len(self.rows()), 1)

    def test_a_module_that_does_not_import_is_named(self):
        self.commit("lib/broken.py", "import nothing_of_that_name\n")
        self.fails("self-test", "lib.broken", "nothing_of_that_name")
        self.assertEqual([r["result"] for r in self.rows()], ["fail"])
        self.assertIn("lib.broken", self.rows()[0]["why"])

    def test_the_tests_and_the_scripts_are_no_modules_of_it(self):
        self.commit("tests/broken.py", "raise SystemExit(3)\n")
        self.commit("scripts/broken.py", "raise SystemExit(3)\n")
        self.assertEqual(selftest.modules(self.skill), ["effects.hook", "lib"])
        self.assertEqual(self.call("begin")[1]["state"], "go")

    def test_a_module_that_ends_the_process_does_not_import(self):
        self.commit("lib/ends.py", "raise SystemExit(0)\n")
        self.fails("lib.ends")

    def test_a_skill_with_no_module_is_no_pass(self):
        with mock.patch.object(selftest, "modules", lambda root: []):
            self.fails("there is none")

    def test_the_control_files_and_the_lease(self):
        with mock.patch.object(selftest.LedgerView, "lease", lambda _: None):
            self.fails("lease")
        with mock.patch.object(selftest.LedgerView, "host_map", lambda _: None):
            self.assertIn("host map", self.made().reads())

    def test_constants_of_another_commit_are_no_fault_of_this_one(self):
        self.owner_writes("constants.json", json.dumps({**full_constants(), "one_more": 1}), "before its commit")
        self.assertEqual(self.call("begin")[1]["state"], "go")

    def made(self):
        session = tick.Session(self.home, self.nonce, TOKEN, tick.H.opened(self.home)[0], tick.read_config(self.home), {})
        return SelfTest(session, self.skill)

    def test_a_hook_that_lets_it_pass_or_stops_everything(self):
        (self.skill / "effects" / "hook.py").write_text("")
        self.fails("git push", "0")
        (self.skill / "effects" / "hook.py").write_text("import sys; sys.exit(2)")
        self.fails("git status", "2")

    def test_a_hook_that_is_not_there(self):
        good = settings(sys.executable, self.skill, self.home)
        less = json.loads(json.dumps(good))
        less["hooks"]["PreToolUse"][0]["matcher"] = "Bash"
        for obj, word in (({}, "cannot be read"), ({"hooks": {"PreToolUse": []}}, "cannot be read"), ([], "cannot be read"), (less, "each shell tool")):
            self.settings(obj)
            self.fails(word)
        (self.home / "agent" / ".claude" / "settings.json").unlink()
        self.fails("cannot be read")

    def test_a_hook_that_does_not_judge_the_desktop_server(self):
        path = self.skill / "effects" / "hook.py"
        text = path.read_text(encoding="utf-8")
        for line, other in (("server = _SERVER.fullmatch(tool)", "server = None"),
                            ('return refusal(command) or refusal(command, "PowerShell")', 'return "no"')):
            self.assertEqual(text.count(line), 1)
            path.write_text(text.replace(line, other), encoding="utf-8")
            self.fails("mcp__vadgr-computer-use__shell")

    def test_the_machine_lock(self):
        held = MachineLock(self.home, Holder(HOST, "s", "E2E-1", "t", 1))
        self.assertIsNone(self.made().lock())
        with mock.patch.object(selftest.MachineLock, "acquire", lambda *a: False), mock.patch.object(selftest, "sleep") as slept:
            with mock.patch.object(selftest, "read_holder", lambda home: held.holder):
                self.assertIsNone(self.made().lock())
            self.assertEqual(slept.call_count, 0)
            with mock.patch.object(selftest, "read_holder", lambda home: None):
                self.assertIn("nobody", self.made().lock())
            self.assertEqual(slept.call_count, 1)
            names = iter([None, held.holder])
            with mock.patch.object(selftest, "read_holder", lambda home: next(names)):
                self.assertIsNone(self.made().lock())
        answers = [OSError("no answer in 30 s"), True]
        with mock.patch.object(selftest.MachineLock, "acquire", mock.Mock(side_effect=answers)), mock.patch.object(selftest, "sleep"), \
                mock.patch.object(selftest.MachineLock, "release"):
            self.assertIsNone(self.made().lock())
        with mock.patch.object(selftest.MachineLock, "acquire", mock.Mock(side_effect=OSError("no answer"))), mock.patch.object(selftest, "sleep"):
            self.assertIn("no answer", self.made().lock())

    def test_the_lock_is_free_after_it(self):
        if PLATFORM == "wsl":
            self.skipTest("the lock of the Windows machine is not this test's")
        self.assertIsNone(self.made().lock())
        lock = MachineLock(self.home, Holder(HOST, "s", "c", "t", 1))
        self.assertTrue(lock.acquire(0))
        self.assertIsNone(self.made().lock())           # held by a holder that has a name
        lock.release()

    def test_the_order_and_the_first_that_fails_ends_it(self):
        asked = []

        def check(name, why=None):
            def run(_):
                asked.append(name)
                return why
            run.__name__ = name
            return run
        with mock.patch.multiple(SelfTest, imports=check("imports"), reads=check("reads"), hook=check("hook", "no hook"), lock=check("lock")):
            self.fails("no hook")
        self.assertEqual(asked, ["imports", "reads", "hook"])

    def test_one_that_hangs_or_raises_is_a_failure(self):
        self.view().refresh()
        for error, word in ((subprocess.TimeoutExpired("x", 1), "imports took too long"), (RuntimeError("odd"), "imports: RuntimeError: odd")):
            with mock.patch.object(selftest.subprocess, "run", side_effect=error):
                self.assertTrue(selftest.run(self.made()._s, self.skill).startswith(word))

    def test_the_time_is_one_for_all(self):
        clock = [1000.0]
        with mock.patch.object(selftest, "monotonic", lambda: clock[0]):
            test = self.made()
            self.assertEqual(test._left(), 300)
            clock[0] += 290
            self.assertEqual(test._left(), 10)
            clock[0] += 100
            self.assertEqual(test._left(), 1)

    def test_a_git_call_has_no_more_than_what_is_left(self):
        clock, seen = [1000.0], []
        with mock.patch.object(selftest, "monotonic", lambda: clock[0]):
            test = self.made()
            with mock.patch.object(selftest.LedgerView, "refresh", lambda view: seen.append(view.call_timeout_s)):
                self.view().refresh()
                for later in (0, 250):
                    clock[0] += later
                    test.reads()
        self.assertEqual(seen[-2:], [120, 50])

    def test_a_session_that_runs_from_elsewhere_tests_nothing(self):
        with mock.patch.object(tick, "SKILL", REAL):
            self.assertEqual(self.call("begin")[1]["state"], "go")
        self.assertEqual(self.rows(), [])


class BeginTests(SelfTestCase):
    def test_a_push_that_waits_is_the_code_of_a_ledger_that_is_away_and_is_written_once(self):
        with mock.patch.object(type(self.mine), "push", lambda _, **kw: PushOutcome.PENDING):
            code, got = self.call("begin")
        self.assertEqual((code, got["state"], got["code"], self.record().code), (1, "end", 7, 7))
        self.assertEqual(self.call("begin")[1]["state"], "go")
        self.assertEqual([r["result"] for r in self.rows()], ["pass"])

    def test_a_ledger_that_goes_away_during_it(self):
        with mock.patch.object(SelfTest, "reads", mock.Mock(side_effect=LedgerUnreachable("away"), __name__="reads")):
            self.assertEqual(self.call("begin")[1]["code"], 7)
        self.assertEqual(self.rows(), [])

    def test_a_push_that_conflicts_is_no_fault_of_the_commit(self):
        for outcome in (PushOutcome.UNEXPECTED_CONFLICT, PushOutcome.LEASE_LOST):
            with mock.patch.object(type(self.mine), "push", lambda _, **kw: outcome):
                self.assertEqual(self.call("begin")[1]["code"], 7, outcome)

    def test_it_is_asked_before_the_first_tick_alone(self):
        with mock.patch.object(tick.selftest, "run", mock.Mock(return_value=None)) as asked:
            self.call("begin")
            self.call("finish")
            self.call("begin")
        self.assertEqual(asked.call_count, 1)

    def test_a_stop_is_asked_first(self):
        self.owner_writes("HALT", "", "stop all")
        with mock.patch.object(tick.selftest, "run") as asked:
            self.assertEqual(self.call("begin")[1]["code"], 3)
        self.assertEqual(asked.call_count, 0)


if __name__ == "__main__":
    unittest.main()
