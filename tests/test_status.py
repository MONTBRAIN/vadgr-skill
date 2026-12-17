import contextlib
import io
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.control_support import VERSION_ONE, ControlCase, host, host_map

from commands import status as S
from commands.view import Halt, LedgerView
from commands.views import named_thing
from ledger.control import DEFAULT_CONSTANTS
from ledger.records import Lease, Record
from ledger.store import LedgerUnreachable

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


def record(host_id: str, kind: str, age_s: int, body: dict | None = None, at: str | None = None) -> Record:
    at = at or (NOW - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return Record(id=f"{host_id}-{kind}-{age_s}", host=host_id, kind=kind, at=at, body=body or {})


class FakeView:
    def __init__(self, hosts=VERSION_ONE, halt=None, records=None, holder="vadgr-win-01", texts=None, problems=()):
        self.problems = list(problems)
        self._hosts, self._halt, self._records, self._texts = hosts, halt, records or {}, texts or {}
        self._lease = Lease(holder, 4, 2, 900) if holder else None

    def halted(self):
        return self._halt

    def lease(self):
        return self._lease

    def host_map(self):
        return self._hosts

    def records(self, host_id):
        return self._records.get(host_id, [])

    def all_records(self):
        return [r for rows in self._records.values() for r in rows]

    def fetched_at(self):
        return NOW

    def expiry_lead_s(self):
        return 60 * 86400

    def now(self):
        return NOW

    def constants(self):
        return DEFAULT_CONSTANTS

    def control_text(self, path):
        return self._texts.get(path)

    def control_problems(self):
        return self.problems

    def all_records(self):
        return [r for rows in self._records.values() for r in rows]


def lines(view, **kwargs) -> list[str]:
    return S.render(S.gather(view), **kwargs)


class BrakeShownTests(unittest.TestCase):
    def test_the_newest_brake_record_is_shown_short_within_forty_columns(self):
        from ledger.records import Record
        on = Record("a", "vadgr-win-01", "brake", "", {"state": "on", "tripped_at": "2027-01-01T00:00:00Z",
                                                        "lifts_after": "2027-01-08T00:00:00Z", "minors": ["0.7.8"], "lease": [2, 1]})
        off = Record("b", "vadgr-win-01", "brake", "", {"state": "off", "tripped_at": None, "lifts_after": None, "minors": [],
                                                         "lease": [1, 9]})
        out = lines(FakeView(records={"vadgr-win-01": [on, off]}))
        self.assertIn("ceiling L4, brake on", out)
        texts = {"authority/ceiling.json": "{"}
        out = lines(FakeView(records={"vadgr-win-01": [off]}, texts=texts))
        self.assertIn("ceiling L0 frozen, unreadable, brake off", out)
        self.assertTrue(all(len(line) <= 40 for line in out if line.startswith("ceiling")))


class ToldTests(unittest.TestCase):
    def told(self, host_id, condition, age_s, why="the store refuses", **more):
        return record(host_id, "escalation", age_s, {"condition": condition, "why": why, **more})

    def line(self, records):
        return next((line for line in lines(FakeView(records=records)) if line.startswith("reports")), None)

    def test_what_lasts_has_a_line_until_it_ends(self):
        rows = [self.told("vadgr-win-01", "snapshots", 3 * 86400, state="set")]
        self.assertEqual(self.line({"vadgr-win-01": rows}), "reports: 1, win-01 snapshots 3d")
        rows.append(self.told("vadgr-win-01", "snapshots", 60, "", state="cleared"))
        self.assertIsNone(self.line({"vadgr-win-01": rows}))

    def test_the_line_names_the_one_that_lasts_longest_or_else_the_newest(self):
        records = {"vadgr-win-01": [self.told("vadgr-win-01", "canary-bad", 70000), self.told("vadgr-win-01", "canary-late", 60)]}
        self.assertEqual(self.line(records), "reports: 2, win-01 canary-late 1m")
        records["vadgr-macos-01"] = [self.told("vadgr-macos-01", "control", 7200, state="set"), self.told("vadgr-macos-01", "lease", 3600, state="set")]
        self.assertEqual(self.line(records), "reports: 4, macos-01 control 2h")

    def test_a_full_screen_keeps_every_line_of_the_end(self):
        records = {"vadgr-win-01": [record("vadgr-win-01", "stop", 60, {"stop": "owner", "state": "set", "reason": "x"}),
                                    record("vadgr-win-01", "spend", 60, {"day": "2026-11-30", "usd": 1.0, "ceiling": 50.0}),
                                    self.told("vadgr-win-01", "a-condition-with-a-very-long-name-of-its-own", 60, state="set")]}
        out = lines(FakeView(records=records, halt=Halt("The Owner", "a test"), problems=[f"file-{n}: bad" for n in range(6)]))
        self.assertTrue(len(out) <= 15 and all(len(line) <= 40 for line in out), out)
        for start in ("HALT", "STOPPED", "NEEDS YOU: 6", "file-0", "+2 more", "reports: 1, win-01 a-cond", "ceiling", "spend", "lessons"):
            self.assertTrue(any(line.startswith(start) for line in out), (start, out))

    def test_a_retired_host_shows_none(self):
        gone = record("vadgr-win-01", "retirement", 5, {"host": "vadgr-macos-01", "reason": "x", "by": "owner"})
        view = FakeView(records={"vadgr-win-01": [gone], "vadgr-macos-01": [
            self.told("vadgr-macos-01", "snapshots", 60, state="set"),
            record("vadgr-macos-01", "session-end", 60, {"kind": "failed", "why": "w", "code": 7, "reason": "", "ticks": 0})]})
        self.assertFalse([line for line in lines(view) if line.startswith("reports")])
        self.assertNotIn("last end", " ".join(named_thing(view, S.gather(view), "macos-01").lines))

    def test_a_retired_host_shows_no_stop_and_no_date(self):
        # Nobody can end one of a retired host.
        gone = record("vadgr-win-01", "retirement", 5, {"host": "vadgr-macos-01", "reason": "x", "by": "owner"})
        view = FakeView(records={"vadgr-win-01": [gone], "vadgr-macos-01": [
            record("vadgr-macos-01", "stop", 60, {"stop": "usage-limit", "state": "set", "until": None, "reason": "limit hit"}),
            record("vadgr-macos-01", "stop", 61, {"stop": "cannot-start", "state": "set", "until": None, "reason": "no start"}),
            record("vadgr-macos-01", "expiry", 62, {"dates": {"agent-login": "2026-12-01T00:00:00Z"}})]})
        out = " ".join(lines(view))
        for word in ("LIMIT", "NO START", "agent-login"):
            self.assertNotIn(word, out)

    def test_a_retired_host_says_so_on_its_line(self):
        gone = record("vadgr-win-01", "retirement", 5, {"host": "vadgr-macos-01", "reason": "x", "by": "owner"})
        line = next(one for one in lines(FakeView(records={"vadgr-win-01": [gone]})) if one.startswith("macos-01"))
        self.assertIn("retired", line)

    def test_a_long_reason_is_cut_on_the_screen_and_whole_in_the_facts(self):
        rows = [self.told("vadgr-win-01", f"c{n}", 60, "y" * n, state="set") for n in (100, 101)]
        view = FakeView(records={"vadgr-win-01": rows})
        got = named_thing(view, S.gather(view), "win-01")
        said = "".join(got.lines)
        self.assertEqual((said.count("y"), said.count("...")), (200, 1))
        self.assertEqual([len(t["why"]) for t in got.facts["told"]], [101, 100])

    def test_a_host_shows_all_of_its_own_and_its_last_end(self):
        rows = [self.told("vadgr-win-01", f"c{n}", 600 - n, "y" * 50, state="set") for n in range(5)]
        rows += [record("vadgr-win-01", "session-end", age, {"kind": "failed", "why": why, "code": 7, "reason": "no login", "ticks": 0})
                 for age, why in ((9000, "another"), (7200, "no first tick"))]
        rows.append(replace(rows[-1], body={"line": "torn"}, opaque=True))
        view = FakeView(records={"vadgr-win-01": rows, "vadgr-macos-01": [self.told("vadgr-macos-01", "other", 60, state="set")]})
        got = named_thing(view, S.gather(view), "win-01")
        said = "".join(got.lines)
        self.assertEqual(said.count("y"), 250)
        self.assertIn("last end 2h: no first tick, no login", " ".join(got.lines))
        self.assertNotIn("other", said)
        self.assertEqual([t["condition"] for t in got.facts["told"]], ["c4", "c3", "c2", "c1", "c0"])


class ControlShownTests(unittest.TestCase):
    def test_a_control_file_that_fails_is_for_the_owner(self):
        view = FakeView(problems=["constants.json: canary_ticks is missing"])
        out = lines(view)
        self.assertEqual(out[:2], ["NEEDS YOU: 1", "constants.json: canary_ticks is missing"])

    def test_it_comes_before_what_a_host_needs(self):
        rows = [record("vadgr-macos-01", "phone", 60, {"reachable": False, "why": "no cable"})]
        out = lines(FakeView(records={"vadgr-macos-01": rows}, problems=["constants.json: x"]))
        self.assertEqual(out[:3], ["NEEDS YOU: 2", "constants.json: x", "phone: no cable 1m"])

    def test_also_with_no_valid_host_map(self):
        out = lines(FakeView(hosts=None, problems=["hosts.json: it is gone"]))
        self.assertEqual(out, ["NEEDS YOU: 1", "hosts.json: it is gone", "no valid host map"])


class HaltBannerTests(unittest.TestCase):
    def test_status_halt_banner_comes_first(self):
        out = lines(FakeView(halt=Halt("The Owner", "bad release")))
        self.assertEqual(out[0], "HALT by The Owner: bad release")

    def test_no_halt_no_banner(self):
        self.assertFalse(any("HALT" in l for l in lines(FakeView())))

    def test_a_long_reason_is_cut_to_the_width(self):
        out = lines(FakeView(halt=Halt("O" * 60, "r" * 60)))
        self.assertTrue(out[0].startswith("HALT by "))
        self.assertEqual(len(out[0]), 40)


class CeilingLineTests(unittest.TestCase):
    def test_no_ceiling_is_L4_and_the_brake_is_not_built(self):
        self.assertIn("ceiling L4, brake -", lines(FakeView()))

    def test_the_owners_ceiling_and_freeze(self):
        texts = {"authority/ceiling.json": json.dumps({"schema": 1, "ceiling": "L2", "frozen": True})}
        self.assertIn("ceiling L2 frozen, brake -", lines(FakeView(texts=texts)))

    def test_a_ceiling_that_cannot_be_read(self):
        out = lines(FakeView(texts={"authority/ceiling.json": "{"}))
        self.assertIn("ceiling L0 frozen, unreadable, brake -", out)

    def test_it_comes_after_the_hosts_and_before_the_spend(self):
        spend = {"vadgr-win-01": [record("vadgr-win-01", "spend", 5, {"day": "2026-11-30", "usd": 3, "ceiling": 50})]}
        out = lines(FakeView(records=spend))
        self.assertEqual([out[-3], out[-1]], ["ceiling L4, brake -", "lessons open: 0"])
        self.assertTrue(out[-2].startswith("spend "))


class LessonLineTests(unittest.TestCase):
    def test_a_brake_or_a_lesson_that_cannot_be_read_hides_nothing(self):
        bad = [Record("a", "vadgr-win-01", "brake", "", {"state": "on", "minors": 5, "lease": [2, 1]}),
               record("vadgr-win-01", "encoding", 8, {"lesson": ["x"], "kind": "test"}),
               record("vadgr-win-01", "lesson", 9, {"lesson": {"a": 1}, "observation": "x"})]
        out = lines(FakeView(records={"vadgr-win-01": bad}, halt=Halt("The Owner", "a test")))
        self.assertIn("HALT", out[0])
        self.assertIn("brake cannot be read", " ".join(out))

    def test_the_count_of_open_lessons(self):
        rows = [record("vadgr-win-01", "lesson", 9, {"lesson": "l1", "observation": "x"}),
                record("vadgr-wsl-01", "lesson", 8, {"lesson": "l2", "observation": "y"}),
                record("vadgr-wsl-01", "encoding", 7, {"lesson": "l1", "kind": "test", "repo": "o/r", "commit": "c" * 40, "path": "t"})]
        out = lines(FakeView(records={"vadgr-win-01": rows[:1], "vadgr-wsl-01": rows[1:]}))
        self.assertEqual(out[-1], "lessons open: 1")


class LessonListTests(ControlCase):
    def test_status_lessons_lists_the_open_ones(self):
        a = self.joined("vadgr-win-01")
        a.append("lesson", {"lesson": "l1", "observation": "the phone driver left an ADB server running"})
        a.append("lesson", {"lesson": "l2", "observation": "x" * 80})
        a.append("encoding", {"lesson": "l2", "kind": "test", "repo": "o/r", "commit": "c" * 40, "path": "t"})
        a.push()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = S.main(["--clone", str(self.any_clone()), "--lessons"])
        lines_ = out.getvalue().splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(lines_, ["lessons open: 1", "l1 the phone driver left an ADB server r"])


class HostLineTests(unittest.TestCase):
    def test_status_one_line_per_host(self):
        out = lines(FakeView(records={
            "vadgr-win-01": [record("vadgr-win-01", "setup", 600, {"state": "admitted"}),
                             record("vadgr-win-01", "event", 120)],
            "vadgr-wsl-01": [record("vadgr-wsl-01", "setup", 40, {"state": "waiting", "reason": "no archive"})],
            "vadgr-linux-01": [record("vadgr-linux-01", "setup", 7200, {"state": "not a host", "reason": "no FUSE"})],
        }))
        self.assertEqual(out, [
            "win-01   [C] idle 2m m1",
            "wsl-01   waiting 40s m1 no archive",
            "linux-01 not a host 2h m1 no FUSE",
            "macos-01 not set up - m2",
            "ceiling L4, brake -",
            "lessons open: 0",
        ])

    def test_the_latest_setup_record_wins_by_file_order_not_by_clock(self):
        out = lines(FakeView(records={"vadgr-win-01": [
            record("vadgr-win-01", "setup", 10, {"state": "not a host", "reason": "old"}),
            record("vadgr-win-01", "setup", 900, {"state": "admitted"}),
        ]}))
        self.assertEqual(out[0], "win-01   [C] idle 15m m1")

    def test_an_unknown_setup_state_is_not_shown_as_admitted(self):
        for body in ({}, {"state": "Admitted"}, {"state": 1}, {"state": ["admitted"]}):
            out = lines(FakeView(records={"vadgr-win-01": [record("vadgr-win-01", "setup", 10, body)]}))
            self.assertEqual(out[0], "win-01   [C] unknown 10s m1", body)

    def test_every_kind_of_stop_is_shown(self):
        def stopped(kind, reason="", host="vadgr-win-01", setup="admitted", *more):
            rows = [record(host, "setup", 20, {"state": setup, "reason": ""}), record(host, "stop", 5, {"stop": kind, "state": "set", "reason": reason})]
            return [line for line in lines(FakeView(records={host: [*rows, *more]})) if line.split()[0].isupper()]
        for kind, word in (("owner", "STOPPED"), ("budget", "BUDGET"), ("usage-limit", "LIMIT"), ("cannot-start", "NO START"),
                           ("not-enabled", "NOT ENABLED")):
            self.assertEqual(stopped(kind, "why"), [f"{word} win-01 why"])
        self.assertEqual(stopped("not-enabled", "why", setup="waiting"), [])      # its setup is not over, and its line says so
        gone = record("vadgr-macos-01", "retirement", 2, {"host": "vadgr-macos-01", "reason": "x", "by": "owner"})
        self.assertEqual(stopped("not-enabled", "why", "vadgr-macos-01", "admitted", gone), [])

    def test_what_the_conductor_says_comes_before_the_dates(self):
        ends = record("vadgr-win-01", "expiry", 5, {"dates": {"agent-login": "2026-12-01T00:00:00Z"}})
        told = Record(id="t", host="vadgr-win-01", kind="judgement", at="2026-11-30T11:00:00Z",
                      body={"what": "needs-you", "lines": ["machine m2 is gone"], "lease": [2, 1]})
        out = lines(FakeView(records={"vadgr-win-01": [ends, told]}))
        self.assertEqual(out[:2], ["NEEDS YOU: 2", "machine m2 is gone"])

    def test_the_newest_lines_of_the_fleet_for_the_owner_are_shown(self):
        def told(lines, lease, host="vadgr-win-01"):
            return Record(id=f"{host}-{lease[1]}", host=host, kind="judgement", at="2026-11-30T11:00:00Z",
                          body={"what": "needs-you", "lines": lines, "lease": lease})
        # By the lease, not by the place or a clock.
        out = lines(FakeView(records={"vadgr-win-01": [told(["machine m2 is gone"], [2, 1])],
                                      "vadgr-macos-01": [told(["an old line"], [1, 9], "vadgr-macos-01")]}))
        self.assertIn("machine m2 is gone", out)
        self.assertNotIn("an old line", out)

    def test_the_phone_held_free_and_needing_a_hand(self):
        def said(age_s, reachable, holder=None, why="", host="vadgr-macos-01"):
            return record(host, "phone", age_s, {"holder": holder, "reachable": reachable, "why": why})
        held = lines(FakeView(records={"vadgr-macos-01": [said(30, True, {"host": "vadgr-linux-01", "cell": "M-PAIR-1"})]}))
        self.assertIn("phone held linux-01 M-PAIR-1", held)
        self.assertFalse(any("NEEDS YOU" in l for l in held))
        self.assertIn("phone free", lines(FakeView(records={"vadgr-macos-01": [said(30, True)]})))
        needs = lines(FakeView(records={"vadgr-macos-01": [said(5 * 3600, True), said(4 * 3600, False, why="wireless debugging off")]}))
        self.assertEqual(needs[:2], ["NEEDS YOU: 1", "phone: wireless debugging off 4h"])

    def test_the_phone_line_is_the_bridge_hosts_newest(self):
        # Another machine's phone record is not the bridge's.
        out = lines(FakeView(records={"vadgr-win-01": [record("vadgr-win-01", "phone", 5, {"holder": None, "reachable": False,
                                                                                         "why": "x"})]}))
        self.assertFalse(any(l.startswith("phone") or "NEEDS YOU" in l for l in out))

    def test_an_opaque_record_is_not_a_setup_record(self):
        opaque = Record.from_line(json.dumps({"schema": 9, "kind": "setup", "host": "vadgr-win-01",
                                              "id": "x", "at": "2026-11-30T11:00:00Z", "body": {"state": "admitted"}}))
        out = lines(FakeView(records={"vadgr-win-01": [opaque]}))
        self.assertEqual(out[0], "win-01   [C] not set up 1h m1")

    def test_ages(self):
        for seconds, want in ((0, "0s"), (59, "59s"), (60, "1m"), (3599, "59m"), (3600, "1h"),
                              (86399, "23h"), (86400, "1d"), (86400 * 400, "400d"), (-500, "0s")):
            out = lines(FakeView(records={"vadgr-win-01": [record("vadgr-win-01", "event", seconds)]}))
            self.assertEqual(out[0], f"win-01   [C] not set up {want} m1")

    def test_an_unreadable_time_is_not_an_age(self):
        for at in ("yesterday", "2026-11-30T11:00:00", ""):
            rec = Record(id="x", host="vadgr-win-01", kind="event", at=at, body={})
            out = lines(FakeView(records={"vadgr-win-01": [rec]}))
            self.assertEqual(out[0], "win-01   [C] not set up ? m1", at)

    def test_status_marks_the_conductor(self):
        out = lines(FakeView(holder="vadgr-macos-01"))
        self.assertEqual([("[C]" in l) for l in out], [False, False, False, True, False, False])
        self.assertFalse(any("[C]" in l for l in lines(FakeView(holder=None))))

    def test_the_conductor_mark_survives_a_long_reason(self):
        out = lines(FakeView(records={"vadgr-win-01": [
            record("vadgr-win-01", "setup", 5, {"state": "not a host", "reason": "r" * 90})]}))
        self.assertIn("[C]", out[0])
        self.assertEqual(len(out[0]), 40)

    def test_status_prints_no_line_without_records(self):
        text = "\n".join(lines(FakeView())).lower()
        for word in ("iter", "owes", "l1", "l2", "spend", "needs you", "pass", "deferred"):
            self.assertNotIn(word, text)
        # Lessons are read from the ledger, so none is a count.
        self.assertIn("lessons open: 0", text)


class PhoneTests(unittest.TestCase):
    MANY = host_map([
        host(f"vadgr-win-{n:02d}", f"m{n}", "windows", (20000, 20099), "primary" if n == 1 else "backup")
        for n in range(1, 9)
    ] + [
        host(f"vadgr-linux-{n:02d}", f"m{n}", "linux", (20100, 20199), "primary" if n == 1 else "backup")
        for n in range(1, 9)
    ])

    def test_status_fits_a_phone(self):
        admitted = {f"vadgr-win-{n:02d}": [record(f"vadgr-win-{n:02d}", "setup", 60, {"state": "admitted"})]
                    for n in range(1, 4)}
        out = lines(FakeView(hosts=self.MANY, records=admitted, halt=Halt("The Owner", "x" * 99)))
        self.assertLessEqual(len(out), 15)
        self.assertTrue(all(len(l) <= 40 for l in out))
        self.assertEqual(len(out), 1 + 8 + 2)
        self.assertEqual(out[1], "m1 2 hosts, 1 admitted, 1m [C]")
        self.assertEqual(out[8], "m8 2 hosts, 0 admitted, -")

    def test_exactly_as_many_hosts_as_fit_are_not_folded(self):
        hosts = [host(f"vadgr-win-{n:02d}", f"m{n}", "windows", (20000, 20099),
                      "primary" if n == 1 else "backup") for n in range(1, 16)]
        self.assertEqual(len(lines(FakeView(hosts=host_map(hosts)))), 15)
        out = lines(FakeView(hosts=host_map(hosts), halt=Halt("o", "w")))
        self.assertLessEqual(len(out), 15)

    def test_more_machines_than_lines_says_how_many_are_left_out(self):
        hosts = [host(f"vadgr-win-{n:02d}", f"m{n:02d}", "windows", (20000, 20099),
                      "primary" if n == 1 else "backup") for n in range(1, 31)]
        out = lines(FakeView(hosts=host_map(hosts)))
        self.assertEqual(len(out), 15)
        self.assertEqual(out[-3:], ["+18 machines", "ceiling L4, brake -", "lessons open: 0"])

    def test_status_replaces_terminal_escapes(self):
        esc, bel, rlo = chr(27), chr(7), chr(0x202E)
        out = lines(FakeView(
            halt=Halt(f"O{esc}[2J", f"w{bel}\nx{rlo}"),
            records={"vadgr-win-01": [record("vadgr-win-01", "setup", 5,
                                             {"state": "waiting", "reason": f"a{esc}]0;t{bel}b\r\nc"})]}))
        for line in out:
            self.assertTrue(all(32 <= ord(c) < 127 for c in line), repr(line))

    def test_accents_are_readable(self):
        out = lines(FakeView(halt=Halt("Jos" + chr(0xE9), "revisi" + chr(0xF3) + "n")))
        self.assertEqual(out[0], "HALT by Jose: revision")


class CommandTests(ControlCase):
    def run_main(self, clone, *extra) -> tuple[int, list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = S.main(["--clone", str(clone), *extra])
        return code, out.getvalue().splitlines()

    def test_status_from_any_clone(self):
        a = self.joined("vadgr-win-01")
        a.append("setup", {"state": "admitted", "reason": ""})
        a.push()
        code, out = self.run_main(self.any_clone())
        self.assertEqual(code, 0)
        self.assertRegex(out[0], r"^win-01   \[C\] idle \d+s m1$")
        self.assertEqual(out[4:], ["ceiling L4, brake -", "lessons open: 0"])

    def test_on_a_host_it_reads_the_clone_of_the_host(self):
        self.joined("vadgr-win-01")
        home = self.tmp / "a-home"
        home.mkdir()
        with mock.patch.dict("os.environ", {"VADGR_HOME": str(home)}):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as said:
                S.main([])
            self.assertIn("--clone", said.getvalue())
            self.any_clone().rename(home / "ledger")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(S.main([]), 0)
        self.assertIn("ceiling L4, brake -", out.getvalue())

    def test_running_it_twice_is_identical_in_effect(self):
        self.joined("vadgr-win-01")
        clone = self.any_clone()
        self.assertEqual(self.run_main(clone), self.run_main(clone))

    def test_halt_is_shown_and_exits_0(self):
        self.joined("vadgr-win-01")
        self.owner_writes("HALT", "", "stop all")
        code, out = self.run_main(self.any_clone())
        self.assertEqual((code, out[0]), (0, "HALT by The Owner: stop all"))

    def test_status_unreachable_ledger_exits_7(self):
        self.joined("vadgr-win-01")
        clone = self.any_clone()
        self.run_main(clone)
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_main(clone)
        self.assertEqual(code, 7)
        self.assertRegex(out[0], r"^LEDGER UNREADABLE, state from \d+s ago$")
        self.assertEqual(len(out), 1 + 4 + 2)
        self.assertLessEqual(max(map(len, out)), 40)

    def test_the_label_never_makes_the_screen_too_long(self):
        self.joined("vadgr-win-01")
        hosts = [host(f"vadgr-win-{n:02d}", f"m{n:02d}", "windows", (20000, 20099),
                      "primary" if n == 1 else "backup") for n in range(1, 16)]
        self.owner_writes("hosts.json", json.dumps(host_map(hosts)), "fifteen hosts")
        clone = self.any_clone()
        self.assertEqual(len(self.run_main(clone)[1]), 15)
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_main(clone)
        self.assertEqual((code, len(out)), (7, 15))

    def test_an_old_halt_is_still_shown_under_the_label(self):
        self.joined("vadgr-win-01")
        self.owner_writes("HALT", "", "stop all")
        clone = self.any_clone()
        self.run_main(clone)
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_main(clone)
        self.assertEqual((code, out[1]), (7, "HALT by The Owner: stop all"))

    def test_never_fetched_exits_7_with_the_label_alone(self):
        code, out = self.run_main(self.any_clone())
        self.assertEqual((code, out), (7, ["LEDGER UNREADABLE, never fetched"]))

    def test_the_clone_of_a_host_of_another_account_is_not_the_one_to_ask(self):
        # git refuses it and tells how to trust it, and then this account would write in that clone.
        (self.tmp / "theirs" / "ledger").mkdir(parents=True)
        refused = LedgerUnreachable("fatal: detected dubious ownership in repository at 'C:/vadgr/ledger'")
        err = io.StringIO()
        with mock.patch.dict("os.environ", {"VADGR_HOME": str(self.tmp / "theirs")}), mock.patch.object(LedgerView, "refresh", side_effect=refused), \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ended:
            S.main([])
        self.assertEqual(ended.exception.code, 2)
        self.assertIn("another account, so give --clone", err.getvalue())
        with mock.patch.object(LedgerView, "refresh", side_effect=refused):        # they gave one, so git's words help
            self.assertEqual(self.run_main(self.any_clone())[0], 7)
        (self.tmp / "mine").mkdir()
        self.any_clone("mine/ledger")                                               # the host's own, and only GitHub is away
        with mock.patch.dict("os.environ", {"VADGR_HOME": str(self.tmp / "mine")}), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(LedgerView, "refresh", side_effect=LedgerUnreachable("no answer")), contextlib.redirect_stderr(err):
            self.assertEqual(S.main([]), 7)

    def test_the_reason_goes_to_stderr_and_names_the_missing_branch(self):
        self.joined("vadgr-win-01")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, out = self.run_main(self.any_clone(), "--control-branch", "absent")
        self.assertEqual((code, out), (7, ["LEDGER UNREADABLE, never fetched"]))
        self.assertIn("refs/heads/absent", err.getvalue())

    def test_no_valid_host_map_exits_1_and_still_shows_halt(self):
        self.joined("vadgr-win-01")
        self.owner_writes("hosts.json", "{", "bad")
        self.owner_writes("HALT", "", "stop all")
        code, out = self.run_main(self.any_clone())
        self.assertEqual((code, out), (1, ["HALT by The Owner: stop all", "NEEDS YOU: 1", "hosts.json: not valid JSON: Expecting pr", "no valid host map"]))


if __name__ == "__main__":
    unittest.main()
