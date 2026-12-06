import json
import sys
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_supervisor_cycle import CycleCase
from tests.test_supervisor_pairs import SkillCase

from commands.machine_lock import host_platform
from supervisor.alive import Phase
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

    def ask(self, commit=None, kind="pin", pin=None):
        return self.h.request(commit or self.one, kind, pin or commit or self.one)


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

    def test_a_failed_pin_is_taken_again_only_when_it_changes(self):
        self.script = "import sys; sys.exit(1)"
        self.ask()
        self.h.proceed()
        self.assertEqual(self.store.read().refused, self.one)

    def test_a_rollback_remembers_the_pin_it_came_back_from_and_is_recorded(self):
        self.h.request(self.one, "rollback", self.two)
        self.assertIsNone(self.h.proceed())
        self.assertEqual(self.store.read(), Pairs(self.one, [], self.two))
        self.assertEqual(self.records, [("rollback", {"from": self.two, "to": self.one, "pin": self.two})])

    def test_a_rollback_that_fails_keeps_this_pair_and_refuses_no_pin(self):
        self.script = "import sys; sys.exit(1)"
        self.h.request(self.one, "rollback", self.two)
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
        self.pin = Pin(self.store, self.clone, self.two, lambda: (self.named, self.problems), self.h)

    def test_no_pin_and_the_same_pin_ask_nothing_of_the_network(self):
        for named in (None, self.two):
            self.named = named
            self.assertIsNone(self.pin.step())
        self.assertEqual((self.h.target, self.fetches), (None, 0))

    def test_a_new_pin_asks_for_a_handover_once(self):
        self.named = self.one
        for _ in range(3):
            self.assertIsNone(self.pin.step())
        self.assertEqual(self.h.target, self.one)
        self.assertEqual(self.h.kind, "pin")

    def test_a_pin_that_goes_back_withdraws_it(self):
        self.named = self.one
        self.pin.step()
        self.named = self.two
        self.pin.step()
        self.assertIsNone(self.h.target)

    def test_it_never_withdraws_a_rollback(self):
        self.named = self.two
        self.h.request(self.one, "rollback", self.two)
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
        pin = Pin(self.store, self.clone, None, lambda: (self.named, []), self.h)
        self.assertIsNone(pin.step())
        pin.limit()
        pin.completed()
        self.assertEqual((self.h.target, self.store.read().order), (None, []))


class GateTests(HandoverCase):
    def setUp(self):
        super().setUp()
        self.children = 0
        self.pin = Pin(self.store, self.clone, self.two, lambda: (None, []), self.h, children=lambda: self.children)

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
