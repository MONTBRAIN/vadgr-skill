import json
import sys
from datetime import datetime, timezone
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_supervisor_cycle import CycleCase
from tests.test_supervisor_canary import MAC, judged, said
from tests.test_supervisor_pairs import HOST, SkillCase

from commands.machine_lock import host_platform
from supervisor.alive import Phase
from supervisor.canary import Flag
from supervisor.handover import ACK, REQUEST, Handover, Pin
from supervisor.pairs import Pairs
from supervisor.preflight import HALTED, Verdict
from supervisor.state import State

PLATFORM = host_platform()


class HandoverCase(SkillCase):
    """The running pair is `two`, and a new copy is a real process of one line."""

    ACKS = ("import json, pathlib, sys, time; "
            "pathlib.Path(sys.argv[1], 'supervisor', 'handover-ack').write_text(json.dumps({'id': sys.argv[2]})); time.sleep(60)")

    def setUp(self):
        super().setUp()
        self.clone.fetch()
        for commit in (self.one, self.two):
            self.assertIsNone(self.store.build(commit))
        self.store.install(self.two)
        self.state = State(self.home)
        self.script, self.started, self.touched = self.ACKS, [], 0
        self.records, self.procs = [], []
        self.h = self.make()

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
        super().tearDown()

    def make(self, **kw) -> Handover:
        values = dict(hang_s=10, touch=self.touch, record=lambda kind, body: self.records.append((kind, body)))
        return Handover(self.home, PLATFORM, self.store, self.clone, self.two, start=self.start, **{**values, **kw})

    def start(self, commit, rid):
        self.started.append((commit, rid, self.store.read().installed))
        p = subprocess.Popen([sys.executable, "-c", self.script, str(self.home), rid])
        self.procs.append(p)
        return p

    def touch(self):
        self.touched += 1

    named, problems, mono, now, fencing, said = None, (), 1000.0, datetime(2026, 12, 13, 12, tzinfo=timezone.utc), 4, ()

    def follower(self, running="two", **kw) -> Pin:
        return Pin(self.store, self.clone, getattr(self, running) if running else None, lambda: (self.named, list(self.problems)), self.h,
                   **{"host": HOST, "flag": Flag(self.home), "records": lambda: list(self.said), "fencing": lambda: self.fencing,
                      "date": lambda: self.now, "interval_s": 120, "monotonic": lambda: self.mono, **kw})

    def ask(self, commit=None, kind="pin"):
        return self.h.request(commit or self.one, kind)


class RequestTests(HandoverCase):
    def test_a_request_is_one_file_that_a_session_reads(self):
        self.assertIsNone(self.ask())
        first = self.state.read(REQUEST)
        self.assertEqual(first["commit"], self.one)
        self.assertRegex(first["id"], r"^[0-9a-f]{32}$")
        self.ask()
        self.assertEqual(self.state.read(REQUEST), first)
        self.assertEqual(self.h.target, self.one)

    def test_another_target_is_another_request(self):
        self.ask()
        first = self.state.read(REQUEST)["id"]
        self.ask(self.merge)
        self.assertNotEqual(self.state.read(REQUEST)["id"], first)
        self.assertEqual(self.h.target, self.merge)

    def test_the_copy_is_built_before_a_session_is_asked_to_end(self):
        self.assertFalse(self.store.sound(self.merge))
        self.ask(self.merge)
        self.assertTrue(self.store.sound(self.merge))

    def test_a_copy_that_cannot_be_built_asks_nobody(self):
        self.assertIsNotNone(self.ask("a" * 40))
        self.assertIsNone(self.h.target)
        self.assertFalse(self.state.path(REQUEST).exists())

    def test_withdraw(self):
        self.ask()
        self.h.withdraw()
        self.assertIsNone(self.h.target)
        self.assertFalse(self.state.path(REQUEST).exists())


class ProceedTests(HandoverCase):
    def test_an_acknowledged_handover(self):
        self.ask()
        self.assertIsNone(self.h.proceed())
        self.assertTrue(self.h.gone)
        self.assertEqual(self.started[0][0], self.one)
        self.assertEqual(self.started[0][2], self.one)          # a crash from here starts the new one
        self.assertEqual(self.store.read(), Pairs(self.one, [], None))
        self.assertIsNone(self.procs[0].poll())
        self.assertEqual(self.records, [])

    def test_no_acknowledgement_in_time(self):
        self.script = "import time; time.sleep(60)"
        self.h = self.make(hang_s=1.5)
        self.ask()
        why = self.h.proceed()
        self.assertIsNotNone(why)
        self.assertFalse(self.h.gone)
        self.assertIsNotNone(self.procs[0].poll())              # ended
        self.assertEqual(self.store.read(), Pairs(self.two, [], self.one))
        self.assertIsNone(self.h.target)
        self.assertFalse(self.state.path(REQUEST).exists())
        self.assertGreater(self.touched, 1)                     # it must not read as hung itself
        self.assertEqual(self.clone.head(), self.two)

    def test_a_copy_that_dies_is_not_waited_for(self):
        self.script = "import sys; sys.exit(1)"
        self.h = self.make(hang_s=60)
        self.ask()
        before = time.monotonic()
        self.assertIsNotNone(self.h.proceed())
        self.assertLess(time.monotonic() - before, 30)
        self.assertEqual(self.store.read().installed, self.two)

    def test_an_acknowledgement_of_another_request_counts_for_nothing(self):
        self.state.write(ACK, {"id": "f" * 32})
        for script in ("import time; time.sleep(60)", self.ACKS.replace("sys.argv[2]", "'f' * 32")):
            self.script = script
            self.h = self.make(hang_s=2)
            self.ask()
            self.assertIsNotNone(self.h.proceed())

    def test_a_copy_that_did_not_answer_is_refused(self):
        self.script = "import sys; sys.exit(1)"
        self.ask()
        self.h.proceed()
        self.assertEqual(self.store.read().refused, self.one)

    def test_one_that_could_not_be_built_or_started_refuses_nothing(self):
        for what in ((self.h, "_start", mock.Mock(side_effect=OSError("no"))), (self.store, "build", lambda commit: "no disk")):
            self.store.write(Pairs(self.two, [], self.merge))
            self.ask()
            with mock.patch.object(*what):
                self.assertIn("no", self.h.proceed())
            self.assertEqual(self.store.read(), Pairs(self.two, [], self.merge))

    def test_a_rollback_remembers_the_commit_it_came_back_from_and_is_recorded(self):
        self.h.request(self.one, "rollback")
        self.assertIsNone(self.h.proceed())
        self.assertEqual(self.store.read(), Pairs(self.one, [], self.two))
        self.assertEqual(self.records, [("rollback", {"from": self.two, "to": self.one})])

    def test_a_rollback_that_fails_keeps_this_pair_and_refuses_nothing(self):
        self.script = "import sys; sys.exit(1)"
        self.h.request(self.one, "rollback")
        self.assertIsNotNone(self.h.proceed())
        self.assertEqual(self.store.read(), Pairs(self.two, [], None))
        self.assertEqual([(k, b["to"], "acknowledge" in b["why"]) for k, b in self.records], [("handover-failed", self.one, True)])

    def test_a_start_that_raises_is_a_reason(self):
        self.ask()
        with mock.patch.object(self.h, "_start", mock.Mock(side_effect=OSError("no"))):
            self.assertIn("no", self.h.proceed())
        self.assertEqual(self.store.read().installed, self.two)

    def test_a_torn_copy_is_built_again_first(self):
        self.ask()
        (self.store.folder(self.one) / "supervisor" / "process.py").write_text("")
        self.assertIsNone(self.h.proceed())
        self.assertTrue(self.store.sound(self.one))


class PinTests(HandoverCase):
    def setUp(self):
        super().setUp()
        self.named, self.problems, self.fetches = None, [], 0
        real = self.clone.fetch

        def fetch():
            self.fetches += 1
            return real()
        self.clone.fetch = fetch
        self.pin = self.follower()

    def test_the_tip_is_read_once_per_interval_with_a_pin_and_with_none(self):
        for seconds, named, n in ((0, None, 1), (0, self.two, 1), (119, None, 1), (1, None, 2), (1, self.two, 2)):
            self.named, self.mono = named, self.mono + seconds
            self.assertIsNone(self.pin.step())
            self.assertEqual((self.h.target, self.fetches), (None, n), seconds)

    def test_a_new_pin_asks_for_a_handover_once(self):
        self.named = self.one
        for _ in range(3):
            self.assertIsNone(self.pin.step())
        self.assertEqual(self.h.target, self.one)
        self.assertEqual(self.h.kind, "pin")

    def test_a_new_pin_is_fetched_at_once(self):
        self.pin.step()
        self.named = self.one
        self.pin.step()
        self.assertEqual(self.fetches, 2)

    def test_a_pin_that_goes_back_withdraws_it(self):
        self.named = self.one
        self.pin.step()
        self.named = self.two
        self.pin.step()
        self.assertIsNone(self.h.target)

    def test_it_never_withdraws_a_rollback(self):
        self.named = self.two
        self.h.request(self.one, "rollback")
        self.pin.step()
        self.assertEqual(self.h.target, self.one)

    def test_a_pin_to_an_unmerged_commit_is_told_and_not_taken(self):
        self.named = self.side
        self.assertIn(self.side[:12], self.pin.step())
        self.assertIsNone(self.h.target)

    def test_a_bad_record_is_told_and_the_good_one_before_it_holds(self):
        self.named, self.problems = self.one, ["skill-pin is not a pin"]
        self.assertIn("not a pin", self.pin.step())
        self.assertEqual(self.h.target, self.one)

    def test_a_refused_pin_is_left_alone_until_it_changes(self):
        self.store.write(Pairs(self.two, [], self.one))
        self.named = self.one
        for _ in range(3):              # said for as long as it lasts, so that it reaches the owner
            self.assertIn(self.one[:12], self.pin.step())
        self.assertIsNone(self.h.target)
        self.named = self.merge
        self.assertIsNone(self.pin.step())
        self.assertEqual(self.h.target, self.merge)

    def test_a_fetch_that_fails_is_told_and_a_known_commit_is_still_taken(self):
        self.docs.rename(self.tmp / "away.git")
        self.named = self.one
        self.assertIsNotNone(self.pin.step())
        self.assertEqual(self.h.target, self.one)

    def test_a_fetch_that_failed_is_told_until_one_goes_through(self):
        away = self.docs.rename(self.tmp / "away.git")
        why = self.pin.step()
        self.mono += 60
        self.assertEqual((self.pin.step(), self.fetches, bool(why)), (why, 1, True))
        away.rename(self.docs)
        self.mono += 60
        self.assertEqual((self.pin.step(), self.fetches), (None, 2))

    def test_the_limit_rolls_back_to_the_previous_pair(self):
        self.named = self.two
        self.pin.step()
        self.store.completed(self.one)
        self.pin.limit()
        self.assertEqual((self.h.target, self.h.kind), (self.one, "rollback"))
        self.h.proceed()
        self.assertEqual(self.store.read().refused, self.two)

    def test_the_limit_with_no_previous_pair_stays(self):
        self.pin.limit()
        self.assertIsNone(self.h.target)

    def test_a_completed_tick_is_kept_and_old_copies_go(self):
        self.store.build(self.merge)
        self.store.completed(self.merge)
        self.store.completed(self.one)
        self.pin.completed()
        self.assertEqual(self.store.read().order[-1], self.two)
        self.assertEqual(self.store.previous(), self.one)
        self.assertFalse(self.store.folder(self.merge).exists())

    def test_a_supervisor_that_is_no_copy_takes_no_pin(self):
        self.named = self.one
        pin = self.follower(None)
        self.assertIsNone(pin.step())
        pin.limit()
        pin.completed()
        self.assertEqual((self.h.target, self.store.read().order), (None, []))


class CanaryTests(HandoverCase):
    """With no pin: `merge` is above `two`, which runs here, and `one` completed a tick before."""

    def setUp(self):
        super().setUp()
        self.flag, self.pin = Flag(self.home), self.follower()
        self.mine, self.theirs = [judged(self.merge, HOST)], [judged(self.merge, MAC)]

    def test_one_that_is_bound_to_this_host_is_flagged_before_it_is_asked_for(self):
        self.said = self.mine
        seen, real = [], self.h.request
        with mock.patch.object(self.h, "request", lambda *a: seen.append(self.flag.read()) or real(*a)):
            for _ in range(2):
                self.assertIsNone(self.pin.step())
        self.assertEqual(seen[0], {"schema": 1, "commit": self.merge, "fencing": 4, "date": "2026-12-13T12:00:00Z", "done": False})
        self.assertEqual((self.h.target, self.h.kind), (self.merge, "pin"))

    def test_one_of_another_host_waits_until_it_passed_and_has_no_flag(self):
        self.said = self.theirs
        self.assertIsNone(self.pin.step())
        self.assertIsNone(self.h.target)
        self.said = [*self.theirs, said(self.merge, "passed", MAC)]
        self.assertIsNone(self.pin.step())
        self.assertEqual((self.h.target, self.flag.read()), (self.merge, None))

    def test_a_pinned_host_flags_nothing(self):
        self.said, self.named = self.mine, self.merge
        self.assertIsNone(self.pin.step())
        self.assertEqual((self.h.target, self.flag.read()), (self.merge, None))

    def test_a_pin_on_the_commit_that_still_counts_ends_the_count(self):
        self.flag.write(self.two, 1, "d")
        self.named = self.side                                # no commit that the owner merged
        self.pin.step()
        self.assertTrue(self.flag.counts(self.two))
        self.named = self.two
        self.assertIsNone(self.pin.step())
        self.assertIsNone(self.flag.read())
        self.flag.write(self.two, 1, "d")
        self.flag.done()                                      # what it has counted is still said
        self.pin.step()
        self.assertTrue(self.flag.of(self.two)["done"])

    def test_with_no_time_of_github_nothing_starts(self):
        self.said, self.now = self.mine, None
        self.assertIn("GitHub", self.pin.step())
        self.assertEqual((self.h.target, self.flag.read()), (None, None))

    def test_a_host_that_runs_the_commit_flags_it_at_once_and_only_until_it_has_a_result(self):
        for rows, want in (([judged(self.two, HOST)], True), ([judged(self.two, HOST), said(self.two, "passed", HOST)], False),
                           ([judged(self.two, HOST), said(self.two, "bad", HOST)], False), ([judged(self.two, MAC)], False)):
            self.flag.remove()
            self.said = rows
            self.pin.step()
            self.assertEqual((self.flag.counts(self.two), self.h.target), (want, None), rows)

    def test_a_flag_that_is_there_keeps_its_date_and_what_was_done(self):
        self.said = [judged(self.two, HOST)]
        self.pin.step()
        self.flag.done()
        self.now = None
        self.assertIsNone(self.pin.step())
        self.assertTrue(self.flag.of(self.two)["done"])

    def test_a_result_that_is_not_in_the_ledger_yet_is_not_written_over(self):
        self.said = self.mine
        self.flag.write(self.two, 1, "d")
        self.flag.done()
        self.assertIn("not in the ledger", self.pin.step())
        self.assertEqual((self.flag.read()["commit"], self.h.target), (self.two, None))
        self.store.write(Pairs(self.two, [], self.one))
        self.flag.write(self.one, 1, "d")                     # failed here, and not said yet
        self.assertIn("not in the ledger", self.pin.step())
        self.flag.write(self.side, 1, "d")                    # of one that never ran here
        self.assertIsNone(self.pin.step())
        self.assertEqual((self.flag.read()["commit"], self.h.target), (self.merge, self.merge))

    def test_the_fencing_number_is_the_one_of_the_handover(self):
        self.said = self.mine
        self.pin.step()
        self.fencing, seen = 9, []
        with mock.patch.object(self.h, "proceed", lambda: seen.append(self.flag.read()) or "no"):
            self.pin.gate()
        self.assertEqual((seen[0]["fencing"], seen[0]["date"]), (9, "2026-12-13T12:00:00Z"))

    def test_a_copy_that_did_not_answer_is_left_to_the_flag_and_not_asked_again(self):
        self.said, self.script = self.mine, "import sys; sys.exit(1)"
        self.pin.step()
        self.pin.gate()
        self.assertEqual((self.store.read(), self.flag.read()["commit"]), (Pairs(self.two, [], self.merge), self.merge))
        self.pin.step()
        self.assertIsNone(self.h.target)

    def test_one_that_cannot_be_built_or_started_is_tried_again_at_the_next_fetch(self):
        self.said, built = self.mine, []
        with mock.patch.object(self.store, "build", lambda commit: built.append(commit) or "the disk is full"):
            for seconds, n in ((0, 1), (60, 1), (59, 1), (1, 2)):
                self.mono += seconds
                self.assertIn("disk", self.pin.step())
                self.assertEqual(len(built), n, seconds)
        self.mono += 120
        self.assertIsNone(self.pin.step())
        with mock.patch.object(self.h, "_start", mock.Mock(side_effect=OSError("no"))):
            self.pin.gate()
        self.assertIsNone(self.store.read().refused)
        self.assertIn("no", self.pin.step())
        self.assertIsNone(self.h.target)
        self.mono += 120
        self.assertIsNone(self.pin.step())
        self.assertEqual(self.h.target, self.merge)

    def test_while_its_ticks_count_nothing_is_proved_and_nothing_goes_back(self):
        self.store.completed(self.one)
        self.flag.write(self.two, 1, "d")
        self.pin.completed()
        self.pin.limit()
        self.assertEqual((self.store.read().order, self.h.target), ([self.one], None))
        self.flag.done()                                      # it counted its ticks, and the ledger does not have it yet
        self.pin.limit()
        self.assertIsNone(self.h.target)
        self.flag.write(self.merge, 1, "d")                   # of another commit
        self.pin.limit()
        self.assertEqual(self.h.target, self.one)
        self.flag.write(self.two, 1, "d")
        self.pin.prove()
        self.assertEqual(self.store.read().order[-1], self.two)


class GateTests(HandoverCase):
    def setUp(self):
        super().setUp()
        self.children = 0
        self.pin = self.follower(children=lambda: self.children)

    def test_the_skill_commit_of_this_copy_and_no_other(self):
        self.clone.checkout(self.one)
        self.assertIsNone(self.pin.gate())
        self.assertEqual(self.clone.head(), self.two)

    def test_a_skill_clone_that_cannot_be_put_there_starts_nothing(self):
        (self.home / "skill").rename(self.tmp / "gone")
        phase = self.pin.gate()
        self.assertEqual(phase.name, "waiting")

    def test_a_handover_waits_for_the_children(self):
        self.ask()
        self.children = 1
        self.assertEqual(self.pin.gate().name, "waiting")
        self.assertEqual(self.started, [])
        self.children = 0
        self.assertEqual(self.pin.gate().name, "waiting")
        self.assertTrue(self.h.gone)

    def test_a_failed_handover_lets_this_pair_go_on(self):
        self.script = "import sys; sys.exit(1)"
        self.ask()
        self.assertIsNone(self.pin.gate())
        self.assertFalse(self.h.gone)
        self.assertEqual(self.clone.head(), self.two)
        self.assertEqual([k for k, _ in self.records], ["handover-failed"])


class CycleGateTests(CycleCase):
    def test_it_is_asked_before_the_preflight_and_only_without_a_main_session(self):
        asked = []

        def gate():
            asked.append(self.asked)
            return self.answer

        object.__setattr__(self.cycle.parts, "gate", gate)
        self.answer = Phase("waiting", "a handover")
        self.assertEqual(self.once(), Phase("waiting", "a handover"))
        self.assertEqual((asked, self.asked, self.fake.sessions), ([0], 0, []))
        self.answer = None
        self.running()
        n = len(asked)
        self.once()
        self.assertEqual(len(asked), n)

    def test_it_is_asked_under_a_stop_too(self):
        self.verdict = Verdict(HALTED, "HALT", None)
        object.__setattr__(self.cycle.parts, "gate", lambda: Phase("waiting", "a handover"))
        self.assertEqual(self.once().reason, "a handover")

    def test_the_limit_and_the_first_tick_are_said(self):
        said = []
        object.__setattr__(self.cycle.parts, "limit", lambda: said.append("limit"))
        object.__setattr__(self.cycle.parts, "completed", lambda: said.append("tick"))
        for _ in range(3):
            while not self.s.live_main():
                self.once(4000)
            self.ends(self.s.live_main())
            self.once()
        self.assertEqual(said, ["limit"])
        while not self.s.live_main():
            self.once(4000)
        self.ticks[self.s.live_main().token] = 1
        for _ in range(3):
            self.once()
        self.assertEqual(said, ["limit", "tick"])


if __name__ == "__main__":
    unittest.main()
