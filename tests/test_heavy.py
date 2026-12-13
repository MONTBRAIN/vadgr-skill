import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.set_one import full_constants
from tests.test_effects_run import PLATFORM, TokenCase

from commands import heavy
from commands.desktop import Seen
from commands.machine_lock import Holder as LockHolder
from commands.machine_lock import MachineLock, read_holder
from supervisor import machine as M
from supervisor.state import State

# WSL's kernel is Linux, so there the suite proves the flock branch.
NATIVE = "linux" if PLATFORM == "wsl" else PLATFORM
MAIN, CHILD = "a" * 32, "b" * 32
HERE, GONE = Seen(None, "10-5"), Seen("this account does not have the screen", "10-5")


class HeavyCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.others, self.started, real = [], [], heavy.detached.start

        def start(args, log):
            self.started.append(real(args, log))
            return self.started[-1]
        for patch in (mock.patch.object(heavy, "host_platform", lambda: NATIVE), mock.patch.object(heavy.detached, "start", start)):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        # Before the home goes: the record in it names the holder of a take that was its own process.
        self.stop_all()
        super().tearDown()

    def stop_all(self):
        for p in (*self.others, *self.started):
            p.kill()
            p.wait(20)
        for token in (MAIN, CHILD):
            named = self.holder(token)
            # In HoldTests the holder is this process.
            if named is not None and named.pid != os.getpid() and named.alive(NATIVE):
                M.end(named, NATIVE)

    def other(self) -> M.Process:
        """A process that stands for a session's."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        self.others.append(p)
        return M.Process(p.pid, M.started(p.pid, NATIVE), M.boot_id(PLATFORM))

    def call(self, what, *more, token=MAIN, nonce=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = heavy.main([what, "--home", str(self.home), "--nonce", nonce or self.nonce, "--token", token, *more])
        return {"exit": code, **json.loads(out.getvalue())}

    def take(self, cell="H01", *more, token=MAIN, duration="60", **kw):
        return self.call("take", "--cell", cell, "--duration", duration, *more, token=token, **kw)

    def record(self, token=MAIN):
        return State(self.home).read(heavy.record_of(heavy.key_of(token)))

    def holder(self, token=MAIN):
        return M.Process.from_dict((self.record(token) or {}).get("holder"))

    def free(self) -> bool:
        lock = MachineLock(self.home, LockHolder("t", "t", "t", "t", 1), platform=NATIVE)
        got = lock.acquire(timeout_s=0)
        if got:
            lock.release()
        return got

    def until(self, what, limit_s=30):
        deadline = time.monotonic() + limit_s
        while not what():
            self.assertLess(time.monotonic(), deadline, "it did not happen")
            time.sleep(0.05)


class TakeTests(HeavyCase):
    def test_a_hold_outlives_the_command_and_is_released(self):
        self.entry()
        got = self.take()
        self.assertEqual((got["exit"], got["state"], got["cell"]), (0, "held", "H01"))
        self.assertFalse(self.free())
        self.assertEqual(read_holder(self.home, NATIVE).cell, "H01")
        self.assertEqual(self.call("check")["state"], "held")
        got = self.call("release")
        self.assertEqual((got["exit"], got["state"], got["cell"]), (0, "free", "H01"))
        self.assertTrue(self.free())
        self.assertEqual(self.call("release")["state"], "not held")

    def test_a_second_session_is_busy_and_takes_it_later(self):
        self.entry()
        self.entry("child", kind="closing")
        self.take()
        got = self.take("H02", token=CHILD)
        self.assertEqual((got["exit"], got["state"], got["by"]["cell"]), (1, "busy", "H01"))
        self.assertEqual(self.call("check")["state"], "held")
        self.assertEqual(self.call("release", token=CHILD)["state"], "not held")
        self.assertFalse(self.free())
        self.call("release")
        self.assertEqual(self.take("H02", token=CHILD)["state"], "held")

    def test_the_same_session_again(self):
        self.entry()
        self.take()
        first = self.holder()
        self.assertEqual(self.take()["state"], "held")
        self.assertEqual(self.holder(), first)
        got = self.take("H02")
        self.assertEqual((got["state"], got["by"]["cell"]), ("busy", "H01"))
        self.assertEqual(self.record()["cell"], "H01")

    def test_a_cell_held_with_no_screen_is_not_held_for_the_screen(self):
        self.entry()
        self.take()
        self.assertEqual(self.take("H01", "--screen")["state"], "busy")

    def test_two_takes_at_once_give_one_hold(self):
        self.entry()
        self.entry("child", kind="closing")
        command = [sys.executable, "-B", str(Path(heavy.__file__)), "take", "--home", str(self.home), "--nonce", self.nonce,
                   "--duration", "60"]
        if PLATFORM == "wsl":
            self.skipTest("a command of its own would take the lock of this machine's Windows")
        both = [subprocess.Popen([*command, "--token", t, "--cell", c], stdout=subprocess.PIPE, text=True)
                for t, c in ((MAIN, "H01"), (CHILD, "H02"))]
        got = [json.loads(p.communicate(timeout=90)[0]) for p in both]
        self.assertEqual(sorted(g["state"] for g in got), ["busy", "held"], got)
        winner = MAIN if got[0]["state"] == "held" else CHILD
        self.assertEqual(self.call("check", token=winner)["state"], "held")
        self.assertIsNone(self.record(CHILD if winner == MAIN else MAIN))

    def test_the_lock_that_setup_or_a_gate_holds_is_busy(self):
        self.entry()
        with MachineLock(self.home, LockHolder("h", "gates", "vadgr-suite", "t", 1), platform=NATIVE):
            got = self.take()
        self.assertEqual((got["state"], got["by"]["cell"]), ("busy", "vadgr-suite"))
        self.assertIsNone(self.record())

    def test_who_may_take_it(self):
        self.assertEqual(self.take()["state"], "refused")
        self.entry(process=False)
        self.assertIn("process", self.take()["why"])
        self.sessions._write([])
        self.entry()
        for kw in ({"token": "f" * 32}, {"nonce": "f" * 32}):
            self.assertEqual(self.take(**kw)["state"], "refused", kw)
        self.assertTrue(self.free())

    def test_a_child_that_is_no_closing_pass_or_has_no_process(self):
        self.entry("child", kind="review")
        self.assertEqual(self.take(token=CHILD)["state"], "refused")
        self.sessions._write([])
        self.entry("child", process=False, kind="closing")
        self.assertIn("process", self.take(token=CHILD)["why"])
        self.sessions._write([])
        self.entry("child", kind="closing")
        self.assertEqual(self.take(token=CHILD, nonce="f" * 32)["state"], "refused")

    def test_the_duration(self):
        self.entry()
        for seconds in ("0", "-1", "43201"):
            self.assertIn("duration", self.take(duration=seconds)["why"], seconds)
        self.assertEqual(self.take(duration="43200")["state"], "held")

    def test_halt_refuses_a_take_and_never_a_release(self):
        self.entry()
        self.take()
        self.owner_writes("HALT", "x\n", "stop")
        self.assertEqual(self.call("release")["state"], "free")
        got = self.take()
        self.assertEqual((got["state"], got["why"]), ("refused", "HALT is in force"))

    def test_a_wsl_host_has_no_visual_cell(self):
        self.entry()
        with mock.patch.object(heavy, "host_platform", lambda: "wsl"):
            got = self.take("H01", "--screen")
        self.assertEqual((got["exit"], got["state"], self.started), (1, "refused", []))
        self.assertIn("visual", got["why"])

    def test_a_wsl_host_is_told_which_cell_of_windows_is_in_its_way(self):
        self.entry()
        orders = []

        def busy(home, order):
            orders.append(order)
            return [sys.executable, "-c", f"raise SystemExit({heavy._BUSY})"]
        with mock.patch.object(heavy, "host_platform", lambda: "wsl"), mock.patch.object(heavy, "_command", busy), \
                mock.patch.object(heavy, "read_holder", lambda home, platform: LockHolder("w", "s", "H07 " + platform, "t", 1)):
            got = self.take()
        self.assertEqual((got["state"], got["by"]["cell"], orders[0].platform), ("busy", "H07 wsl", "wsl"))

    def test_a_holder_that_ends_before_it_answers(self):
        self.entry()
        with mock.patch.object(heavy, "_command", lambda *a: [sys.executable, "-c", "raise SystemExit(9)"]):
            got = self.take()
        self.assertEqual((got["exit"], got["state"]), (1, "error"))

    def test_a_holder_that_never_answers(self):
        self.entry()
        with mock.patch.object(heavy, "_command", lambda *a: [sys.executable, "-c", "import time; time.sleep(300)"]), \
                mock.patch.object(heavy, "ANSWER_S", 0.5):
            got = self.take()
        self.assertEqual((got["exit"], got["state"]), (1, "error"))
        self.started[0].wait(20)                 # or it could take the lock later, for nobody

    def test_a_session_with_no_screen_is_blocked_and_holds_nothing(self):
        self.entry()
        real = heavy._command

        def away(home, order):
            code = ("import sys; sys.path.insert(0, sys.argv[1]); from commands import desktop, heavy; "
                    "desktop.seen = lambda platform: desktop.Seen('not here', ''); sys.exit(heavy.main(sys.argv[2:]))")
            return [sys.executable, "-B", "-c", code, str(Path(heavy.__file__).resolve().parents[1]), *real(home, order)[3:]]
        with mock.patch.object(heavy, "_command", away):
            got = self.take("H01", "--screen")
            self.assertEqual((got["exit"], got["state"], got["why"]), (1, "blocked", "not here"))
            self.until(self.free)
            self.assertIsNone(self.record())
            self.assertEqual(self.call("release")["state"], "not held")
            self.assertEqual(self.take("H02")["state"], "held")


    def test_the_answer_of_an_earlier_take_is_not_the_answer_of_this_one(self):
        self.entry()
        State(self.home).write(heavy.record_of(heavy.key_of(MAIN)), {
            "schema": 1, "take": "earlier", "cell": "H00", "screen": True, "state": "void", "why": "earlier", "over": True,
            "holder": M.Process.me(PLATFORM).to_dict()})
        self.assertEqual(self.take()["state"], "held")
        self.assertEqual(self.record()["cell"], "H01")


class HoldTests(HeavyCase):
    """The holder in this process, with the screen and the clock of the test."""

    def hold(self, looks, *, screen=True, session=None, limit_s=1000, each=None):
        looks, self.now, self.asked = iter(looks), 0.0, 0
        said = []

        def look():
            self.asked += 1
            return next(looks)

        def sleep(s):
            self.now += s
            if each is not None:
                each()

        order = heavy.Order(heavy.key_of(MAIN), "take-1", "H01", limit_s, screen, session or M.Process.me(PLATFORM), NATIVE, "host")
        holder = heavy.Holding(self.home, order, look=look, sleep=sleep, monotonic=lambda: self.now)
        real = holder._say
        holder._say = lambda *a, **k: (said.append((a[0], self.free())), real(*a, **k))
        self.assertEqual(holder.run(), 0)
        self.assertTrue(self.free())
        self.said = said
        return self.record()

    def release_after(self, n):
        calls = []

        def each():
            calls.append(1)
            if len(calls) == n:
                State(self.home).write_text(heavy.request_of(heavy.key_of(MAIN)), "take-1")
        return each

    def test_a_screen_that_stays(self):
        got = self.hold([HERE] * 9, each=self.release_after(3))
        self.assertEqual((got["state"], got["over"], self.asked), ("free", True, 4))

    def test_a_lost_screen_voids_it_and_keeps_the_lock(self):
        got = self.hold([HERE, GONE, *[GONE] * 9], each=self.release_after(4))
        self.assertEqual((got["state"], got["why"]), ("void", GONE.why))
        self.assertEqual(self.said, [("held", False), ("void", False), ("void", False)])

    def test_a_screen_that_came_back_stays_void(self):
        self.assertEqual(self.hold([HERE, GONE, *[HERE] * 9], each=self.release_after(4))["state"], "void")

    def test_a_switch_between_two_looks_voids_it(self):
        back = Seen(None, "12-11")
        got = self.hold([HERE, HERE, *[back] * 9], each=self.release_after(4))
        self.assertEqual(got["state"], "void")
        self.assertIn("came back", got["why"])

    def test_a_screen_lost_just_before_the_release(self):
        self.assertEqual(self.hold([HERE, HERE, GONE], each=self.release_after(2))["state"], "void")

    def test_no_screen_at_the_start_holds_nothing(self):
        got = self.hold([GONE])
        self.assertEqual((got["state"], got["over"], got["why"]), ("blocked", True, GONE.why))

    def test_a_cell_with_no_screen_never_looks(self):
        self.assertEqual(self.hold([], screen=False, each=self.release_after(2))["state"], "free")
        self.assertEqual(self.asked, 0)

    def test_a_lock_that_ends_under_a_hold_voids_it_for_good(self):
        for answers in ([True, False, False, False], [True, True, True, False], [True, False, True, True]):
            State(self.home).remove(heavy.request_of(heavy.key_of(MAIN)))
            asked = iter(answers)
            with mock.patch.object(MachineLock, "held", lambda lock: next(asked)):
                got = self.hold([], screen=False, each=self.release_after(4))
            self.assertEqual((got["state"], got["over"]), ("void", True), answers)
            self.assertIn("lock", got["why"])

    def test_a_request_for_another_hold_is_not_for_this_one(self):
        State(self.home).write_text(heavy.request_of(heavy.key_of(MAIN)), "take-0")
        got = self.hold([HERE] * 99, limit_s=20)
        self.assertEqual((got["state"], self.now), ("void", 20.0))

    def test_the_limit(self):
        got = self.hold([HERE] * 99, limit_s=30)
        self.assertEqual((got["state"], got["over"], self.now), ("void", True, 30.0))
        self.assertIn("limit", got["why"])

    def test_the_end_of_the_session(self):
        session = self.other()

        def each():
            if self.now == 12:
                self.others[0].kill()
                self.others[0].wait(20)
        self.assertIsNone(self.hold([HERE] * 99, session=session, each=each))
        self.assertEqual(self.now, 15.0)

    def test_a_session_that_cannot_be_read_is_not_proved_ended(self):
        with mock.patch.object(M.Process, "alive", side_effect=OSError("denied")):
            got = self.hold([HERE] * 99, each=self.release_after(12))
        self.assertEqual(got["state"], "free")


class EndTests(HeavyCase):
    def test_the_hold_ends_with_the_process_of_its_session(self):
        session = self.other()
        self.entry(process=False)
        entry = self.sessions._entries()[0]
        self.sessions._put(replace(entry, process=session))
        self.assertEqual(self.take()["state"], "held")
        self.others[0].kill()
        self.others[0].wait(20)
        self.until(self.free)
        self.assertEqual(self.call("check")["state"], "not held")
        self.assertEqual(self.call("release")["state"], "not held")
        self.assertIsNone(self.record())         # nobody has that token again

    def test_a_killed_holder_is_no_hold(self):
        self.entry()
        for what in ("check", "release"):
            self.assertEqual(self.take()["state"], "held")
            self.assertTrue(M.end(self.holder(), NATIVE))
            self.until(self.free)
            got = self.call(what)
            self.assertEqual((got["exit"], got["state"]), (1, "not held"), what)
        self.assertEqual(self.take()["state"], "held")

    def test_a_record_of_another_boot_is_no_hold(self):
        self.entry()
        key = heavy.key_of(MAIN)
        State(self.home).write(heavy.record_of(key), {
            "schema": 1, "take": "t", "cell": "H01", "screen": False, "state": "held", "why": "", "over": False,
            "holder": {**M.Process.me(PLATFORM).to_dict(), "boot": "another"}})
        self.assertEqual(self.call("check")["state"], "not held")
        self.assertEqual(self.call("release")["state"], "not held")

    def test_a_blocked_record_that_no_take_read_is_no_hold(self):
        State(self.home).write(heavy.record_of(heavy.key_of(MAIN)), {
            "schema": 1, "take": "t", "cell": "H01", "screen": True, "state": "blocked", "why": "not here", "over": True,
            "holder": {**M.Process.me(PLATFORM).to_dict(), "boot": "another"}})
        for what in ("check", "release", "release"):
            got = self.call(what)
            self.assertEqual((got["exit"], got["state"]), (1, "not held"), what)

    def test_a_record_that_cannot_be_read_is_no_hold(self):
        path = State(self.home).path(heavy.record_of(heavy.key_of(MAIN)))
        path.parent.mkdir(parents=True)
        for text in ("{", "[]", "{}", '{"state": "free"}'):
            path.write_text(text, encoding="utf-8")
            self.assertEqual(self.call("release")["state"], "not held", text)

    def stalled(self):
        """A holder that reads no request in time."""
        return (mock.patch.object(heavy, "ANSWER_S", 0.3), mock.patch.object(heavy, "request_of", lambda key: "heavy/nobody"))

    def test_a_holder_that_stalls_is_ended_and_never_answers_the_next_take(self):
        self.entry()
        self.take()
        first, (short, deaf) = self.holder(), self.stalled()
        with short, deaf:
            got = self.call("release")
        self.assertEqual((got["exit"], got["state"], got["cell"]), (1, "not held", "H01"))
        self.assertIn("ended", got["why"])
        self.assertFalse(first.alive(NATIVE))
        self.assertTrue(self.free())
        self.assertEqual(self.take()["state"], "held")
        self.assertNotEqual(self.holder(), first)
        self.assertEqual(self.call("release")["state"], "free")

    def test_a_holder_that_will_not_end_is_an_error(self):
        self.entry()
        self.take()
        short, deaf = self.stalled()
        with short, deaf, mock.patch.object(heavy, "end_process", lambda *a: False):
            got = self.call("release")
            self.assertEqual((got["exit"], got["state"]), (1, "error"))
            # Or it would answer this request in the middle of a later cell.
            self.assertIsNone(State(self.home).read_text("heavy/nobody"))

    def test_a_hold_past_its_limit_says_so_at_the_release(self):
        self.entry()
        self.owner_writes("constants.json", json.dumps({**full_constants(), "supervisor_restart_past_declared_s": 5}), "short")
        self.take(duration="1")
        self.until(self.free)
        got = self.call("release")
        self.assertEqual((got["exit"], got["state"]), (1, "void"))
        self.assertIn("limit", got["why"])

    def test_a_release_needs_no_ledger(self):
        self.entry()
        self.take()
        (self.home / "ledger" / ".git").rename(self.home / "ledger" / "gone")
        self.assertEqual(self.call("check")["state"], "held")
        self.assertEqual(self.call("release")["state"], "free")


class WordsTests(unittest.TestCase):
    def test_the_brief_of_a_closing_child_names_the_command_and_the_section_that_exists(self):
        from gates import review
        for text in ("commands/heavy.py take --cell <id> --duration <s>", "--screen", '"A heavy cell, and the screen"'):
            self.assertIn(text, " ".join(review._CLOSING.split()))
        root = Path(heavy.__file__).resolve().parents[1]
        self.assertIn("\n## A heavy cell, and the screen\n", (root / "ITEM.md").read_text(encoding="utf-8"))
        self.assertIn("`nonce`", (root / "SKILL.md").read_text(encoding="utf-8"))


class TokenSecretTests(HeavyCase):
    def test_the_token_is_nowhere_while_the_hold_stands(self):
        self.entry()
        self.take()
        self.assertEqual(M.holders(MAIN, NATIVE), [])
        own = {self.home / "session.json", self.home / "supervisor" / "main-token"}
        for path in self.home.rglob("*"):
            if path.is_file() and path not in own and "ledger" not in path.parts and path.name not in ("machine.lock", "loop.lock"):
                self.assertNotIn(MAIN.encode(), path.read_bytes(), path.name)


if __name__ == "__main__":
    unittest.main()
