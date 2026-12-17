import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.fake_agent import Session
from tests.support import RemoteCase
from tests.test_supervisor_sessions import NONCE, SessionsCase

from commands.probes import Call
from supervisor import exits
from supervisor.alive import Phase, Stamp
from supervisor.cycle import SAME, Cycle, Parts, say_enabled
from supervisor.machine import Process
from supervisor.preflight import BUDGET, HALTED, WAIT, Verdict, held_stop
from supervisor.starts import Backoff, Starts
from supervisor.state import State

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
GO = Verdict(0, "", None)
STALE = 1200


class FakeRecovery:
    def __init__(self):
        self.left = None                     # what each run returns, None when not needed
        self.runs = 0
        self.seen_phase = None
        self.notes: list[str] = []

    def needed(self):
        return self.left is not None

    def run(self):
        self.runs += 1
        self.seen_phase = self.stamp.phase
        reasons = self.left
        if not reasons:
            self.left = None
        return reasons


class CycleCase(SessionsCase):
    def setUp(self):
        super().setUp()
        self.state = State(self.home)
        self.verdict = GO
        self.mono, self.asked, self.beats = 0.0, 0, 0
        self.told: list[tuple[str, str]] = []
        self.lasts, self.cleared, self.endings = set(), [], []
        self.refuse_to_tell, self.stop = False, None
        self.ticks, self.logs = {}, {}
        self.chores = {}
        self.recovery = FakeRecovery()
        self.new_supervisor()

    def new_supervisor(self, nonce=NONCE, copy="copy-1"):
        self.s = self.sessions(nonce)
        self.stamp = Stamp(self.state, Process(1, "s1", self.boot), nonce, copy, lambda: self.mono)
        self.recovery.stamp = self.stamp
        self.starts = Starts(self.state, copy)
        self.cycle = Cycle(Parts(
            state=self.state, sessions=self.s, stamp=self.stamp, recovery=self.recovery, preflight=self.preflight,
            starts=self.starts, backoff=Backoff(60, 3600), ticks=lambda token: self.ticks.get(token, 0),
            log=lambda entry: self.logs.get(entry.token, ""), boot=lambda: self.boot, beat=self.beat,
            escalate=self.escalate, over=self.over, lasting=lambda: set(self.lasts), ended=self.say_end, stopped=self.stopped, chores=self.chores, failed_limit=3, grace_s=STALE,
            now=lambda: NOW + timedelta(seconds=self.mono), monotonic=lambda: self.mono))

    def preflight(self):
        self.asked += 1
        if isinstance(self.verdict, Exception):
            raise self.verdict
        return self.verdict

    def stopped(self):
        if isinstance(self.stop, Exception):
            raise self.stop
        return self.stop

    def beat(self):
        self.beats += 1

    def escalate(self, condition, why, lasts):
        self.assertIs(lasts, condition != "salvage")      # a note is told once and has no end
        self.told.append((condition, why))
        if lasts:
            self.lasts.add(condition)            # the record comes first, and the issue can fail after it
        if self.refuse_to_tell:
            raise OSError("offline")

    def over(self, condition):
        if self.refuse_to_tell:
            raise OSError("offline")
        self.cleared.append(condition)
        self.lasts.discard(condition)

    def say_end(self, ending, record):
        self.endings.append((ending.kind, record))
        if self.refuse_to_tell:
            raise OSError("offline")

    def conditions(self) -> list[str]:
        return [c for c, _ in self.told]

    def once(self, after=60.0) -> Phase:
        self.mono += after
        phase = self.cycle.once()
        self.assertEqual(self.stamp.phase, phase)
        return phase

    def ago(self, seconds) -> str:
        return (NOW + timedelta(seconds=self.mono + seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def running(self):
        """A main session of this supervisor, with its process recorded."""
        self.assertEqual(self.once(), Phase("running"))
        self.fake.appear(self.fake.sessions[-1])
        self.assertEqual(self.once(), Phase("running"))
        return self.s.live_main()

    def ends(self, entry, *, code=None, planned=False, ticks=0, reason=""):
        for s in self.fake.sessions:
            if s.id == entry.id:
                s.running, s.state = False, "done"
        if code is not None:
            exits.write(self.state, exits.ExitRecord(entry.token, code, reason, planned, ticks, None))


class StartTests(CycleCase):
    def test_a_session_starts_and_one_only(self):
        self.running()
        for _ in range(5):
            self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(len(self.fake.sessions), 1)
        self.assertEqual(self.asked, 1)

    def test_ready_is_stamped_before_the_start(self):
        seen = []
        self.fake.on_start = lambda: seen.append(self.state.read("alive")["phase"])
        self.once()
        self.assertEqual(seen, ["ready"])

    def test_a_refusal_waits_with_its_reason_and_its_end(self):
        self.verdict = Verdict(HALTED, "HALT by x: y", NOW + timedelta(hours=1))
        self.assertEqual(self.once(), Phase("waiting", "HALT by x: y", "2026-11-30T13:00:00Z"))
        self.verdict = Verdict(WAIT, "no answer", None)
        self.assertEqual(self.once(), Phase("waiting", "no answer"))
        self.assertEqual((self.fake.sessions, self.told), ([], []))
        self.verdict = GO
        self.assertEqual(self.once(), Phase("running"))

    def test_a_preflight_that_raises_waits(self):
        self.verdict = OSError("boom")
        phase = self.once()
        self.assertEqual(phase.name, "waiting")
        self.assertIn("boom", phase.reason)
        self.assertEqual(self.fake.sessions, [])

    def test_a_start_that_fails_waits(self):
        self.fake.start_answer = Call(1, "", "no login")
        self.assertEqual(self.once(), Phase("waiting", "no login"))

    def test_a_session_that_will_not_end_stops_every_start(self):
        self.running()
        self.fake.unstoppable = self.unkillable = True
        self.new_supervisor("m" * 32)
        for _ in range(3):
            self.assertEqual(self.once().name, "waiting")
        self.assertEqual((len(self.fake.sessions), self.told), (1, []))
        self.once(STALE)
        self.assertEqual(self.conditions(), ["sessions"])
        self.once(STALE)
        self.assertEqual(len(self.told), 1)
        self.fake.unstoppable = self.unkillable = False
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(len([s for s in self.fake.sessions if s.running]), 1)

    def test_an_unreadable_listing_keeps_a_running_session_and_starts_none(self):
        main = self.running()
        self.fake.listing_answer = Call(None, "", "late")
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual((self.s.live_main(), self.starts.failed), (main, 0))

    def test_an_unreadable_listing_starts_nothing(self):
        self.fake.listing_answer = Call(None, "", "late")
        self.assertEqual(self.once().name, "waiting")
        self.assertEqual((self.fake.sessions, self.asked), ([], 0))

    def test_a_stray_session_is_ended_while_the_main_runs(self):
        main = self.running()
        stray = Session("5555aaaa", str(self.agent_dir), "p", pid=77)
        self.fake.sessions.append(stray)
        self.assertEqual(self.once(), Phase("running"))
        self.assertFalse(stray.running)
        self.assertTrue(self.fake.alive(main.process.pid))

    def test_a_session_of_an_earlier_supervisor_is_ended_even_under_a_stop(self):
        old = self.running()
        self.new_supervisor("m" * 32)
        self.verdict = Verdict(HALTED, "HALT", None)
        self.assertEqual(self.once().name, "waiting")
        self.assertFalse(self.fake.alive(old.process.pid))
        # Ended by the supervisor, so it says nothing about the skill.
        self.verdict = GO
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(self.starts.failed, 0)
        self.assertEqual(len([s for s in self.fake.sessions if s.running]), 1)


class StopTests(CycleCase):
    def stop_it(self):
        self.stop, self.verdict = "50 USD", Verdict(BUDGET, "50 USD", None, True)

    def test_a_stop_ends_the_live_session_at_once_and_counts_nothing(self):
        main = self.running()
        self.stop_it()
        self.assertEqual(self.once(), Phase("waiting", "50 USD", None, True))
        self.assertFalse(self.fake.sessions[-1].running)
        self.assertTrue(next(e for e in self.s.mains() if e.token == main.token).over)
        self.assertEqual((self.starts.failed, self.endings, self.told), (0, [], []))
        # With the stop gone the next one starts, and waits for no backoff.
        self.stop, self.verdict = None, GO
        self.assertEqual(self.once(1), Phase("running"))
        self.assertEqual(len(self.fake.sessions), 2)

    def test_one_that_will_not_end_is_told_and_still_runs(self):
        self.running()
        self.stop_it()
        with mock.patch.object(type(self.s), "end", lambda sessions, entry: False), \
                mock.patch.object(type(self.s), "ended", lambda sessions, entry: False):
            self.assertEqual(self.once(), Phase("running"))
            self.once(STALE)
        self.assertEqual(self.conditions(), ["sessions"])

    def test_a_stop_that_cannot_be_read_ends_nothing(self):
        self.running()
        self.stop = OSError("torn")
        self.assertEqual(self.once(), Phase("running"))
        self.assertTrue(self.fake.sessions[-1].running)


class CannotStartTests(CycleCase):
    """A host whose sessions cannot start says so, once it lasts."""

    def test_a_refusal_that_is_this_hosts_own_is_told_after_the_grace_and_ends_with_a_tick(self):
        self.verdict = Verdict(WAIT, "the agent login ended", None, stop="cannot-start")
        self.once()
        self.once(STALE - 1)
        self.assertEqual(self.told, [])
        self.once(1)
        self.once(STALE)
        self.assertEqual(self.told, [("start", "the agent login ended")])
        self.verdict = GO
        main = self.running()
        self.assertEqual(self.cleared, [])                   # a start is no proof
        self.ticks[main.token] = 1
        self.once()
        self.assertEqual(self.cleared, ["start"])

    def test_what_is_outside_this_host_is_another_record_and_begins_the_time_anew(self):
        self.verdict = Verdict(WAIT, "the disk is full", None)
        self.once()
        self.verdict = Verdict(HALTED, "HALT", None, True)
        self.once(STALE * 3)
        self.verdict = Verdict(WAIT, "the disk is full", None)
        self.once(60)
        self.once(STALE - 1)
        self.assertEqual(self.told, [])
        self.once(1)
        self.assertEqual(self.conditions(), ["start"])

    def test_a_start_that_fails_is_told_too(self):
        with mock.patch.object(type(self.s), "start_main", lambda sessions: "the agent does not start"):
            self.once()
            self.once(STALE)
        self.assertEqual(self.told, [("start", "the agent does not start")])

    def test_a_cycle_that_fails_is_told_too(self):
        self.verdict = OSError("boom")
        self.once()
        self.once(STALE)
        self.assertEqual([c for c, _ in self.told], ["start"])
        self.assertIn("boom", self.told[0][1])

    def test_a_proven_copy_whose_sessions_end_before_a_tick(self):
        self.starts.completed_tick()
        for n in range(3):
            self.ends(self.running())
            self.once()
            self.once(STALE)
        self.assertEqual((self.conditions(), self.starts.failed), (["start"], 0))
        self.assertIn("before its first tick", self.told[0][1])
        main = self.s.live_main() or self.running()
        self.ticks[main.token] = 1
        self.once()
        self.assertEqual(self.cleared, ["start"])

    def test_one_that_ended_after_a_tick_is_no_such_host(self):
        self.starts.completed_tick()
        for how in ({"code": 1, "ticks": 2}, {}):    # also one that left no record
            for n in range(3):
                main = self.running()
                self.ticks[main.token] = 2
                self.ends(main, **how)
                self.once()
                self.once(STALE)
            self.assertEqual(self.told, [], how)

    def test_one_that_ended_after_a_tick_starts_no_clock_for_the_next(self):
        self.starts.completed_tick()
        for ticks in (1, 0):
            main = self.running()
            self.ticks[main.token] = ticks
            self.ends(main)
            self.once()
            self.assertEqual(self.told, [])           # the second one has ended once, and not for long
            self.once(STALE)

    def test_it_is_no_chore_and_a_cycle_does_not_end_it(self):
        self.lasts = {"start"}
        self.verdict = Verdict(WAIT, "x", None)
        self.once()
        self.assertEqual(self.cleared, [])


class EndTests(CycleCase):
    def test_an_unreadable_book_is_told_once_and_the_host_starts_again(self):
        # The host never stops for it: the next start ends every session of
        # this host and writes the book again.
        self.running()
        (self.home / "session.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(self.conditions().count("session-book"), 1)
        self.assertFalse(self.s.unreadable())
        self.once()
        self.assertEqual(self.conditions().count("session-book"), 1)

    def test_a_planned_end_is_followed_at_once(self):
        self.ends(self.running(), code=0, planned=True, ticks=4)
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual((len(self.fake.sessions), self.starts.failed, self.starts.proven), (2, 0, True))

    def test_an_early_end_counts_and_backs_off(self):
        self.ends(self.running())
        phase = self.once()
        self.assertEqual((phase.name, phase.until), ("waiting", self.ago(60)))
        self.assertEqual((self.starts.failed, len(self.fake.sessions)), (1, 1))
        self.assertEqual(self.once(59).name, "waiting")
        self.assertEqual(self.starts.failed, 1)           # judged once
        self.assertEqual(self.once(1), Phase("running"))
        self.ends(self.s.live_main())
        self.assertEqual(self.once().until, self.ago(120))

    def test_the_limit_is_told_once_and_the_backoff_goes_on(self):
        for n in range(4):
            while not self.s.live_main():
                self.once(4000)
            self.ends(self.s.live_main())
            self.once()
            self.assertEqual(self.starts.failed, n + 1)
            self.assertEqual(self.conditions(), ["failed-starts"] if n >= 2 else [])

    def test_the_limit_ends_with_the_first_tick_and_not_with_the_session(self):
        self.lasts = {"failed-starts"}
        main = self.running()
        self.assertEqual(self.cleared, [])
        self.ticks[main.token] = 1
        self.once()
        self.assertEqual(self.cleared, ["failed-starts"])

    def test_an_end_that_was_not_planned_is_said_with_its_ticks(self):
        main = self.running()
        self.logs[main.token] = "You have hit your usage limit"
        self.ends(main, code=10, reason="limit", ticks=3)
        self.once()
        ((kind, record),) = self.endings
        self.assertEqual((kind != "planned", record.code, record.ticks), (True, 10, 3))

    def test_a_planned_end_is_not_said(self):
        self.ends(self.running(), code=0, planned=True, ticks=4)
        self.once()
        self.assertEqual(self.endings, [])

    def test_an_end_that_cannot_be_said_stops_nothing(self):
        self.ends(self.running())
        self.refuse_to_tell = True
        self.assertEqual((self.once().until, self.starts.failed), (self.ago(60), 1))

    def test_a_usage_limit_in_the_log_is_not_a_failure(self):
        main = self.running()
        self.logs[main.token] = "You have hit your usage limit"
        self.ends(main)
        self.assertEqual(self.once().name, "waiting")
        self.assertEqual(self.starts.failed, 0)

    def test_a_log_that_cannot_be_read_is_no_log(self):
        self.ends(self.running())
        self.logs = None                    # reading it raises
        self.once()
        self.assertEqual(self.starts.failed, 1)

    def test_a_stop_code_is_not_a_failure(self):
        self.ends(self.running(), code=HALTED)
        self.once()
        self.assertEqual(self.starts.failed, 0)

    def test_an_end_by_a_reboot_is_not_a_failure(self):
        self.running()
        self.boot = "boot-2"
        self.fake.sessions[0].running = False
        self.new_supervisor("m" * 32)
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(self.starts.failed, 0)

    def test_a_completed_tick_proves_the_copy_and_resets_the_backoff(self):
        self.ends(self.running())
        self.once()
        self.once(60)
        main = self.s.live_main()
        self.assertFalse(self.starts.proven)
        self.ticks[main.token] = 1
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual((self.starts.proven, self.starts.failed), (True, 0))
        self.ends(main)
        self.assertEqual(self.once().until, self.ago(60))
        self.assertEqual(self.starts.failed, 0)

    def test_a_tick_completed_just_before_the_end_counts(self):
        main = self.running()
        self.ticks[main.token] = 1
        self.ends(main)
        self.once()
        self.assertEqual((self.starts.proven, self.starts.failed), (True, 0))

    def test_the_backoff_does_not_hide_a_stop(self):
        self.ends(self.running())
        self.verdict = Verdict(HALTED, "HALT", None)
        self.assertEqual(self.once(), Phase("waiting", "HALT"))


class RecoveryTests(CycleCase):
    def test_nothing_starts_before_the_recovery_is_done(self):
        ran = []
        self.chores["snapshots"] = lambda: ran.append(1)
        self.recovery.left = ["clone x is not sound"]
        phase = self.once()
        self.assertEqual(phase.name, "repairing")
        self.assertIn("clone x", phase.reason)
        self.assertEqual(self.recovery.seen_phase.name, "repairing")
        self.assertEqual((self.fake.sessions, ran, self.asked), ([], [], 0))
        self.assertEqual(self.conditions(), ["recovery"])
        self.once()
        self.assertEqual(len(self.told), 1)
        self.recovery.left = []
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual((self.recovery.runs, ran, len(self.told)), (3, [1], 1))

    def test_a_note_of_the_recovery_is_told_once_and_holds_nothing(self):
        self.recovery.left = []
        self.recovery.notes = ["ledger: the copy cannot be read"]
        self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(self.told, [("salvage", "ledger: the copy cannot be read")])
        self.once()
        self.assertEqual(len(self.told), 1)

    def test_a_recovery_that_raises_stays_repairing(self):
        self.recovery.left = ["x"]
        self.recovery.run = mock.Mock(side_effect=OSError("disk"))
        phase = self.once()
        self.assertEqual((phase.name, self.fake.sessions), ("repairing", []))
        self.assertIn("disk", phase.reason)


class ChoreTests(CycleCase):
    def test_a_supervisor_that_handed_over_runs_no_chore(self):
        ran, gone = [], []

        def gate():
            gone.append(True)
            return Phase("waiting", "handed over")

        self.chores.update(a=lambda: ran.append("a"))
        self.cycle.parts = replace(self.cycle.parts, gate=gate, gone=lambda: bool(gone))
        self.assertEqual(self.once(), Phase("waiting", "handed over"))
        self.assertEqual(ran, [])

    def test_every_chore_runs_every_cycle_and_one_failure_stops_none(self):
        ran = []

        def bad():
            ran.append("a")
            raise OSError("x")

        self.chores.update(a=bad, b=lambda: ran.append("b"), c=lambda: "not well")
        self.assertEqual(self.once(), Phase("running"))
        self.once()
        self.assertEqual((ran, self.told), (["a", "b", "a", "b"], []))
        self.once(STALE)
        self.assertEqual(self.conditions(), ["a", "c"])

    def test_a_condition_that_ends_is_told_again_when_it_returns(self):
        answer = ["bad"]
        self.chores["c"] = lambda: answer[0]
        self.once()
        self.once(STALE)
        answer[0] = None
        self.once()
        answer[0] = "bad"
        self.once()
        self.assertEqual(len(self.told), 1)
        self.once(STALE)
        self.assertEqual(len(self.told), 2)

    def test_each_condition_that_was_told_has_one_end_and_no_other_has(self):
        answer = {"a": "bad", "b": "bad"}
        self.chores.update({name: lambda name=name: answer[name] for name in answer})
        self.once()
        answer["b"] = None                  # it never lasted past the grace
        self.once(STALE)
        self.assertEqual((self.conditions(), self.cleared), (["a"], []))
        answer["a"] = None
        for _ in range(3):
            self.once()
        self.assertEqual(self.cleared, ["a"])

    def test_an_end_that_cannot_be_written_is_tried_again(self):
        answer = ["bad"]
        self.chores["c"] = lambda: answer[0]
        self.once()
        self.once(STALE)
        answer[0], self.refuse_to_tell = None, True
        self.once()
        self.refuse_to_tell = False
        self.once()
        self.once()
        self.assertEqual(self.cleared, ["c"])

    def test_one_whose_issue_failed_has_an_end_too(self):
        answer, self.refuse_to_tell = ["bad"], True
        self.chores["c"] = lambda: answer[0]
        self.once()
        self.once(STALE)
        answer[0], self.refuse_to_tell = None, False
        self.once()
        self.assertEqual(self.cleared, ["c"])

    def test_a_chore_that_did_not_look_ends_nothing_and_begins_nothing(self):
        answers = []
        self.chores["c"] = lambda: answers.pop(0)
        for answer, after, told, cleared in (("bad", 60, 0, 0), (SAME, STALE, 0, 0), ("bad", 60, 1, 0), (SAME, 60, 1, 0),
                                             ("bad", STALE, 1, 0), (None, 60, 1, 1), (SAME, STALE, 1, 1), (SAME, STALE, 1, 1)):
            answers.append(answer)
            self.once(after)
            self.assertEqual((len(self.told), len(self.cleared)), (told, cleared), (answer, after))

    def test_what_lasts_that_cannot_be_read_stops_no_cycle(self):
        self.chores["c"] = lambda: None
        self.lasts = None                    # reading it raises
        self.assertEqual(self.once(), Phase("running"))

    def test_what_ended_while_no_supervisor_ran_is_cleared(self):
        self.lasts = {"c", "of-an-older-skill", "recovery", "sessions", "d"}
        self.chores.update(c=lambda: None, d=lambda: "bad")
        self.once()
        self.assertEqual((sorted(self.cleared), self.lasts), (["c", "of-an-older-skill", "recovery", "sessions"], {"d"}))

    def test_they_run_while_halted(self):
        ran = []
        self.chores["snapshots"] = lambda: ran.append(1)
        self.verdict = Verdict(HALTED, "HALT", None)
        self.once()
        self.assertEqual(ran, [1])

    def test_a_sign_of_life_follows_each(self):
        seen = []

        def slow():
            self.mono += 100

        self.chores["a"] = slow
        self.chores["b"] = lambda: seen.append(self.state.read("alive")["mono"])
        self.once()
        self.assertEqual(seen, [160.0])

    def test_the_heartbeat_follows_a_change_of_phase_and_nothing_else(self):
        self.running()
        before = self.beats
        self.assertGreater(before, 0)
        self.once()
        self.assertEqual(self.beats, before)
        self.ends(self.s.live_main(), code=HALTED)
        self.verdict = Verdict(HALTED, "HALT", None)
        self.once()
        self.assertEqual(self.beats, before + 1)

    def test_an_escalation_that_fails_is_tried_again(self):
        self.chores["c"] = lambda: "bad"
        self.refuse_to_tell = True
        self.once()
        self.once(STALE)
        self.refuse_to_tell = False
        self.once()
        self.once()
        self.assertEqual(self.conditions(), ["c", "c"])


class SayEnabledTests(RemoteCase):
    def test_one_record_per_change(self):
        ledger = self.joined("host-a", holder="host-a")

        def states():
            return [(r.body["stop"], r.body["state"]) for r in ledger.records("host-a") if r.kind == "stop"]

        s, c = ("not-enabled", "set"), ("not-enabled", "cleared")
        for enabled, want in ((True, []), (False, [s]), (False, [s]), (True, [s, c]), (True, [s, c]), (False, [s, c, s])):
            self.assertIsNone(say_enabled(ledger, enabled, NOW))
            self.assertEqual(states(), want)
        self.assertEqual(held_stop(ledger.records("host-a"), "not-enabled", NOW)["reason"], "this host is not enabled")
        self.assertIsNone(held_stop(ledger.records("host-a"), "owner", NOW))

    def test_a_push_that_fails_is_told_and_the_record_is_kept(self):
        ledger = self.joined("host-a", holder="host-a", retry_window_s=0.1)
        self.remote.rename(self.tmp / "away.git")
        self.assertIsNotNone(say_enabled(ledger, False, NOW))
        self.assertEqual(len([r for r in ledger.records("host-a") if r.kind == "stop"]), 1)


if __name__ == "__main__":
    unittest.main()
