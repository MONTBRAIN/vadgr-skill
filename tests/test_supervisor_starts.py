import itertools
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import support  # noqa: F401  puts the skill on the path

from supervisor import exits as X
from supervisor.exits import ExitRecord
from supervisor.sessions import Entry
from supervisor.starts import Backoff, Ending, Starts, judge
from supervisor.state import State

TOKEN = "a" * 32
ENTRY = Entry("main", TOKEN, "boot-1", "n", "2026-11-30T00:00:00Z", id="x")


def record(code=1, **changes) -> ExitRecord:
    return ExitRecord(**{**dict(token=TOKEN, code=code, reason="r", planned=False, ticks=0, reset_at=None), **changes})


class ExitTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-exits-"))
        self.state = State(self.home)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_round_trip(self):
        r = record(10, reset_at="2026-11-30T13:00:00Z", ticks=4, planned=True)
        X.write(self.state, r)
        self.assertEqual(X.read(self.state, TOKEN), r)
        self.assertTrue((self.home / "supervisor" / "exits" / TOKEN).is_file())

    def test_none_for_no_record_or_another_token(self):
        self.assertIsNone(X.read(self.state, TOKEN))
        X.write(self.state, record(token="b" * 32))
        self.assertIsNone(X.read(self.state, TOKEN))

    def test_an_unreadable_record_is_none(self):
        folder = self.home / "supervisor" / "exits"
        folder.mkdir(parents=True)
        good = {"token": TOKEN, "code": 0, "reason": "", "planned": True, "ticks": 0, "reset_at": None, "schema": 1}
        import json
        bad = [{}, dict(good, code="0"), dict(good, code=True), dict(good, planned=1), dict(good, ticks=-1),
               dict(good, token="b" * 32), dict(good, reset_at=5), dict(good, schema=2)]
        for obj in bad:
            (folder / TOKEN).write_text(json.dumps(obj), encoding="utf-8")
            self.assertIsNone(X.read(self.state, TOKEN), obj)
        for text in ("", "{", "[]"):
            (folder / TOKEN).write_text(text, encoding="utf-8")
            self.assertIsNone(X.read(self.state, TOKEN), text)
        (folder / TOKEN).write_text(json.dumps(good), encoding="utf-8")
        self.assertIsNotNone(X.read(self.state, TOKEN))

    def test_a_token_that_is_not_a_token_is_refused(self):
        for token in ("", "../x", "A" * 32, "a" * 31, "g" * 32):
            with self.assertRaises(ValueError, msg=token):
                X.write(self.state, record(token=token))
            self.assertIsNone(X.read(self.state, token))

    def test_a_file_whose_name_is_no_token_is_never_read(self):
        name = "A" * 32
        self.state.write(f"exits/{name}", {"schema": 1, "token": name, "code": 3, "reason": "", "planned": True,
                                           "ticks": 0, "reset_at": None})
        self.assertIsNone(X.read(self.state, name))

    def test_prune_keeps_what_the_book_still_names(self):
        for c in "abc":
            X.write(self.state, record(token=c * 32))
        X.prune(self.state, keep={"a" * 32, "c" * 32})
        self.assertEqual(sorted(p.name for p in (self.home / "supervisor" / "exits").iterdir()), ["a" * 32, "c" * 32])
        X.prune(State(self.home / "none"), keep=set())


class JudgeTests(unittest.TestCase):
    def kind(self, rec, *, boot="boot-1", proven=False, preflight_passed=True, log="") -> str:
        return judge(ENTRY, rec, boot=boot, proven=proven, preflight_passed=preflight_passed, log=log).kind

    def test_no_record_before_a_tick_is_a_failed_start(self):
        self.assertEqual(self.kind(None), "failed")

    def test_each_code(self):
        want = {0: "failed", 1: "failed", 2: "failed", 6: "failed", 7: "failed", 3: "excluded", 4: "excluded",
                5: "excluded", 8: "excluded", 9: "excluded", 10: "excluded", 99: "failed"}
        for code, kind in want.items():
            self.assertEqual(self.kind(record(code)), kind, code)

    def test_a_planned_exit_is_planned_whatever_its_code_or_ticks(self):
        for code, ticks, proven in itertools.product((0, 1, 7), (0, 3), (True, False)):
            self.assertEqual(self.kind(record(code, planned=True, ticks=ticks), proven=proven), "planned")

    def test_a_reboot_is_never_a_failure(self):
        for rec in (None, record(1), record(7)):
            self.assertEqual(self.kind(rec, boot="boot-2"), "excluded")

    def test_an_unreadable_boot_is_no_reboot(self):
        self.assertEqual(self.kind(None, boot=None), "failed")

    def test_after_a_completed_tick_it_comes_from_the_world(self):
        self.assertEqual(self.kind(record(1, ticks=1)), "later")
        self.assertEqual(self.kind(record(7, ticks=9)), "later")

    def test_while_the_ticks_of_a_canary_count_a_tick_excuses_no_crash(self):
        for rec, want in ((record(1, ticks=3), "failed"), (record(7, ticks=3), "later"), (record(7), "failed"), (None, "failed"),
                          (record(3, ticks=3), "excluded"), (record(1, ticks=3, planned=True), "planned"), (record(1, ticks=3, reason="usage limit"), "excluded")):
            got = judge(ENTRY, rec, boot="boot-1", proven=False, preflight_passed=True, log="", counting=True)
            self.assertEqual(got.kind, want, rec)
        self.assertIn("while its ticks count", judge(ENTRY, None, boot="boot-1", proven=False, preflight_passed=True, log="", counting=True).why)

    def test_a_proven_copy_is_never_failed(self):
        for rec in (None, record(1), record(7)):
            self.assertEqual(self.kind(rec, proven=True), "later")

    def test_code_7_counts_only_when_the_preflight_reached_the_ledger(self):
        self.assertEqual(self.kind(record(7)), "failed")
        self.assertEqual(self.kind(record(7), preflight_passed=False), "excluded")

    def test_no_preflight_no_failure(self):
        self.assertEqual(self.kind(None, preflight_passed=False), "excluded")
        self.assertEqual(self.kind(record(1), preflight_passed=False), "excluded")

    def test_a_usage_limit_is_the_subscriptions_and_not_the_skills(self):
        for text in ("usage limit reached", "You have hit your Usage Limit", "5-hour limit reached"):
            self.assertEqual(self.kind(record(1, reason=text)), "excluded", text)
            self.assertEqual(self.kind(None, log="...\n" + text + "\n..."), "excluded", text)
        for text in ("limit of the test", "the usage of a tool", ""):
            self.assertEqual(self.kind(record(1, reason=text)), "failed", text)

    def test_the_reason_says_which_rule(self):
        self.assertIn("boot", judge(ENTRY, None, boot="boot-2", proven=False, preflight_passed=True, log="").why)
        self.assertIn("no exit record", judge(ENTRY, None, boot="boot-1", proven=False, preflight_passed=True, log="").why)

    def test_a_record_of_another_token_is_no_record(self):
        self.assertEqual(self.kind(record(3, token="b" * 32)), "failed")


class StartsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-starts-"))
        self.state = State(self.home)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_starts_survive_a_restart(self):
        s = Starts(self.state, "copy-a")
        self.assertEqual((s.failed, s.proven), (0, False))
        self.assertEqual(s.count(Ending("failed", "x")), 1)
        self.assertEqual(s.count(Ending("failed", "x")), 2)
        again = Starts(State(self.home), "copy-a")
        self.assertEqual((again.failed, again.proven), (2, False))

    def test_only_a_failed_start_counts(self):
        s = Starts(self.state, "copy-a")
        s.count(Ending("failed", "x"))
        for kind in ("planned", "excluded", "later"):
            self.assertEqual(s.count(Ending(kind, "x")), 1, kind)

    def test_a_completed_tick_proves_and_clears(self):
        s = Starts(self.state, "copy-a")
        s.count(Ending("failed", "x"))
        s.completed_tick()
        self.assertEqual((s.failed, s.proven), (0, True))
        again = Starts(State(self.home), "copy-a")
        self.assertEqual((again.failed, again.proven), (0, True))

    def test_while_the_ticks_of_a_canary_count_a_tick_clears_and_proves_nothing(self):
        counts = [True]
        s = Starts(self.state, "copy-a", lambda: counts[0])
        s.count(Ending("failed", "x"))
        s.completed_tick()
        self.assertEqual((s.failed, s.proven), (0, False))
        counts[0] = False
        s.completed_tick()
        counts[0] = True
        s.completed_tick()
        self.assertTrue(s.proven)                             # one that was proven stays so

    def test_each_copy_has_its_own(self):
        a = Starts(self.state, "copy-a")
        a.completed_tick()
        b = Starts(self.state, "copy-b")
        self.assertEqual((b.failed, b.proven), (0, False))
        b.count(Ending("failed", "x"))
        self.assertTrue(Starts(self.state, "copy-a").proven)
        self.assertEqual(Starts(self.state, "copy-b").failed, 1)
        Starts(self.state, "copy-c").count(Ending("failed", "x"))
        self.assertEqual(Starts(self.state, "copy-b").failed, 1)
        b.completed_tick()
        self.assertTrue(Starts(self.state, "copy-a").proven)
        self.assertTrue(Starts(self.state, "copy-b").proven)
        self.assertEqual((b.failed, Starts(self.state, "copy-c").failed), (0, 1))

    def test_an_unreadable_file_proves_nothing_and_counts_from_zero(self):
        Starts(self.state, "copy-a").completed_tick()
        for name in ("proven", "failed-starts"):
            (self.home / "supervisor" / name).write_text("{", encoding="utf-8")
        s = Starts(self.state, "copy-a")
        self.assertEqual((s.failed, s.proven), (0, False))

    def test_a_tick_that_is_already_proven_writes_nothing(self):
        s = Starts(self.state, "copy-a")
        s.completed_tick()
        path = self.home / "supervisor" / "proven"
        before = path.stat().st_mtime_ns
        s.completed_tick()
        self.assertEqual(path.stat().st_mtime_ns, before)


class BackoffTests(unittest.TestCase):
    def test_backoff(self):
        b = Backoff(60, 3600)
        self.assertEqual([b.next() for _ in range(8)], [60, 120, 240, 480, 960, 1920, 3600, 3600])
        b.reset()
        self.assertEqual(b.next(), 60)

    def test_new_limits_keep_the_step_and_hold_at_once(self):
        b = Backoff(60, 3600)
        self.assertEqual([b.next(), b.next()], [60, 120])
        b.first_s, b.last_s = 300, 1000
        self.assertEqual([b.next() for _ in range(3)], [300, 600, 1000])
        b.last_s = 500
        self.assertEqual(b.next(), 500)
        b.reset()
        self.assertEqual(b.next(), 300)


if __name__ == "__main__":
    unittest.main()
