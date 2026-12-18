import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import threading

from tests import fake_world
from tests.fake_world import KINDS, World, wait_for
from tests.support import RemoteCase

from commands.machine_lock import host_platform
from effects import runner as R
from effects.kind import Kind
from effects.kinds import key
from effects.runner import Runner
from ledger.store import PushOutcome
from supervisor import machine as M

HOST = "vadgr-win-01"
CHILD = str(Path(__file__).resolve().parent / "effect_child.py")
ONE = {"name": "one", "how": "do"}


def unmade(tools, fields):
    if fields["name"] == "a":
        raise ValueError("no build of this hash")
    return fake_world.command(tools, fields)


UNMADE = {**KINDS, "thing": Kind("thing", ("name", "how"), False, fake_world.look, unmade)}


class RunnerCase(RemoteCase):
    def setUp(self):
        super().setUp()
        self.mine = self.joined(HOST)
        self.world = World(self.tmp / "world")
        self.forbidden: str | None = None
        self.unauthorised: str | None = None
        self.steps: list[str] = []
        self.claims: list = []

    def runner(self, **changes) -> Runner:
        values = dict(guard=lambda: self.forbidden, authority=self.authority, tools=self.world,
                      kinds=KINDS, at=self.steps.append)
        values.update(changes)
        return Runner(self.tmp / "home", self.mine, host_platform(), **values)

    def authority(self, kind, fields, claim):
        self.claims.append(claim)
        return self.unauthorised

    def records(self) -> list[tuple[str, dict]]:
        return [(r.kind, r.body) for r in self.remote_records(HOST) if r.kind in ("intent", "completion")]

    def kinds_of(self) -> list[str]:
        return [k for k, _ in self.records()]

    def local(self) -> list[str]:
        folder = self.tmp / "home" / "supervisor" / "effects"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


class RaceTests(RunnerCase):
    def test_the_open_intents_are_read_after_the_key_is_claimed(self):
        # B read them, then waited while A claimed the key, acted and ended; B must see A's intent.
        blind = {"once": Kind("once", ("name", "how"), True, lambda tools, f: fake_world.Found("absent", ""),
                              fake_world.command)}
        a, b = self.runner(kinds=blind), self.runner(kinds=blind)
        real = b._claim

        def late(*args, **kw):
            a.perform("once", ONE, "first")
            return real(*args, **kw)

        with mock.patch.object(b, "_claim", late):
            got = b.perform("once", ONE, "second")
        self.assertEqual(got.state, "blocked", got)
        self.assertEqual(len(self.world.did()), 1)
        self.assertEqual([k for k, body in self.records() if body.get("key") == key("once", ONE)].count("intent"), 1)


    def test_an_intent_closed_after_the_tick_read_it_is_left_alone(self):
        # The tick read the request's intent as open while its push ran; the request then ended refused.
        a, b = self.runner(), self.runner()
        kind = next(n for n, k in KINDS.items() if not k.at_most_once)
        real_open, seen = b._open, []

        def pending(led):
            seen.append(real_open())
            return PushOutcome.PENDING

        with mock.patch.object(type(self.mine), "push", pending):
            self.assertEqual(a.perform(kind, ONE, "first").state, "refused")
        reads = iter([seen[0]])
        with mock.patch.object(b, "_open", lambda: next(reads, None) or real_open()):
            self.assertEqual(b.reconcile(), [])
        self.assertEqual(self.world.did(), [])


class PerformTests(RunnerCase):
    def test_an_effect_happens_once_and_is_recorded(self):
        got = self.runner().perform("thing", ONE, "why")
        self.assertEqual((got.state, self.world.did()), ("done", ["one"]))
        k = key("thing", ONE)
        self.assertEqual(self.records(), [
            ("intent", {"key": k, "kind": "thing", "fields": ONE, "reason": "why", "claim": {}}),
            ("completion", {"key": k, "result": "done", "detail": "seen"})])
        self.assertEqual(self.local(), [])

    def test_the_claim_is_kept_with_the_intent_and_asked_again(self):
        self.runner().perform("thing", ONE, "why", {"by": "x"})
        self.assertEqual(self.records()[0][1]["claim"], {"by": "x"})
        self.assertEqual(self.claims, [{"by": "x"}] * 2)

    def test_an_open_intent_is_judged_under_its_own_claim(self):
        fields = {"name": "b", "how": "fail-before"}
        self.assertEqual(self.runner().perform("thing", fields, "why", {"by": "x"}).state, "failed")
        asked = len(self.claims)
        self.runner().perform("thing", fields, "again", {"by": "y"})
        self.assertEqual(self.claims[asked:][:1], [{"by": "x"}])
        self.assertNotIn({"by": "y"}, self.claims)

    def test_the_order_of_perform(self):
        self.runner().perform("thing", ONE, "why")
        self.assertEqual(self.steps, ["recorded", "guarded", "looked", "intent", "held", "running", "acted", "completed"])

    def test_an_effect_already_done_is_only_recorded(self):
        self.world.do("one")
        got = self.runner().perform("thing", ONE, "why")
        self.assertEqual((got.state, self.world.did()), ("done", ["one"]))
        self.assertEqual(self.kinds_of(), ["intent", "completion"])

    def test_the_lookup_decides_and_not_the_exit_code(self):
        self.assertEqual(self.runner().perform("thing", {"name": "a", "how": "fail-after"}, "").state, "done")
        got = self.runner().perform("thing", {"name": "b", "how": "fail-before"}, "")
        self.assertEqual(got.state, "failed")
        self.assertEqual(self.kinds_of(), ["intent", "completion", "intent"])   # b stays open

    def test_a_forbidden_effect_does_nothing(self):
        self.forbidden = "HALT by the owner"
        got = self.runner().perform("thing", ONE, "why")
        self.assertEqual((got.state, got.why), ("refused", "HALT by the owner"))
        self.assertEqual((self.world.did(), self.records(), self.local()), ([], [], []))

    def test_an_unauthorised_effect_does_nothing(self):
        self.unauthorised = "the epoch moved"
        got = self.runner().perform("thing", ONE, "why")
        self.assertEqual((got.state, got.why, self.world.did(), self.records()), ("refused", "the epoch moved", [], []))

    def test_a_guard_or_authority_that_fails_refuses(self):
        def broken(*a):
            raise OSError("cannot fetch")

        for name in ("guard", "authority"):
            got = self.runner(**{name: broken}).perform("thing", ONE, "why")
            self.assertEqual(got.state, "refused", name)
            self.assertIn("cannot fetch", got.why)
        self.assertEqual(self.world.did(), [])

    def test_a_lookup_that_cannot_tell_refuses(self):
        self.world.mute.write_text("")
        got = self.runner().perform("thing", ONE, "why")
        self.assertEqual((got.state, self.world.did(), self.records()), ("refused", [], []))

    def test_an_intent_that_is_not_pushed_is_no_permission(self):
        for outcome in (PushOutcome.PENDING, PushOutcome.LEASE_LOST, PushOutcome.UNEXPECTED_CONFLICT):
            with mock.patch.object(self.mine, "push", lambda o=outcome, **kw: o):
                got = self.runner().perform("thing", ONE, "why")
            self.assertEqual((got.state, self.world.did()), ("refused", []), outcome)
            self.assertIn(outcome.value, got.why)

    def test_the_guard_is_asked_again_after_the_intent(self):
        asked = []

        def guard():
            asked.append(1)
            return "HALT" if len(asked) > 1 else None

        got = self.runner(guard=guard).perform("thing", ONE, "why")
        self.assertEqual((got.state, self.world.did(), self.kinds_of()), ("refused", [], ["intent", "completion"]))
        self.assertEqual(self.records()[-1][1]["result"], "refused")
        self.assertEqual((self.runner().reconcile(), self.world.did()), ([], []))

    def test_a_refusal_after_its_intent_is_not_acted_on_later(self):
        # A session told refused changes what it asks; the old intent must not act at the next tick.
        with mock.patch.object(self.mine, "push", lambda **kw: PushOutcome.PENDING):
            got = self.runner().perform("thing", ONE, "why")
        self.assertEqual(got.state, "refused")
        self.assertEqual(self.runner().reconcile(), [])
        self.assertEqual(self.world.did(), [])
        self.assertIs(self.mine.push(), PushOutcome.PUSHED)     # the two records were kept here
        self.assertEqual([(k, b.get("result")) for k, b in self.records()], [("intent", None), ("completion", "refused")])

    def test_an_effect_already_done_needs_no_command(self):
        self.world.do("a")
        self.assertEqual(self.runner(kinds=UNMADE).perform("thing", {"name": "a", "how": "do"}, "why").state, "done")

    def test_an_open_intent_that_is_refused_now_is_blocked_and_stays_open(self):
        self.mine.append("intent", {"key": key("thing", ONE), "kind": "thing", "fields": ONE, "reason": "r"})
        self.mine.push()
        self.forbidden = "HALT"
        got = self.runner().perform("thing", ONE, "why")
        self.assertEqual(got.state, "blocked")
        self.assertIn("stays open", got.why)
        self.assertEqual(self.kinds_of(), ["intent"])

    def test_an_authority_that_refuses_after_the_intent_closes_it(self):
        asked = []

        def authority(kind, fields, claim):
            asked.append(1)
            return "the lease went" if len(asked) > 1 else None

        got = self.runner(authority=authority).perform("thing", ONE, "why")
        self.assertEqual((got.state, self.world.did(), self.kinds_of()), ("refused", [], ["intent", "completion"]))
        self.assertEqual((self.runner().reconcile(), self.world.did()), ([], []))

    def test_a_command_that_cannot_be_made_is_refused_before_its_intent(self):
        got = self.runner(kinds=UNMADE).perform("thing", {"name": "a", "how": "do"}, "why")
        self.assertEqual(got.state, "refused")
        self.assertIn("no build of this hash", got.why)
        self.assertEqual((self.records(), self.world.did()), ([], []))

    def test_a_result_that_cannot_be_seen_stays_open(self):
        def at(step):
            if step == "running":
                wait_for(lambda: self.world.did())
                self.world.mute.write_text("")

        got = self.runner(at=at).perform("thing", ONE, "why")
        self.assertEqual((got.state, self.kinds_of()), ("failed", ["intent"]))
        self.world.mute.unlink()
        self.assertEqual([r.state for r in self.runner().reconcile()], ["done"])
        self.assertEqual(self.world.did(), ["one"])

    def test_a_completion_that_is_not_pushed_is_done_and_kept(self):
        pushes = []
        real = self.mine.push

        def push(**kw):
            pushes.append(1)
            return real(**kw) if len(pushes) == 1 else PushOutcome.PENDING

        with mock.patch.object(self.mine, "push", push):
            got = self.runner().perform("thing", ONE, "why")
        self.assertEqual(got.state, "done")
        self.assertEqual(self.mine.pending(), 1)

    def test_unknown_kinds_are_refused(self):
        for kind, fields in (("other", ONE), ("thing", {}), ("thing", {"name": "one"}), ("thing", {**ONE, "more": "x"}),
                             ("thing", {"name": 5, "how": "do"}), ("thing", {"name": "", "how": "do"}), ("", ONE),
                             ("thing", None)):
            got = self.runner().perform(kind, fields, "why")
            self.assertEqual(got.state, "refused", (kind, fields))
        self.assertEqual((self.world.did(), self.records(), self.local()), ([], [], []))

    def test_an_open_intent_is_reconciled_and_not_written_twice(self):
        self.runner().perform("thing", {"name": "b", "how": "fail-before"}, "")
        got = self.runner().perform("thing", {"name": "b", "how": "fail-before"}, "")
        self.assertEqual(got.state, "failed")
        self.assertEqual(self.kinds_of(), ["intent"])

    def test_a_completed_effect_may_be_asked_for_again(self):
        # A later, separate wish for the same key, such as a comment removed by hand.
        self.runner().perform("thing", ONE, "why")
        self.world.path.unlink()
        self.assertEqual(self.runner().perform("thing", ONE, "again").state, "done")
        self.assertEqual(self.kinds_of(), ["intent", "completion"] * 2)

    def test_a_command_that_does_not_start_is_a_failure(self):
        kinds = {"thing": KINDS["thing"].__class__("thing", ("name", "how"), False, KINDS["thing"].look,
                                                   lambda t, f: ["vadgr-no-such-command"])}
        got = self.runner(kinds=kinds).perform("thing", ONE, "why")
        self.assertEqual((got.state, self.kinds_of()), ("failed", ["intent"]))

    def test_a_command_that_never_ends_is_ended(self):
        kinds = {"thing": KINDS["thing"].__class__("thing", ("name", "how"), False, KINDS["thing"].look,
                                                   lambda t, f: [sys.executable, "-c", "import time; time.sleep(600)"])}
        seen = {}

        def at(step):
            if step == "held":
                seen["command"] = self.runner().recorded(key("thing", ONE))[1]

        got = self.runner(kinds=kinds, timeout_s=1, at=at).perform("thing", ONE, "why")
        self.assertEqual(got.state, "failed")
        self.assertFalse(seen["command"].alive(host_platform()))
        self.assertEqual(self.local(), [])


class ProcessTests(RunnerCase):
    def test_the_process_is_recorded_before_it_may_run(self):
        seen = {}

        def at(step):
            if step == "held":
                seen["files"] = self.local()
                seen["recorded"] = self.runner().recorded(key("thing", ONE))
                seen["did"] = self.world.did()
                import time
                time.sleep(0.5)
                seen["did_later"] = self.world.did()

        self.runner(at=at).perform("thing", ONE, "why")
        self.assertEqual(len(seen["recorded"]), 2)            # the runner's and the command's
        self.assertEqual(seen["recorded"][0].pid, os.getpid())
        self.assertNotEqual(seen["recorded"][1].pid, os.getpid())
        self.assertEqual((seen["did"], seen["did_later"]), ([], []))
        self.assertEqual(self.world.did(), ["one"])

    def test_the_runner_records_itself_before_it_asks_anything(self):
        seen = {}

        def guard():
            seen.setdefault("recorded", self.runner().recorded(key("thing", ONE)))
            return "HALT"

        self.runner(guard=guard).perform("thing", ONE, "why")
        self.assertEqual([p.pid for p in seen["recorded"]], [os.getpid()])
        self.assertEqual(self.local(), [])

    def test_a_living_process_holds_its_key(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        platform = host_platform()
        other = M.Process(p.pid, M.started(p.pid, platform), M.boot_id(platform))
        r = self.runner()
        r.record(key("thing", ONE), [other])
        self.assertEqual((r.perform("thing", ONE, "").state, self.world.did()), ("busy", []))
        self.assertEqual(r.recorded(key("thing", ONE)), [other])      # not overwritten
        self.assertEqual(r.perform("thing", {"name": "two", "how": "do"}, "").state, "done")
        p.kill()
        p.wait()
        self.assertEqual(r.perform("thing", ONE, "").state, "done")

    def test_a_dead_process_and_one_of_another_boot_hold_nothing(self):
        platform = host_platform()
        r = self.runner()
        me = M.Process.me(platform)
        r.record(key("thing", ONE), [M.Process(2 ** 30, "1", me.boot), M.Process(me.pid, me.started, "another")])
        self.assertEqual(r.perform("thing", ONE, "").state, "done")

    def test_an_unreadable_process_file_holds_the_key(self):
        folder = self.tmp / "home" / "supervisor" / "effects"
        folder.mkdir(parents=True)
        for text in ("", "{", "[]", '{"processes": [{"pid": "x"}]}', '{"processes": 5}'):
            (folder / key("thing", ONE)).write_text(text)
            self.assertEqual(self.runner().perform("thing", ONE, "").state, "busy", text)

    def test_a_process_that_cannot_be_judged_holds_the_key(self):
        me = M.Process.me(host_platform())
        r = self.runner()
        r.record(key("thing", ONE), [M.Process(me.pid + 1, "x", me.boot)])
        with mock.patch.object(M.Process, "alive", side_effect=PermissionError("denied")):
            self.assertEqual(r.perform("thing", ONE, "").state, "busy")


class ReconcileTests(RunnerCase):
    def open_intent(self, kind="thing", fields=ONE):
        self.mine.append("intent", {"key": key(kind, fields), "kind": kind, "fields": fields, "reason": "r"})
        self.mine.push()

    def test_reconcile(self):
        for world, authority, state, result, did in (
                (True, None, "done", "done", ["one"]), (False, None, "done", "done", ["one"]),
                (True, "moved", "done", "observed", ["one"]), (False, "moved", "void", "void", [])):
            with self.subTest(world=world, authority=authority):
                self.tearDown()
                self.setUp()
                self.open_intent()
                if world:
                    self.world.do("one")
                self.unauthorised = authority
                got = self.runner().reconcile()
                self.assertEqual([g.state for g in got], [state])
                self.assertEqual(self.world.did(), did)
                self.assertEqual(self.records()[-1][1]["result"], result)
                self.assertEqual(self.runner().reconcile(), [])

    def test_a_world_that_cannot_be_read_leaves_it_open(self):
        self.open_intent()
        self.world.mute.write_text("")
        for authority in (None, "moved"):
            self.unauthorised = authority
            self.assertEqual([g.state for g in self.runner().reconcile()], ["blocked"])
        self.assertEqual((self.kinds_of(), self.world.did()), (["intent"], []))

    def test_a_forbidden_moment_completes_nothing(self):
        self.open_intent()
        self.forbidden = "HALT"
        self.assertEqual([g.state for g in self.runner().reconcile()], ["refused"])
        self.assertEqual((self.kinds_of(), self.world.did()), (["intent"], []))

    def test_an_authority_that_cannot_be_told_voids_nothing(self):
        self.open_intent()

        def broken(*_):
            raise OSError("cannot fetch")

        got = self.runner(authority=broken).reconcile()
        self.assertEqual([g.state for g in got], ["refused"])
        self.assertEqual((self.kinds_of(), self.world.did()), (["intent"], []))

    def test_at_most_once(self):
        self.open_intent("once")
        got = self.runner().reconcile()
        self.assertEqual([g.state for g in got], ["blocked"])
        self.assertEqual(self.world.did(), [])
        self.assertEqual(self.kinds_of(), ["intent", "completion"])
        self.assertEqual(self.records()[-1][1]["result"], "unknown")
        self.assertEqual(self.runner().reconcile(), [])

    def test_an_at_most_once_effect_found_done_is_done(self):
        self.open_intent("once")
        self.world.do("one")
        self.assertEqual([g.state for g in self.runner().reconcile()], ["done"])

    def test_an_at_most_once_effect_that_failed_is_never_tried_again(self):
        self.runner().perform("once", {"name": "b", "how": "fail-before"}, "")
        got = self.runner().perform("once", {"name": "b", "how": "fail-before"}, "")
        self.assertEqual(got.state, "blocked")
        # Its doubt closed the intent, and a later ask is still no reason to act again.
        for _ in range(2):
            self.assertEqual(self.runner().perform("once", {"name": "b", "how": "fail-before"}, "").state, "blocked")
        self.assertEqual(self.steps.count("running"), 1)
        self.assertEqual(self.kinds_of(), ["intent", "completion"])

    def test_an_at_most_once_effect_refused_at_its_push_may_be_asked_again(self):
        # Its refusal proves that nothing was sent, so the next ask is no repeat.
        with mock.patch.object(self.mine, "push", lambda **kw: PushOutcome.PENDING):
            self.assertEqual(self.runner().perform("once", {"name": "d", "how": "do"}, "").state, "refused")
        self.assertEqual(self.runner().perform("once", {"name": "d", "how": "do"}, "").state, "done")
        self.assertEqual((self.steps.count("running"), self.world.did()), (1, ["d"]))

    def test_an_at_most_once_effect_done_and_asked_again_is_done(self):
        self.assertEqual(self.runner().perform("once", {"name": "c", "how": "do"}, "").state, "done")
        self.assertEqual(self.runner().perform("once", {"name": "c", "how": "do"}, "").state, "done")
        self.assertEqual(self.steps.count("running"), 1)

    def test_a_command_that_cannot_be_made_fails_and_does_not_hide_the_next(self):
        self.open_intent("thing", {"name": "a", "how": "do"})
        self.open_intent("thing", {"name": "b", "how": "do"})
        # A fixed clock: the wall clock of a WSL machine can step back between the two, and a step back
        # is no reason to wait.
        now = [1000.0]
        got = self.runner(kinds=UNMADE, clock=lambda: now[0]).reconcile()
        self.assertEqual([g.state for g in got], ["failed", "done"])
        self.assertIn("no build of this hash", got[0].why)
        self.assertEqual(self.world.did(), ["b"])
        self.assertEqual([g.state for g in self.runner(kinds=UNMADE, clock=lambda: now[0]).reconcile()], ["waiting"])

    def test_oldest_first_and_one_failure_does_not_hide_the_next(self):
        self.open_intent("thing", {"name": "a", "how": "fail-before"})
        self.open_intent("thing", {"name": "b", "how": "do"})
        got = self.runner().reconcile()
        self.assertEqual([g.state for g in got], ["failed", "done"])
        self.assertEqual(self.world.did(), ["b"])

    def test_a_failed_effect_waits_longer_each_time_and_stays_open(self):
        # A refusal that does not pass would otherwise be acted again at every tick.
        self.open_intent("thing", {"name": "a", "how": "fail-before"})
        now = [1000.0]
        r = lambda: self.runner(clock=lambda: now[0])  # noqa: E731
        self.assertEqual([g.state for g in r().reconcile()], ["failed"])
        for step, want in ((59, "waiting"), (1, "failed"), (119, "waiting"), (1, "failed")):
            now[0] += step
            self.assertEqual([g.state for g in r().reconcile()], [want], (step, now[0]))
        for _ in range(8):
            now[0] += 10 ** 6
            self.assertEqual([g.state for g in r().reconcile()], ["failed"])
        # Never longer than an hour.
        now[0] += 3599
        self.assertEqual([g.state for g in r().reconcile()], ["waiting"])
        now[0] += 1
        self.assertEqual([g.state for g in r().reconcile()], ["failed"])
        self.assertEqual(self.kinds_of(), ["intent"])

    def test_a_done_effect_forgets_its_failures(self):
        fields = {"name": "a", "how": "fail-before"}
        self.open_intent("thing", fields)
        now = [1000.0]
        self.assertEqual([g.state for g in self.runner(clock=lambda: now[0]).reconcile()], ["failed"])
        self.world.do("a")
        now[0] += 60
        self.assertEqual([g.state for g in self.runner(clock=lambda: now[0]).reconcile()], ["done"])
        self.assertEqual(self.local(), [])

    def test_a_key_taken_between_the_look_and_the_record_is_busy(self):
        # Two processes of this host on one key, such as the tick's reconciliation
        # and a session's own call: only one of them may act.
        me = M.Process.me(host_platform())
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        other = M.Process(p.pid, M.started(p.pid, host_platform()), me.boot)
        r = self.runner()
        real = r._held

        def looked_too_early(k):
            free = real(k)
            r.record(k, [other])         # the other one records itself just after this look
            return free

        with mock.patch.object(r, "_held", looked_too_early):
            got = r.perform("thing", ONE, "r")
        self.assertEqual(got.state, "busy")
        self.assertEqual(self.world.did(), [])

    def test_a_kill_during_a_claim_leaves_no_file_that_blocks_the_key(self):
        r = self.runner()
        with mock.patch.object(R.os, "link", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                r.perform("thing", ONE, "r")
        self.assertEqual(self.local(), [])
        self.assertEqual(self.runner().perform("thing", ONE, "r").state, "done")

    def test_two_runners_that_find_one_stale_key_file_do_not_both_claim_it(self):
        k = key("thing", ONE)
        me = M.Process.me(host_platform())
        dead = M.Process(2 ** 22 + 7, me.started, me.boot)
        first, second = self.runner(), self.runner()
        first.record(k, [dead])
        got, real, other = {}, first._held, []

        def found_free(name):
            free = real(name)
            if not other:     # the second runner comes in just after the first one looked
                other.append(threading.Thread(target=lambda: got.update(two=second._claim(k, me))))
                other[0].start()
                other[0].join(2)
            return free

        with mock.patch.object(first, "_held", found_free):
            got["one"] = first._claim(k, me)
        other[0].join(20)
        self.assertEqual((got["one"], got["two"]), (True, False))

    def test_an_unreadable_key_file_older_than_any_run_is_taken(self):
        # As a power cut before a write reached the disk leaves it.
        k = key("thing", ONE)
        path = self.tmp / "home" / "supervisor" / "effects" / k
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        self.assertEqual(self.runner().perform("thing", ONE, "r").state, "busy")
        old = path.stat().st_mtime - 3600
        os.utime(path, (old, old))
        self.assertEqual(self.runner().perform("thing", ONE, "r").state, "done")

    def test_a_key_closed_by_a_perform_leaves_no_back_off(self):
        fields = {"name": "a", "how": "fail-before"}
        self.open_intent("thing", fields)
        now = [1000.0]
        self.assertEqual([g.state for g in self.runner(clock=lambda: now[0]).reconcile()], ["failed"])
        self.world.do("a")
        self.assertEqual(self.runner(clock=lambda: now[0]).perform("thing", fields, "r").state, "done")
        state = self.tmp / "home" / "supervisor" / "effects-backoff"
        self.assertNotIn(key("thing", fields), state.read_text(encoding="utf-8") if state.exists() else "")

    def test_a_busy_key_waits(self):
        self.open_intent()
        me = M.Process.me(host_platform())
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        r = self.runner()
        r.record(key("thing", ONE), [M.Process(p.pid, M.started(p.pid, host_platform()), me.boot)])
        self.assertEqual([g.state for g in r.reconcile()], ["busy"])
        self.assertEqual(self.world.did(), [])

    def test_an_opaque_record_is_not_acted_on(self):
        import json
        line = json.dumps({"schema": 9, "id": "x", "host": HOST, "kind": "intent", "at": "t", "body": {
            "key": key("thing", ONE), "kind": "thing", "fields": ONE, "reason": ""}})
        path = self.mine.own_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline=chr(10)) as fh:
            fh.write(line + chr(10))
        self.mine.commit([path.relative_to(self.mine.clone).as_posix()], "opaque")
        self.assertEqual((self.runner().reconcile(), self.world.did()), ([], []))

    def test_another_hosts_intent_is_not_touched(self):
        other = self.joined("vadgr-macos-01")
        other.append("intent", {"key": key("thing", ONE), "kind": "thing", "fields": ONE, "reason": ""})
        other.push()
        self.mine.fetch()
        self.mine.merge_remote()
        self.assertEqual(self.runner().reconcile(), [])

    def test_a_malformed_or_unknown_intent_is_blocked_and_not_dropped(self):
        for body in ({}, {"key": "k"}, {"key": "k", "kind": "other", "fields": ONE},
                     {"key": "wrong", "kind": "thing", "fields": ONE}, {"key": 5, "kind": "thing", "fields": ONE}):
            self.mine.append("intent", body)
        self.mine.push()
        got = self.runner().reconcile()
        self.assertEqual({g.state for g in got}, {"blocked"})
        self.assertEqual(self.world.did(), [])


class KillTests(RunnerCase):
    STEPS = ("recorded", "guarded", "looked", "intent", "held", "running", "acted")

    def test_a_kill_at_every_step(self):
        for step in self.STEPS:
            with self.subTest(step=step):
                self.tearDown()
                self.setUp()
                p = subprocess.Popen([sys.executable, "-B", CHILD, "--runner", str(self.tmp), HOST, self.remote_url, step],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertTrue(wait_for(lambda: (self.tmp / "stopped").exists()), p.poll())
                    if step == "running":
                        self.assertTrue(wait_for(lambda: self.world.did() == ["one"]))
                finally:
                    p.kill()
                    p.communicate()
                # The next session: first what is open, then the same wish.
                self.mine.fetch()
                self.mine.merge_remote()
                wait_for(lambda: not any(r.state == "busy" for r in self.runner().reconcile()), 30)
                self.assertEqual(self.runner().perform("thing", ONE, "again").state, "done")
                self.assertEqual(self.world.did(), ["one"], step)
                records = self.kinds_of()
                self.assertEqual(records.count("intent"), records.count("completion"), step)

    def test_a_killed_runner_never_leaves_a_command_that_acts_later(self):
        # Held and not yet let go: it must not act when its runner is gone.
        p = subprocess.Popen([sys.executable, "-B", CHILD, "--runner", str(self.tmp), HOST, self.remote_url, "held"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertTrue(wait_for(lambda: (self.tmp / "stopped").exists()))
        p.kill()
        p.communicate()
        import time
        time.sleep(1.5)
        self.assertEqual(self.world.did(), [])


if __name__ == "__main__":
    unittest.main()
