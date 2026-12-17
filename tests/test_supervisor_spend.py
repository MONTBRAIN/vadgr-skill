import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.fake_github import FakeGitHub
from tests.support import RemoteCase, discard
from tests.test_status import FakeView, lines, record

from commands.probes import Call
from commands.protections import Answer, Api
from effects import hook
from supervisor import meter, spend
from supervisor.preflight import held_stop
from supervisor.spend import Spend
from supervisor.state import State

HOST = "vadgr-win-01"
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
METER = Path(meter.__file__)
A, B = "0000aaaa-1111-2222-3333-444444444444", "0000bbbb-1111-2222-3333-444444444444"


class MeterTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-meter-"))
        self.addCleanup(discard, self.home)

    def run_meter(self, data) -> subprocess.CompletedProcess:
        text = data if isinstance(data, str) else json.dumps(data)
        return subprocess.run([sys.executable, "-B", str(METER), "--home", str(self.home)], input=text, capture_output=True,
                              text=True, timeout=60)

    def kept(self) -> dict:
        return {name: usd for name, (usd, _) in spend.reported(self.home).items()}

    def test_the_agents_own_cost_is_kept_for_its_session(self):
        self.run_meter({"session_id": A, "cost": {"total_cost_usd": 0.25}})
        self.run_meter({"session_id": B, "cost": {"total_cost_usd": 1}})
        r = self.run_meter({"session_id": A, "cost": {"total_cost_usd": 0.5}})
        self.assertEqual((r.returncode, self.kept()), (0, {A: 0.5, B: 1.0}))
        self.assertIn("0.50", r.stdout)

    def test_what_it_cannot_read_changes_nothing_and_breaks_no_status_line(self):
        self.run_meter({"session_id": A, "cost": {"total_cost_usd": 0.25}})
        for data in ("", "{", "[]", {}, {"session_id": A}, {"session_id": A, "cost": {}}, {"session_id": A, "cost": 5},
                     {"session_id": A, "cost": {"total_cost_usd": "5"}}, {"session_id": A, "cost": {"total_cost_usd": True}},
                     {"session_id": A, "cost": {"total_cost_usd": -1}}, {"session_id": "../x", "cost": {"total_cost_usd": 1}},
                     {"session_id": 5, "cost": {"total_cost_usd": 1}}, '{"session_id": "%s", "cost": {"total_cost_usd": NaN}}' % A):
            r = self.run_meter(data)
            self.assertEqual(r.returncode, 0, data)
        self.assertEqual(self.kept(), {A: 0.25})
        self.assertEqual([p.name for p in self.home.rglob("*") if p.is_file()], [A])

    def test_a_name_that_is_no_session_is_no_cost(self):
        for name in ("x", A + "x", A.upper().replace("A", "G")):
            State(self.home).write(f"cost/{name}", {"schema": 1, "session": name, "usd": 5})
        self.assertEqual(self.kept(), {})

    def test_a_home_that_cannot_be_written_breaks_no_status_line(self):
        (self.home / "supervisor").write_text("a file")
        self.assertEqual(self.run_meter({"session_id": A, "cost": {"total_cost_usd": 1}}).returncode, 0)

    def test_the_settings_of_the_sessions_folder_call_it(self):
        got = hook.settings("C:/Python/python.exe", Path("/v/skill"), Path("/v home"))
        command = got["statusLine"]["command"]
        self.assertEqual(got["statusLine"]["type"], "command")
        for part in ('"C:/Python/python.exe"', "supervisor/meter.py", '--home "/v home"'):
            self.assertIn(part, command)
        self.assertEqual(got["env"], {"VADGR_HOME": "/v home", "VADGR_SESSION": "1"})
        self.assertIn("effects/hook.py", got["hooks"]["PreToolUse"][0]["hooks"][0]["command"])


class SpendCase(RemoteCase):
    def setUp(self):
        super().setUp()
        self.ledger = self.joined(HOST, holder=HOST)
        self.home = self.tmp / "home"
        self.state = State(self.home)
        self.day, self.ceiling, self.now, self.live = date(2026, 11, 30), 50, NOW, None
        self.s = self.make()

    def make(self):
        return Spend(self.home, self.ledger, today=lambda: self.day, ceiling=lambda: self.ceiling, live=lambda: self.live,
                     now=lambda: self.now)

    def cost(self, session, usd):
        self.state.write(f"cost/{session}", {"schema": 1, "session": session, "usd": usd})

    def bodies(self, kind):
        return [r.body for r in self.ledger.records(HOST) if r.kind == kind]

    def held(self):
        return held_stop(self.ledger.records(HOST), "budget", self.now)


class SpendTests(SpendCase):
    def test_each_dollar_counts_once(self):
        self.cost(A, 3)
        for _ in range(3):
            self.assertIsNone(self.s.step())
        self.cost(A, 5)
        self.cost(B, 2)
        self.s.step()
        self.s = self.make()                  # a later supervisor goes on with the same book
        self.s.step()
        self.assertEqual(self.s.today_usd, 7)

    def test_a_stop_holds_while_the_new_day_cannot_be_read_with_one_record(self):
        self.cost(A, 60)
        self.s.step()
        self.day = None
        for hour in range(0, 30, 3):
            self.now = datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=hour)
            self.s.step()
            self.assertIsNotNone(self.held(), hour)
        self.assertEqual([b["state"] for b in self.bodies("stop")], ["set"])

    def test_a_host_clock_that_is_ahead_opens_no_stop(self):
        # The day is GitHub's: a clock past its midnight says nothing about the day.
        self.cost(A, 60)
        self.s.step()
        self.now = datetime(2026, 12, 1, 4, 35, tzinfo=timezone.utc)
        self.assertIsNotNone(self.held())
        self.s.step()
        self.assertIsNotNone(self.held())
        self.assertEqual([b["state"] for b in self.bodies("stop")], ["set"])

    def test_a_new_day_starts_from_nothing(self):
        self.cost(A, 30)
        self.s.step()
        self.day += timedelta(days=1)
        self.cost(A, 31)
        self.s.step()
        self.assertEqual(self.s.today_usd, 1)
        self.cost(A, 31.5)
        self.s.step()
        self.cost(A, 32.5)
        self.s.step()
        self.assertEqual([(b["day"], b["usd"]) for b in self.bodies("spend")],
                         [("2026-11-30", 30), ("2026-12-01", 1), ("2026-12-01", 2.5)])

    def test_a_session_that_starts_again_from_a_lower_cost_takes_nothing_away(self):
        self.cost(A, 10)
        self.s.step()
        self.cost(A, 1)
        self.s.step()
        self.cost(A, 3)
        self.s.step()
        self.assertEqual(self.s.today_usd, 12)

    def test_the_ledger_is_told_as_it_is_consumed_and_not_at_every_cent(self):
        for usd in (0.1, 0.2, 0.9, 1.1, 1.2, 2.2):
            self.cost(A, usd)
            self.s.step()
        self.assertEqual([b["usd"] for b in self.bodies("spend")], [1.1, 2.2])
        self.assertEqual(self.bodies("spend")[0], {"day": "2026-11-30", "usd": 1.1, "ceiling": 50})

    def test_the_ceiling_is_a_budget_stop_until_the_next_day(self):
        self.cost(A, 49.99)
        self.s.step()
        self.assertIsNone(self.held())
        self.cost(A, 50)
        self.s.step()
        self.s.step()
        (stop,) = self.bodies("stop")
        self.assertEqual((stop["stop"], stop["state"], stop["until"]), ("budget", "set", None))
        self.assertIn("50", stop["reason"])
        self.assertEqual(self.bodies("spend")[-1]["usd"], 50)
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.assertIsNotNone(self.held())
        self.day = date(2026, 12, 1)
        self.s.step()
        self.assertEqual([b["state"] for b in self.bodies("stop")], ["set", "cleared"])
        self.assertIsNone(self.held())

    def test_more_spent_the_next_day_is_another_stop(self):
        self.cost(A, 50)
        self.s.step()
        self.now, self.day = datetime(2026, 12, 1, 1, tzinfo=timezone.utc), date(2026, 12, 1)
        self.s.step()
        self.assertIsNone(self.held())
        self.cost(A, 101)
        self.s.step()
        self.assertIsNotNone(self.held())

    def test_a_higher_ceiling_clears_it(self):
        self.cost(A, 50)
        self.s.step()
        self.ceiling = 80
        self.s.step()
        self.s.step()
        self.assertEqual([b["state"] for b in self.bodies("stop")], ["set", "cleared"])
        self.assertIsNone(self.held())

    def test_the_owners_stop_is_not_touched(self):
        self.ledger.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": ""})
        self.s.step()
        self.assertEqual(len(self.bodies("stop")), 1)

    def test_a_day_that_cannot_be_read_still_counts(self):
        self.cost(A, 10)
        self.s.step()
        self.day = None
        self.cost(A, 50)
        self.assertIsNotNone(self.s.step())
        self.assertIsNotNone(self.held())

    def test_with_no_day_ever_read_nothing_is_lost(self):
        self.day = None
        self.cost(A, 60)
        self.assertIsNotNone(self.s.step())
        self.day = date(2026, 11, 30)
        self.s.step()
        self.assertEqual(self.s.today_usd, 60)
        self.assertIsNotNone(self.held())

    def test_a_live_session_with_no_cost_is_told(self):
        self.live = (A, NOW - timedelta(minutes=4))
        self.assertIsNone(self.s.step())
        self.live = (A, NOW - timedelta(minutes=6))
        self.assertIn("cost", self.s.step())
        self.cost(A, 0)
        self.assertIsNone(self.s.step())

    def test_an_unreadable_book_is_told_and_never_starts_a_new_day_for_free(self):
        self.cost(A, 49)
        self.s.step()
        self.state.write_text("spend", "{")
        self.cost(A, 50)
        self.s = self.make()
        self.s.step()
        self.assertEqual(self.s.today_usd, 50)             # everything that is on disk
        self.assertIsNotNone(self.held())

    def test_a_book_of_another_shape_is_no_book(self):
        good = {"schema": 1, "day": "2026-11-30", "usd": 1.0, "told": 1.0, "seen": {}}
        for change in ({"schema": 2}, {"day": 5}, {"usd": "1"}, {"usd": -1}, {"told": None}, {"seen": []}, {"seen": {"x": "1"}}):
            self.state.write("spend", {**good, **change})
            self.assertEqual(self.s.today_usd, 0, change)

    def test_old_files_go(self):
        self.cost(A, 1)
        path = self.home / "supervisor" / "cost" / A
        os.utime(path, (NOW.timestamp() - 3 * 86400,) * 2)
        self.s.step()
        self.cost(B, 1)
        self.s.step()
        self.assertEqual([p.name for p in path.parent.iterdir()], [B])
        self.assertEqual(self.s.today_usd, 2)
        self.assertEqual(list(self.state.read("spend")["seen"]), [B])

    def test_a_file_that_is_no_cost_is_no_cost(self):
        for text in ("{", '{"schema": 1, "usd": "5"}', '{"schema": 1, "usd": true}', '{"schema": 2, "usd": 5}', '{"schema": 1, "usd": -5}'):
            self.state.write_text(f"cost/{A}", text)
            self.s.step()
        self.assertEqual(self.s.today_usd, 0)


class DateTests(unittest.TestCase):
    def test_the_date_of_githubs_answer(self):
        answer = "HTTP/2.0 200 OK\nDate: Mon, 30 Nov 2026 23:59:59 GMT\n\n{}"
        self.assertEqual(spend.github_day(Api(lambda a, t: Call(0, answer, ""))), date(2026, 11, 30))
        for out in ("", "HTTP/2.0 200 OK\n\n{}", "HTTP/2.0 200 OK\nDate: soon\n\n{}"):
            self.assertIsNone(spend.github_day(Api(lambda a, t: Call(0, out, ""))), out)

    def test_an_error_answer_still_has_a_date(self):
        with mock.patch.object(Api, "get", lambda s, p: Answer(403, None, {"date": "Mon, 30 Nov 2026 00:00:00 GMT"})):
            self.assertEqual(spend.github_day(Api(FakeGitHub())), date(2026, 11, 30))


class StatusTests(unittest.TestCase):
    def spent(self, host, usd, ceiling=50, day="2026-11-30"):
        return record(host, "spend", 60, {"day": day, "usd": usd, "ceiling": ceiling})

    def test_the_account_today_against_the_sum_of_the_ceilings(self):
        out = lines(FakeView(records={HOST: [self.spent(HOST, 10), self.spent(HOST, 40.4)],
                                      "vadgr-macos-01": [self.spent("vadgr-macos-01", 20.9)],
                                      "vadgr-linux-01": [self.spent("vadgr-linux-01", 99, day="2026-11-29")]}))
        self.assertIn("spend $61/$200 today", out)

    def test_a_record_that_cannot_be_read_is_not_money(self):
        for body in ({"day": "2026-11-30", "usd": "5", "ceiling": 50}, {"day": 5, "usd": 5, "ceiling": 50}, {}):
            out = lines(FakeView(records={HOST: [record(HOST, "spend", 60, body)]}))
            self.assertFalse(any("spend" in line for line in out))

    def test_a_stop_is_a_banner_with_its_reason(self):
        stop = {"stop": "owner", "state": "set", "until": None, "reason": "stopped by the owner"}
        out = lines(FakeView(records={HOST: [record(HOST, "stop", 60, stop)]}))
        self.assertEqual(out[0], "STOPPED win-01 stopped by the owner")
        out = lines(FakeView(records={HOST: [record(HOST, "stop", 60, stop), record(HOST, "stop", 50, {**stop, "state": "cleared"})]}))
        self.assertFalse(any("STOPPED" in line for line in out))
        out = lines(FakeView(records={HOST: [record(HOST, "stop", 60, {**stop, "stop": "budget", "reason": "spent $50 of $50"})]}))
        self.assertEqual(out[0], "BUDGET win-01 spent $50 of $50")


if __name__ == "__main__":
    unittest.main()
