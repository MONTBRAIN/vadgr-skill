"""The owner's ceiling, freeze and mode: the records, `/vadgr level` on a host and the owner's
own command."""

import contextlib
import io
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from tests.control_support import ControlCase
from tests.support import git
from tests.test_commands_stop import HostCase

from commands import host, level
from gates import mode as M
from ledger.control import CEILING, MODE, ceiling_of, mode_of
from owner import level as owner_level

NOW = datetime(2026, 12, 5, 9, 30, 15, tzinfo=timezone.utc)


def text(obj) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj)


class RecordTests(unittest.TestCase):
    def test_an_absent_ceiling_is_L4_and_not_frozen(self):
        got = ceiling_of(None)
        self.assertEqual((got.level, got.frozen, got.why), ("L4", False, ""))

    def test_every_level_of_the_ladder(self):
        for n in range(5):
            for frozen in (False, True):
                got = ceiling_of(text({"schema": 1, "ceiling": f"L{n}", "frozen": frozen}))
                self.assertEqual((got.level, got.frozen, got.why), (f"L{n}", frozen, ""))

    def test_a_ceiling_that_cannot_be_read_is_L0_and_frozen(self):
        good = {"schema": 1, "ceiling": "L3", "frozen": False}
        for bad in ("{", "[]", "null", {}, dict(good, ceiling="L5"), dict(good, ceiling="l3"), dict(good, ceiling=3),
                    dict(good, schema=2), dict(good, schema=True), dict(good, frozen="no"), dict(good, frozen=0),
                    dict(good, extra=1), {"schema": 1, "ceiling": "L3"}):
            got = ceiling_of(text(bad))
            self.assertEqual((got.level, got.frozen), ("L0", True), bad)
            self.assertIn("cannot be read", got.why)

    def test_an_absent_mode_is_the_schedule(self):
        got = mode_of(None)
        self.assertEqual((got.mode, got.since, got.why), ("schedule", None, ""))

    def test_every_mode(self):
        for mode in ("A", "B", "schedule"):
            got = mode_of(text({"schema": 1, "mode": mode, "since": "2026-12-05T09:30:15Z"}))
            self.assertEqual((got.mode, got.since, got.why), (mode, "2026-12-05T09:30:15Z", ""))

    def test_a_mode_that_cannot_be_read_is_A(self):
        good = {"schema": 1, "mode": "B", "since": "2026-12-05T09:30:15Z"}
        for bad in ("{", "[]", "null", {}, dict(good, mode="b"), dict(good, mode="C"), dict(good, mode=None),
                    dict(good, schema=2), dict(good, schema=True), dict(good, since="2026-12-05"),
                    dict(good, since="2026-12-05T09:30:15"), dict(good, since="2026-13-05T09:30:15Z"),
                    dict(good, since=1), dict(good, extra=1), {"schema": 1, "mode": "B"}):
            got = mode_of(text(bad))
            self.assertEqual((got.mode, got.since), ("A", None), bad)
            self.assertIn("cannot be read", got.why)


class HostLevelTests(HostCase):
    def setUp(self):
        super().setUp()
        found = M.Now([], M.Facts((), {}), {"9.3": "A"}, 0, M.Iteration(9, 3, {"vadgr": ("9.9.0",)}))
        patch = mock.patch.object(level, "current", lambda home, view, api, now: found)
        patch.start()
        self.addCleanup(patch.stop)

    def show(self) -> tuple[int, list[str]]:
        return self.run_it(level)

    def test_with_no_record_it_shows_the_defaults_and_writes_nothing(self):
        code, out = self.show()
        self.assertEqual(code, 0)
        self.assertEqual(out, ["ceiling L4", "mode schedule", "A iterations 0 of 5", "iteration 9.3 A", "brake -"])
        self.assertEqual(self.recorded("level-requested"), [])

    def test_it_shows_the_whole_brake(self):
        from oracle.brake import Brake
        with mock.patch.object(level, "newest", lambda records: Brake("on", "2027-01-01T00:00:00Z", "2027-01-08T00:00:00Z",
                                                                     ("vadgr 0.6.2", "vadgr 0.7.8"))):
            out = self.show()[1]
        self.assertEqual(out[-1], "brake on, tripped at 2027-01-01T00:00:00Z, lifts after 2027-01-08T00:00:00Z, minors vadgr 0.6.2, vadgr 0.7.8")
        with mock.patch.object(level, "newest", lambda records: Brake("off", None, None, ())):
            self.assertEqual(self.show()[1][-1], "brake off")

    def test_it_shows_what_the_owner_recorded(self):
        self.owner_writes(CEILING, text({"schema": 1, "ceiling": "L2", "frozen": True}), "ceiling")
        self.owner_writes(MODE, text({"schema": 1, "mode": "B", "since": "2026-12-05T09:30:15Z"}), "mode")
        self.assertEqual(self.show()[1][:2], ["ceiling L2 frozen", "mode B since 2026-12-05"])

    def test_records_that_cannot_be_read_show_the_strict_values(self):
        self.owner_writes(CEILING, "{", "broken")
        self.owner_writes(MODE, "{", "broken")
        self.assertEqual(self.show()[1][:2], ["ceiling L0 frozen, unreadable", "mode A, unreadable"])

    def test_no_line_is_wider_than_a_phone(self):
        self.owner_writes(CEILING, "{", "broken")
        self.owner_writes(MODE, "{", "broken")
        self.assertTrue(all(len(line) <= 40 for line in self.show()[1]))

    def test_the_count_after_five_and_a_plan_that_ran_out(self):
        found = M.Now([], M.Facts((), {}), {}, 6, None)
        with mock.patch.object(level, "current", lambda home, view, api, now: found):
            self.assertEqual(self.show()[1][2:4], ["A iterations 6, alternating", "iteration -, the plan has run out"])

    def test_a_mode_that_cannot_be_computed_shows_dashes_and_is_7(self):
        def fails(home, view, api, now):
            raise M.Unjudged("no answer")
        with mock.patch.object(level, "current", fails):
            code, out = self.show()
        self.assertEqual((code, out[2:]), (7, ["A iterations -", "iteration -", "brake -"]))

    def test_an_unreachable_ledger_is_7(self):
        with mock.patch("commands.view.LedgerView.refresh", side_effect=level.LedgerUnreachable("down")):
            self.assertEqual(self.show()[0], 7)

    def test_each_request_is_recorded_and_names_the_owners_command(self):
        asked = (("ceiling", "L3"), ("mode", "B"), ("mode", "schedule"), ("freeze",), ("unfreeze",))
        for argv in asked:
            code, out = self.run_it(level, *argv)
            self.assertEqual(code, 0, argv)
            self.assertIn("  python owner/level.py --clone DOCUMENTS_CLONE " + " ".join(argv), out)
        # The helper's copy of the remote is fetched once, so it is read once, at the end.
        self.assertEqual(sorted(r["wants"] for r in self.on_remote("level-requested")), sorted(" ".join(a) for a in asked))

    def test_a_request_made_twice_is_recorded_twice(self):
        self.run_it(level, "freeze")
        self.run_it(level, "freeze")
        self.assertEqual(self.on_remote("level-requested"), [{"wants": "freeze"}] * 2)

    def test_a_wrong_request_is_refused_before_anything_is_written(self):
        for argv in (("ceiling",), ("ceiling", "L5"), ("ceiling", "l3"), ("mode",), ("mode", "C"), ("freeze", "L1"),
                     ("unfreeze", "x"), ("level",)):
            with self.assertRaises(SystemExit, msg=argv), contextlib.redirect_stderr(io.StringIO()):
                level.main([*argv, "--home", str(self.home)])
        self.assertEqual(self.recorded("level-requested"), [])

    def test_a_request_that_cannot_be_pushed_stays_local_and_is_7(self):
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_it(level, "freeze")
        self.assertEqual(code, 7)
        self.assertEqual(self.recorded("level-requested"), [{"wants": "freeze"}])
        self.assertIn("  python owner/level.py --clone DOCUMENTS_CLONE freeze", out)


class OwnerLevelTests(ControlCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(owner_level, "now", lambda: NOW)
        patch.start()
        self.addCleanup(patch.stop)

    def run_it(self, *argv, home=None) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("owner.control.host_homes", lambda: [home] if home else []):
            code = owner_level.main([*argv, "--clone", str(self.control)])
        return code, out.getvalue()

    def record(self, name: str):
        shown = git(self.remote, "show", f"control:{name}", check=False)
        return json.loads(shown.stdout) if shown.returncode == 0 else None

    def head(self) -> str:
        return git(self.remote, "rev-parse", "control").stdout.strip()

    def subject(self) -> str:
        return git(self.remote, "log", "-1", "--format=%s", "control").stdout.strip()

    def test_the_ceiling_is_written_and_the_freeze_kept(self):
        self.assertEqual(self.run_it("ceiling", "L2")[0], 0)
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L2", "frozen": False})
        self.assertEqual(self.subject(), "ceiling: L2")
        self.assertEqual(self.run_it("freeze")[0], 0)
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L2", "frozen": True})
        self.assertEqual(self.run_it("ceiling", "L3")[0], 0)
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L3", "frozen": True})
        self.assertEqual(self.run_it("unfreeze")[0], 0)
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L3", "frozen": False})
        self.assertIn("hosts.json", git(self.remote, "ls-tree", "-r", "--name-only", "control").stdout.split())

    def test_a_freeze_with_no_ceiling_keeps_the_default(self):
        self.run_it("freeze")
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L4", "frozen": True})

    def test_the_same_value_again_changes_nothing(self):
        for argv in (("ceiling", "L4"), ("unfreeze",), ("mode", "schedule")):
            head = self.head()
            code, out = self.run_it(*argv)
            self.assertEqual((code, self.head()), (0, head), argv)
            self.assertIn("already", out)
        self.run_it("mode", "B")
        head = self.head()
        self.assertEqual((self.run_it("mode", "B")[0], self.head()), (0, head))
        self.run_it("freeze")
        head = self.head()
        self.assertEqual((self.run_it("freeze")[0], self.head()), (0, head))

    def test_the_mode_is_written_with_its_time(self):
        for mode in ("B", "A", "schedule"):
            self.assertEqual(self.run_it("mode", mode)[0], 0)
            self.assertEqual(self.record(MODE), {"schema": 1, "mode": mode, "since": "2026-12-05T09:30:15Z"})
            self.assertEqual(self.subject(), f"mode: {mode}")

    def test_a_ceiling_that_cannot_be_read_stays_frozen_until_he_lifts_it(self):
        self.owner_writes(CEILING, "{", "broken")
        code, out = self.run_it("ceiling", "L0")
        self.assertEqual(code, 0)
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L0", "frozen": True})
        self.assertIn("frozen", out)

    def test_a_record_that_cannot_be_read_is_rewritten_even_to_its_strict_value(self):
        self.owner_writes(MODE, "{", "broken")
        self.owner_writes(CEILING, "{", "broken")
        self.assertEqual(self.run_it("mode", "A")[0], 0)
        self.assertEqual(self.record(MODE)["mode"], "A")
        self.assertEqual(self.run_it("freeze")[0], 0)
        self.assertEqual(self.record(CEILING), {"schema": 1, "ceiling": "L0", "frozen": True})

    def test_the_clone_has_no_default(self):
        # The skill repository holds no control branch, so his clone of the documents is named.
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch("owner.control.host_homes", lambda: []):
            owner_level.main(["freeze"])

    def test_it_never_runs_on_a_host(self):
        home = self.tmp / "vadgr"
        home.mkdir()
        (home / "host.json").write_text("{}")
        code, _ = self.run_it("freeze", home=home)
        self.assertEqual((code, self.record(CEILING)), (1, None))

    def test_a_wrong_request_is_refused(self):
        for argv in (("ceiling",), ("ceiling", "L5"), ("mode", "C"), ("freeze", "L2")):
            with self.assertRaises(SystemExit, msg=argv), contextlib.redirect_stderr(io.StringIO()):
                owner_level.main([*argv, "--clone", str(self.control)])

    def test_a_host_reads_what_he_wrote(self):
        self.run_it("ceiling", "L1")
        self.run_it("mode", "A")
        self.assertEqual(ceiling_of(git(self.remote, "show", f"control:{CEILING}").stdout).level, "L1")
        self.assertEqual(mode_of(git(self.remote, "show", f"control:{MODE}").stdout).mode, "A")


if __name__ == "__main__":
    unittest.main()
