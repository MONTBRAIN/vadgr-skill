"""The conductor binds each newly merged commit of the skill to one host."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.control_support import VERSION_ONE, host, host_map
from tests.test_supervisor_pairs import SkillCase
from tests.test_work import rec

from commands.view import LedgerView
from fleet import canary as B
from fleet.canary import Binder
from fleet.verdicts import Verdict
from ledger import lease as L
from ledger.control import DEFAULT_CONSTANTS
from supervisor import canary as C
from supervisor.cycle import SAME

WIN, WSL, LINUX, MAC, SPARE = "vadgr-win-01", "vadgr-wsl-01", "vadgr-linux-01", "vadgr-macos-01", "vadgr-win-02"
ROWS = [WIN, WSL, LINUX, MAC]
NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)


def of(**names) -> dict:
    return {h: Verdict(names.get(h.split("-")[1], "idle"), "") for h in ROWS}


def admitted(h):
    return rec("setup", {"state": "admitted"}, h)


def stopped(h, state="set"):
    return rec("stop", {"stop": "owner", "state": state, "until": None, "reason": "x"}, h)


class ChosenTests(unittest.TestCase):
    def of(self, me=WSL, failed=None, pinned=(), more=(), verdicts=None, admit=ROWS, rows=ROWS):
        records = [*(admitted(h) for h in admit), *more]
        return B.chosen(rows, me, verdicts or of(), records, lambda h: h in pinned, NOW, failed)

    def test_the_lowest_one_that_is_well(self):
        self.assertEqual(self.of(), LINUX)
        for word in ("stuck", "supervisor-dead", "starting"):
            self.assertEqual(self.of(verdicts=of(linux=word)), MAC, word)
        self.assertEqual(self.of(verdicts=of(linux="healthy", macos="idle")), LINUX)

    def test_what_keeps_one_out(self):
        self.assertEqual(self.of(pinned=(LINUX,)), MAC)
        self.assertEqual(self.of(more=[stopped(LINUX)]), MAC)
        self.assertEqual(self.of(more=[stopped(LINUX), stopped(LINUX, "cleared")]), LINUX)
        self.assertEqual(self.of(more=[rec("retirement", {"host": LINUX, "reason": "x", "by": "owner"}, MAC)]), MAC)
        self.assertEqual(self.of(admit=[WIN, WSL, MAC]), MAC)

    def test_the_conductor_and_the_one_that_failed_come_last(self):
        self.assertEqual(self.of(me=LINUX), MAC)
        self.assertEqual(self.of(failed=LINUX), MAC)
        self.assertEqual(self.of(me=LINUX, failed=MAC), WIN)
        self.assertEqual(self.of(me=LINUX, rows=[LINUX]), LINUX)
        self.assertEqual(self.of(me=MAC, failed=LINUX, rows=[LINUX, MAC]), LINUX)

    def test_with_none_well_the_lowest_that_is_not_dead(self):
        bad = of(**{n: "stuck" for n in ("win", "linux", "macos")})
        self.assertEqual(self.of(verdicts=bad), LINUX)
        self.assertEqual(self.of(me=LINUX, verdicts={**bad, WSL: Verdict("stuck", "")}), MAC)
        self.assertEqual(self.of(failed=LINUX, verdicts=bad), MAC)
        self.assertEqual(self.of(verdicts={**bad, LINUX: Verdict("dead", "")}), MAC)
        self.assertEqual(self.of(verdicts=of(win="dead", linux="dead", macos="dead")), WSL)
        self.assertIsNone(self.of(verdicts=of(win="dead", linux="dead", macos="dead"), pinned=(WSL,)))


class BinderTests(SkillCase):
    """This host conducts. The skill has `one`, `two` and `merge`, the newest."""

    def setUp(self):
        super().setUp()
        self.clone.fetch()
        self.mine = self.joined(WIN)
        self.mine.fetch()
        self.assertIs(L.claim(self.mine, self.mine.remote_lease().fencing_number), L.ClaimOutcome.CLAIMED)
        self.clones = {WIN: self.mine}
        for h in ROWS:
            self.say(h, "setup", {"state": "admitted"})
        self.view = LedgerView(self.tmp / WIN)
        self.mono, self.now, self.holds, self.verdicts = 1000.0, NOW, True, of()
        self.binder = Binder(self.mine, self.view, self.clone, verdicts=lambda: self.verdicts, constants=lambda: DEFAULT_CONSTANTS,
                             holds=lambda: self.holds, date=lambda: self.now, interval_s=120, monotonic=lambda: self.mono)

    def say(self, h, kind, body):
        if h not in self.clones:
            self.clones[h] = self.joined(h)
        self.clones[h].append(kind, body)
        self.clones[h].push()

    def canary(self, h, commit, result, **more):
        self.say(h, "canary", {"commit": commit, "result": result, **more})

    def bind(self, later=120):
        self.mono += later
        return self.binder.step()

    def bound(self):
        return [(r.body["commit"], r.body["host"]) for r in self.mine.records(WIN) if r.kind == "judgement" and r.body["what"] == "canary"]

    def merged(self, text):
        commit = self.commit(text)
        self.push()
        self.clone.fetch()
        return commit

    def test_once_per_tip_with_the_date_of_github(self):
        for _ in range(3):
            self.assertIsNone(self.bind())
        self.assertEqual(self.bound(), [(self.merge, LINUX)])
        (one,) = [r.body for r in self.mine.records(WIN) if r.kind == "judgement"]
        self.assertEqual(one["date"], "2026-12-13T12:00:00Z")
        self.view.refresh()
        self.assertEqual(C.bound(self.view.all_records(), self.merge), LINUX)

    def test_a_host_that_was_never_set_up_keeps_nobody_waiting(self):
        new = host("vadgr-linux-02", "m3", "linux", (20000, 20099), role="backup", hostname="M3")
        self.owner_writes("hosts.json", json.dumps(host_map([*VERSION_ONE["hosts"], new])), "one more")
        self.assertIsNone(self.bind())
        self.assertEqual(self.bound(), [(self.merge, LINUX)])

    def test_a_newer_tip_waits_for_the_result_or_the_window_and_keeps_the_host(self):
        self.bind()
        three = self.merged("three")
        self.now = NOW + timedelta(seconds=86399)
        self.bind()
        self.assertEqual(len(self.bound()), 1)
        self.now = NOW + timedelta(seconds=86400)
        self.bind()
        self.assertEqual(self.bound()[1:], [(three, MAC)])          # the one that said nothing comes last
        four = self.merged("four")
        self.bind()
        self.assertEqual(len(self.bound()), 2)
        self.canary(MAC, three, "passed")
        self.bind()
        self.assertEqual(self.bound()[2:], [(four, MAC)])

    def test_the_newest_one_goes_to_another_host_after_a_window_with_no_result(self):
        self.bind()
        for seconds, want in ((86399, [LINUX]), (86400, [LINUX, MAC]), (86400 + 86399, [LINUX, MAC]), (2 * 86400, [LINUX, MAC, LINUX])):
            self.now = NOW + timedelta(seconds=seconds)
            self.bind()
            self.assertEqual(self.bound(), [(self.merge, h) for h in want], seconds)

    def test_one_that_passed_long_ago_stays_the_canary(self):
        self.bind()
        self.canary(LINUX, self.merge, "passed")
        self.now = NOW + timedelta(seconds=9 * 86400)
        three = self.merged("three")
        self.bind()
        self.assertEqual(self.bound()[1:], [(three, LINUX)])

    def test_a_date_that_cannot_be_read_is_a_window_that_is_over(self):
        L.conductor_record(self.mine, "judgement", {"what": "canary", "commit": self.merge, "host": LINUX, "date": "soon"})
        self.bind()
        self.assertEqual([h for _, h in self.bound()], [LINUX, MAC])

    def test_one_that_died_with_it_has_the_time_to_come_back_and_say_it_is_bad(self):
        # Three failed starts, each after a hang and a firing.
        for word, host, other in (("dead", "linux", MAC), ("hiding", "macos", LINUX)):
            commit = self.merged(word)
            self.verdicts = of()
            self.bind()
            before = len(self.bound())
            self.verdicts = of(**{host: word})
            self.bind()
            self.bind(6299)
            self.assertEqual(len(self.bound()), before, word)
            self.bind(120)
            self.assertEqual(self.bound()[before:], [(commit, other)], word)
            self.canary(other, commit, "passed")

    def test_the_time_of_a_dead_one_begins_again_when_it_was_back(self):
        self.bind()
        for later in (120, 6000):
            self.verdicts = of(linux="dead")
            self.bind(later)
            self.verdicts = of(linux="stuck")
            self.bind()
        self.verdicts = of(linux="dead")
        self.bind()
        self.bind(6000)
        self.assertEqual(len(self.bound()), 1)

    def test_each_dead_one_has_a_time_of_its_own(self):
        self.bind()
        self.verdicts = of(linux="dead")
        self.bind()
        self.bind(6000)
        three = self.merged("three")
        self.bind()
        self.verdicts = of(linux="dead", macos="dead")
        self.bind()
        self.bind(6000)
        self.assertEqual(self.bound(), [(self.merge, LINUX), (three, MAC)])

    def test_a_newer_one_waits_for_no_dead_host(self):
        self.bind()
        self.verdicts = of(linux="dead")
        self.bind()
        three = self.merged("three")
        self.bind()
        self.assertEqual(self.bound()[1:], [(three, MAC)])

    def test_one_that_a_host_took_by_itself_is_waited_for_too(self):
        self.canary(MAC, self.merge, "taken", date="2026-12-13T11:00:00Z")
        self.bind()
        self.merged("three")
        self.bind()
        self.assertEqual(self.bound(), [])
        self.canary(MAC, self.merge, "passed")
        self.bind()
        self.assertEqual([h for _, h in self.bound()], [MAC])

    def test_a_tip_that_has_a_result_is_bound_no_more(self):
        self.bind()
        self.canary(LINUX, self.merge, "bad", why="x")
        self.bind()
        self.verdicts = of(linux="dead")
        self.bind()
        self.assertEqual(len(self.bound()), 1)

    def test_one_that_passed_is_bound_no_more_when_its_host_is_gone(self):
        self.bind()
        self.canary(LINUX, self.merge, "passed")
        self.verdicts = of(linux="dead")
        self.bind()
        self.assertEqual(len(self.bound()), 1)

    def test_another_host_after_one_that_marked_the_last_bad(self):
        self.bind()
        self.canary(LINUX, self.merge, "bad", why="x")
        three = self.merged("three")
        self.bind()
        self.assertEqual(self.bound()[1:], [(three, MAC)])

    def test_another_host_when_the_canary_can_count_no_more(self):
        changes = [lambda: self.say(LINUX, "stop", {"stop": "owner", "state": "set", "until": None, "reason": "x"}),
                   lambda: self.say(MAC, "stop", {"stop": "owner", "state": "set", "until": None, "reason": "x"}),
                   lambda: self.owner_writes("skill-pin", json.dumps({"schema": 1, "every": None, "hosts": {WIN: self.one}}), "pin"),
                   lambda: L.conductor_record(self.mine, "retirement", {"host": WSL, "reason": "x", "by": "owner"})]
        want = [LINUX, MAC, WSL]
        self.bind()
        for change in changes[:2]:
            change()
            self.bind()
            self.bind()
        self.assertEqual([h for _, h in self.bound()], want)
        changes[2]()
        changes[3]()
        self.assertIn("no host", self.bind())
        self.assertEqual(len(self.bound()), 3)

    def test_one_that_is_only_stuck_stays_the_canary(self):
        self.bind()
        self.verdicts = of(linux="stuck")
        self.bind()
        self.assertEqual(len(self.bound()), 1)

    def test_a_host_that_left_the_map_is_replaced(self):
        self.bind()
        hosts = [h for h in VERSION_ONE["hosts"] if h["host_id"] != LINUX]
        self.owner_writes("hosts.json", json.dumps({**VERSION_ONE, "hosts": hosts}), "one less")
        self.bind()
        self.assertEqual([h for _, h in self.bound()], [LINUX, MAC])

    def test_when_it_does_nothing(self):
        for self.verdicts in (of(wsl="unknown"), {k: v for k, v in of().items() if k != MAC}):
            self.assertIs(self.bind(), SAME)         # it could not judge, so what was wrong still is
        self.verdicts, self.holds = of(), False
        self.assertIsNone(self.bind())
        self.holds = True
        self.owner_writes("HALT", "", "halt")
        self.assertIs(self.bind(), SAME)
        self.owner_writes("HALT", None, "go")
        self.now = None
        self.assertIn("GitHub", self.bind())
        self.assertEqual(self.bound(), [])
        self.now = NOW
        self.assertIsNone(self.bind())
        self.assertEqual(len(self.bound()), 1)

    def test_it_looks_once_per_interval(self):
        self.bind()
        self.merged("three")
        self.canary(LINUX, self.merge, "passed")
        self.assertIs(self.bind(119), SAME)
        self.assertEqual(len(self.bound()), 1)
        self.bind(1)
        self.assertEqual(len(self.bound()), 2)

    def test_a_verdict_of_a_retired_host_is_not_waited_for(self):
        L.conductor_record(self.mine, "retirement", {"host": LINUX, "reason": "x", "by": "owner"})
        self.verdicts = {k: v for k, v in of().items() if k != LINUX}
        self.bind()
        self.assertEqual([h for _, h in self.bound()], [MAC])

    def test_a_ledger_that_is_away_is_a_reason_and_a_lost_role_is_none(self):
        with mock.patch.object(L, "conductor_record", side_effect=L.NotHolder("x")):
            self.assertIsNone(self.bind())
        self.remote.rename(self.tmp / "away.git")
        self.assertIn("no host is bound", self.bind())

    def test_a_skill_that_cannot_be_read_binds_nothing(self):
        (self.home / "skill").rename(self.tmp / "gone")
        self.assertIsNone(self.bind())
        self.assertEqual(self.bound(), [])


if __name__ == "__main__":
    unittest.main()
