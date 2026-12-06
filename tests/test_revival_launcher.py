import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from tests.test_supervisor_pairs import HOST, SkillCase

from commands.launch import ALREADY, STARTED
from commands.machine_lock import host_platform
from ledger.control import DEFAULT_CONSTANTS
from revival import launcher as R
from revival.launcher import Launcher
from supervisor import exits
from supervisor import machine as M
from supervisor.alive import Phase, Stamp
from supervisor.loop import Supervisor
from supervisor.pairs import Pairs
from supervisor.process import Config, write_config
from supervisor.sessions import Entry, Sessions
from supervisor.state import State

PLATFORM = host_platform()
LIMIT = 3


class LauncherCase(SkillCase):
    """The installed pair is `two`; `one` completed a tick before."""

    def setUp(self):
        super().setUp()
        self.clone.fetch()
        for commit in (self.one, self.two):
            self.store.build(commit)
        self.store.completed(self.one)
        self.store.install(self.two)
        self.state = State(self.home)
        self.boot, self.mono = M.boot_id(PLATFORM), 1000.0
        self.up, self.started, self.ended = STARTED, 0, []
        self.hung = False
        self.supervisor = None

    def tearDown(self):
        if self.supervisor is not None:
            self.supervisor.close()
        super().tearDown()

    def start(self, home):
        self.started += 1
        return self.up

    def end(self, process, platform):
        self.ended.append(process)
        self.dies()
        return True

    def fire(self, after=900.0, **kw) -> str:
        self.mono += after
        launcher = Launcher(self.home, PLATFORM, start=self.start, constants=DEFAULT_CONSTANTS, pin=kw.pop("pin", self.two),
                            monotonic=lambda: self.mono, log=lambda entry: self.logs.get(entry.id, ""))
        with mock.patch.object(R, "boot_id", lambda platform: self.boot), mock.patch.object(R, "end", self.end), \
                mock.patch.object(R, "hung", lambda home, platform, limit, monotonic: self.hung), \
                mock.patch.object(R, "strays", lambda home, platform: list(self.strays)):
            return launcher.fire()

    strays = ()
    logs: dict = {}

    # -- a supervisor that lives -----------------------------------------------

    def lives(self, phase=None, copy=None):
        if self.supervisor is None:
            self.supervisor = Supervisor(self.home, PLATFORM)
            self.assertTrue(self.supervisor.start())
        self.up = ALREADY
        if phase is not None:
            Stamp(self.state, self.supervisor.process, self.supervisor.nonce, copy or self.two).set(phase)

    def dies(self):
        if self.supervisor is not None:
            self.supervisor.close()
            self.supervisor = None
        self.up = STARTED

    def session(self, n, *, code=None, ticks=0, planned=False, copy=None, boot=None, reason="", over=True, role="main"):
        token = f"{n:032x}"
        Sessions(self.home, PLATFORM, "n" * 32, None)._add(
            Entry(role, token, boot or self.boot, "n" * 32, "t", id=str(n), copy=copy or self.two, over=over))
        if code is not None:
            exits.write(self.state, exits.ExitRecord(token, code, reason, planned, ticks, None))

    def proven(self, commit):
        self.state.write("proven", {"schema": 1, "copies": [commit]})

    def count(self) -> int:
        return R.read_attempts(self.home)["count"]

    def marker(self) -> dict | None:
        return R.read_marker(self.home)


class StartTests(LauncherCase):
    def test_it_starts_what_is_not_there(self):
        self.assertIn("started", self.fire())
        self.assertEqual((self.started, self.count(), self.marker()), (1, 0, None))

    def test_a_living_supervisor_is_left_alone(self):
        self.lives(Phase("running"))
        for _ in range(5):
            self.fire()
        self.assertEqual((self.ended, self.count(), self.marker(), self.started), ([], 0, None, 0))

    def test_every_wait_is_no_failure(self):
        for reason in ("HALT", "a backoff", "the model service does not answer"):
            self.lives(Phase("waiting", reason))
            for _ in range(5):
                self.fire()
        self.assertEqual((self.count(), self.ended), (0, []))

    def test_nothing_installed_starts_nothing(self):
        self.state.remove("pairs")
        self.fire()
        self.assertEqual(self.started, 0)

    def test_a_format_it_does_not_know_is_a_wait_and_a_marker(self):
        self.state.write("pairs", {"schema": 2, "installed": self.two})
        before = self.state.path("pairs").read_bytes()
        self.fire()
        self.assertEqual((self.started, self.state.path("pairs").read_bytes()), (0, before))
        self.assertIn("format", self.marker()["text"])

    def test_an_attempts_file_of_another_version_is_left_and_marked(self):
        path = self.home / "revival" / "attempts"
        path.parent.mkdir()
        path.write_text(json.dumps({"schema": 2, "count": 9}))
        self.fire()
        self.assertEqual(json.loads(path.read_text())["schema"], 2)
        self.assertIsNotNone(self.marker())
        self.assertEqual(self.started, 1)            # a host is never left down for that

    def test_a_torn_attempts_file_counts_from_nothing(self):
        path = self.home / "revival" / "attempts"
        path.parent.mkdir()
        path.write_text("{")
        self.fire()
        self.assertEqual((self.count(), self.started), (0, 1))


class NamedTests(LauncherCase):
    def test_a_named_process_that_does_not_live_is_nobody(self):
        self.state.write("holder", {**M.Process(2 ** 22 + 1, "1", self.boot).to_dict(), "mono": 1.0})
        self.fire()
        self.assertEqual(self.started, 1)


class FreeLockTests(LauncherCase):
    def test_a_lock_held_by_no_named_process_between_them_starts_it_anew(self):
        self.fire()
        self.up = ALREADY
        self.fire()
        self.up = STARTED
        self.fire()
        self.assertEqual(self.count(), 0)

    def test_a_copy_that_dies_before_it_can_hold_the_lock(self):
        self.fire()
        self.fire()
        self.assertEqual(self.count(), 1)
        self.fire()
        self.assertEqual(self.count(), 2)

    def test_a_reboot_between_two_firings_is_no_failure(self):
        for n in range(5):
            self.fire()
            self.boot = f"boot-{n}"
        self.assertEqual(self.count(), 0)

    def test_a_held_lock_between_them_starts_it_anew(self):
        self.fire()
        self.lives(Phase("running"))
        self.fire()
        self.dies()
        self.fire()
        self.assertEqual(self.count(), 0)

    def test_a_start_that_fails_is_a_free_lock_too(self):
        self.up = None
        for _ in range(2):
            self.fire()
        self.assertEqual(self.count(), 1)

    def test_another_installed_pair_starts_from_nothing(self):
        self.fire()
        self.fire()
        self.store.install(self.merge)
        self.store.build(self.merge)
        self.fire()
        self.assertEqual(self.count(), 0)


class SessionTests(LauncherCase):
    def test_a_session_that_ended_before_its_first_tick_counts_once(self):
        self.lives(Phase("waiting", "a backoff"))
        self.session(1)
        for _ in range(3):
            self.fire()
        self.assertEqual(self.count(), 1)
        self.session(2, code=7)
        self.fire()
        self.assertEqual(self.count(), 2)

    def test_what_is_never_a_failure(self):
        self.lives(Phase("waiting", "x"))
        for n, kw in enumerate(({"code": 0, "planned": True}, {"code": 3}, {"code": 4}, {"code": 5}, {"code": 8}, {"code": 9},
                                {"code": 10}, {"code": 1, "ticks": 1}, {"code": 1, "reason": "usage limit"},
                                {"copy": "c" * 40}, {"boot": "an earlier boot"}, {"over": False}, {"role": "child"}), 1):
            self.session(n, **kw)
            self.fire()
            self.assertEqual(self.count(), 0, kw)


    def test_a_usage_limit_told_only_in_the_session_log_is_no_failure(self):
        # Such a session ends with no exit record; only its log says why.
        self.logs = {str(n): "Claude usage limit reached. Your limit will reset at 5pm" for n in (1, 2, 3)}
        self.lives(Phase("waiting", "x"))
        for n in (1, 2, 3):
            self.session(n)
            self.fire()
        self.assertEqual(self.count(), 0)
        self.assertIsNone(self.marker())

    def test_nothing_counts_while_the_boot_id_cannot_be_read(self):
        # Every session would look as if it ended in another boot.
        self.lives(Phase("waiting", "x"))
        self.session(1, over=False)
        self.boot = None
        self.fire()
        self.assertEqual(self.count(), 0)

    def test_a_session_whose_log_cannot_be_read_still_counts(self):
        self.lives(Phase("waiting", "x"))
        self.session(1)
        self.fire()
        self.assertEqual(self.count(), 1)


class PhaseTests(LauncherCase):
    def test_ready_at_two_firings_with_no_session_between(self):
        self.lives(Phase("ready"))
        self.fire()
        self.assertEqual(self.count(), 0)
        self.fire()
        self.assertEqual(self.count(), 1)

    def test_ready_with_a_session_started_since(self):
        self.lives(Phase("ready"))
        self.fire()
        self.session(1, over=False)
        self.fire()
        self.assertEqual(self.count(), 0)

    def test_ready_of_another_supervisor(self):
        self.lives(Phase("ready"))
        self.fire()
        self.dies()
        self.lives(Phase("ready"))
        self.fire()
        self.assertEqual(self.count(), 0)

    def test_ready_of_a_proven_pair_is_not_counted(self):
        self.proven(self.two)
        self.lives(Phase("ready"))
        for _ in range(4):
            self.fire()
        self.assertEqual(self.count(), 0)

    def test_a_long_repair(self):
        self.lives(Phase("repairing", "the recovery"))
        self.fire()
        self.fire(3.5 * 3600)
        self.assertEqual(self.count(), 0)
        self.fire(1)
        self.assertEqual(self.count(), 1)
        for _ in range(5):
            self.fire()
        self.assertEqual(self.count(), 1)

    def test_two_repairs_with_work_between_are_not_one(self):
        self.lives(Phase("repairing", "the recovery"))
        self.fire(3 * 3600)
        self.lives(Phase("running"))
        self.fire()
        self.lives(Phase("repairing", "the recovery"))
        self.fire(3 * 3600)
        self.assertEqual(self.count(), 0)

    def test_a_long_repair_of_a_proven_pair_is_marked(self):
        self.proven(self.two)
        self.lives(Phase("repairing", "the recovery"))
        self.fire()
        self.fire(3.5 * 3600 + 1)
        self.assertEqual(self.count(), 0)
        self.assertIn("repair", self.marker()["text"])

    def test_a_stamp_of_another_process_says_nothing(self):
        self.lives()
        Stamp(self.state, M.Process(1, "1", self.boot), "f" * 32, self.two).set(Phase("ready"))
        for _ in range(3):
            self.fire()
        self.assertEqual(self.count(), 0)


class HungTests(LauncherCase):
    def test_a_hung_supervisor_is_ended_and_another_started(self):
        self.lives(Phase("running"))
        process, self.hung = self.supervisor.process, True
        self.fire()
        self.assertEqual((self.ended, self.started, self.count()), ([process], 1, 1))

    def test_of_a_proven_pair_it_is_not_counted(self):
        self.proven(self.two)
        self.lives(Phase("running"))
        self.hung = True
        self.fire()
        self.assertEqual((len(self.ended), self.started, self.count()), (1, 1, 0))

    def test_one_that_will_not_end_is_marked(self):
        self.lives(Phase("running"))
        self.hung = True
        with mock.patch.object(self, "end", lambda process, platform: False):
            self.fire()
        self.assertEqual(self.started, 0)
        self.assertIn("will not end", self.marker()["text"])

    def test_a_lock_held_by_no_named_process(self):
        self.up = ALREADY
        stray = M.Process(5, "5", self.boot)
        self.strays = (stray,)
        self.fire()
        self.fire(DEFAULT_CONSTANTS["supervisor_hang_limit_s"])
        self.assertEqual(self.ended, [])
        self.fire(1)
        self.assertEqual(self.ended, [stray])
        self.assertEqual(self.started, 4)

    def test_a_reboot_between_them_starts_it_anew(self):
        self.up = ALREADY
        self.strays = (M.Process(5, "5", self.boot),)
        self.fire()
        self.boot = "another"
        self.fire(5000)
        self.assertEqual(self.ended, [])

    def test_a_named_one_between_them_starts_it_anew(self):
        self.up = ALREADY
        self.strays = (M.Process(5, "5", self.boot),)
        self.fire()
        self.lives(Phase("running"))
        self.fire()
        self.dies()
        self.up = ALREADY
        self.fire(5000)
        self.assertEqual(self.ended, [])


class RestoreTests(LauncherCase):
    def fail(self, n=LIMIT + 1):
        for _ in range(n):
            self.fire()

    def test_at_the_limit_the_previous_pair_is_the_installed_one(self):
        self.fail()
        self.assertEqual(self.store.read(), Pairs(self.one, [self.one], self.two))
        self.assertEqual(self.started, LIMIT + 2)            # the failed pair once more, and the restored one
        self.assertEqual(self.marker()["kind"], "restored")
        self.assertIn(self.two[:8], self.marker()["text"])
        self.assertEqual(self.count(), 0)
        self.lives(Phase("running"), self.one)
        self.fire()
        self.assertEqual((self.count(), self.store.read().installed), (0, self.one))

    def test_a_supervisor_of_the_failed_pair_is_ended_first(self):
        self.lives(Phase("waiting", "x"))
        process = self.supervisor.process
        for n in range(1, LIMIT + 1):
            self.session(n)
        self.fire()
        self.assertEqual((self.ended, self.started, self.store.read().installed), ([process], 1, self.one))

    def test_one_that_will_not_end_restores_nothing(self):
        self.lives(Phase("waiting", "x"))
        for n in range(1, LIMIT + 1):
            self.session(n)
        with mock.patch.object(self, "end", lambda process, platform: False):
            self.fire()
        self.assertEqual((self.started, self.store.read().installed), (0, self.two))

    def test_never_away_from_a_proven_pair(self):
        self.proven(self.two)
        self.fail(LIMIT + 3)
        self.assertEqual(self.store.read().installed, self.two)
        self.assertEqual(self.started, LIMIT + 3)
        self.assertEqual(self.marker()["kind"], "failing")

    def test_with_no_previous_pair_it_goes_on_and_is_marked(self):
        self.store.write(Pairs(self.two, [], None))
        self.fail(LIMIT + 2)
        self.assertEqual((self.store.read().installed, self.started), (self.two, LIMIT + 2))
        self.assertEqual(self.marker()["kind"], "failing")

    def test_the_first_completed_tick_resets_the_count(self):
        self.fail(LIMIT)
        self.assertEqual(self.count(), LIMIT - 1)
        self.proven(self.two)
        self.lives(Phase("running"))
        self.fire()
        self.assertEqual(self.count(), 0)

    def test_the_marker_says_when_and_is_not_written_over_by_the_same_again(self):
        self.store.write(Pairs(self.two, [], None))
        self.fail(LIMIT + 1)
        first = {**self.marker(), "at": "2026-11-01T00:00:00Z"}
        R.RevivalState(self.home).write("marker", first)
        self.fire()
        self.assertEqual(self.marker(), first)
        self.assertRegex(first["at"], r"^\d{4}-\d\d-\d\dT")


class MarkerChoreTests(LauncherCase):
    def test_the_supervisor_records_it_raises_it_and_removes_it(self):
        R.mark(self.home, "restored", "from a to b")
        records, told = [], []
        chore = R.marker_chore(self.home, lambda kind, body: records.append((kind, body["kind"], body["text"])),
                               lambda condition, why: told.append((condition, why)))
        self.assertIsNone(chore())
        self.assertIsNone(chore())
        self.assertEqual((records, told), ([("launcher", "restored", "from a to b")], [("launcher-restored", "from a to b")]))
        self.assertIsNone(self.marker())

    def test_an_escalation_that_fails_keeps_it_and_records_it_once(self):
        R.mark(self.home, "restored", "from a to b")
        records = []

        def refuse(condition, why):
            raise OSError("offline")
        chore = R.marker_chore(self.home, lambda kind, body: records.append(kind), refuse)
        for _ in range(3):
            with self.assertRaises(OSError):
                chore()
        self.assertEqual((records, self.marker() is not None), (["launcher"], True))


class MainTests(LauncherCase):
    def test_main_reads_what_is_there_and_never_fails_a_firing(self):
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        write_config(self.home, Config(self.remote_url, "control", []))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(R, "supervise", self.start):
            self.assertEqual(R.main(["--home", str(self.home)]), 0)     # with no ledger clone at all
        self.assertEqual(self.started, 1)

    def test_a_home_that_is_not_there(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(R, "supervise", self.start):
            self.assertEqual(R.main(["--home", str(self.tmp / "none")]), 1)
        self.assertEqual(self.started, 0)
        self.assertFalse((self.tmp / "none").exists())

    def test_strays_are_supervisors_of_this_home_and_nothing_else(self):
        rows = {"process.py": [11, 13, os.getpid()], str(self.home): [11, 12, os.getpid()]}
        with mock.patch.object(R, "holders", lambda text, platform: rows.get(text, [])), \
                mock.patch.object(R, "started", lambda pid, platform: f"s{pid}"):
            self.assertEqual([p.pid for p in R.strays(self.home, PLATFORM)], [11])
        with mock.patch.object(R, "holders", lambda text, platform: None):
            self.assertEqual(R.strays(self.home, PLATFORM), [])


if __name__ == "__main__":
    unittest.main()
