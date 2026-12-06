import json
import subprocess
import sys
import unittest
from pathlib import Path

from tests.test_effects_run import TokenCase

from effects import hook
from supervisor import exits, ticks, turn
from supervisor import machine as M
from supervisor.sessions import Entry
from supervisor.state import State

TOKEN, CHILD = "a" * 32, "b" * 32


class TurnCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.state = State(self.home)

    def entry_of(self, role="main", session="s-1", **more):
        e = Entry(role, TOKEN if role == "main" else CHILD, M.boot_id(turn.host_platform()), self.nonce, "t", id="1",
                  session_id=session, process=M.Process.me(turn.host_platform()), **more)
        self.sessions._add(e)
        if role == "main":
            self.state.write_text("main-token", e.token)

    def end(self, session="s-1", **more):
        return turn.refusal(self.home, {"hook_event_name": "Stop", "session_id": session, **more})


class MainTests(TurnCase):
    def test_a_main_session_with_no_exit_record_goes_on(self):
        self.entry_of()
        why = self.end()
        for part in ("tick.py", "begin", self.nonce, TOKEN):
            self.assertIn(part, why)

    def test_an_exit_record_ends_it(self):
        self.entry_of()
        exits.write(self.state, exits.ExitRecord(TOKEN, 0, "", True, 3, None))
        self.assertIsNone(self.end())

    def test_one_that_lost_the_role_ends(self):
        self.entry_of()
        self.state.write_text("main-token", "f" * 32)
        self.assertIsNone(self.end())
        self.state.write_text("main-token", TOKEN)
        self.state.write_text("nonce", "f" * 32)
        self.assertIsNone(self.end())

    def test_three_times_for_one_tick_and_no_more(self):
        self.entry_of()
        self.assertEqual([self.end() is None for _ in range(5)], [False, False, False, True, True])
        ticks.write(self.state, ticks.Ticks(TOKEN, 1))
        self.assertEqual([self.end() is None for _ in range(4)], [False, False, False, True])

    def test_another_session_is_not_its_business(self):
        self.entry_of()
        for session in ("s-2", "", None, 5):
            self.assertIsNone(self.end(session))

    def test_a_count_that_cannot_be_read_lets_it_end(self):
        self.entry_of()
        self.state.write_text(f"turn-ends/{TOKEN}", "{")
        self.assertIsNone(self.end())


class ChildTests(TurnCase):
    def test_a_child_gives_its_findings_before_it_ends(self):
        self.entry_of("child", "s-9", kind="review")
        why = self.end("s-9")
        for part in ("ask.py", "findings", CHILD):
            self.assertIn(part, why)
        self.state.write_text(f"child-findings/{CHILD}", "x")
        self.assertIsNone(self.end("s-9"))

    def test_a_child_is_asked_three_times(self):
        self.entry_of("child", "s-9", kind="review")
        self.assertEqual([self.end("s-9") is None for _ in range(4)], [False, False, False, True])

    def test_a_child_of_an_earlier_supervisor_ends(self):
        self.entry_of("child", "s-9", kind="review")
        self.state.write_text("nonce", "f" * 32)
        self.assertIsNone(self.end("s-9"))


class ScriptTests(TurnCase):
    def run_it(self, text):
        return subprocess.run([sys.executable, "-B", turn.__file__, "--home", str(self.home)], input=text, capture_output=True,
                              text=True, timeout=60)

    def test_it_refuses_with_its_own_exit_code_and_a_reason(self):
        self.entry_of()
        r = self.run_it(json.dumps({"session_id": "s-1"}))
        self.assertEqual(r.returncode, 2)
        self.assertIn("tick.py", r.stderr)

    def test_whatever_it_cannot_read_lets_the_turn_end(self):
        self.entry_of()
        for text in ("", "{", "[]", "{}"):
            self.assertEqual(self.run_it(text).returncode, 0, text)

    def test_the_settings_call_it_at_the_end_of_a_turn(self):
        got = hook.settings("C:/Python/python.exe", Path("/v/skill/vadgr-skill"), Path("/v home"))
        (entry,) = got["hooks"]["Stop"]
        command = entry["hooks"][0]["command"]
        for part in ("supervisor/turn.py", '--home "/v home"'):
            self.assertIn(part, command)
        self.assertTrue(entry["hooks"][0]["timeout"])


if __name__ == "__main__":
    unittest.main()
