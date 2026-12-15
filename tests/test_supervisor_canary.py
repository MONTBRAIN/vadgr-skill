"""What the records say of a commit of the skill, the flag of a canary, and the two chores of a host."""
import itertools
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.test_supervisor_pairs import HOST, SkillCase

from commands.view import LedgerView
from ledger import lease as L
from ledger.records import Record
from ledger.store import PushOutcome
from supervisor import canary as C
from supervisor.canary import Alone, Flag, Result
from supervisor.pairs import Pairs
from supervisor.state import State

MAC, WSL, LINUX = "vadgr-macos-01", "vadgr-wsl-01", "vadgr-linux-01"
X, Y, Z = "a" * 40, "b" * 40, "c" * 40
NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
DATE = "2026-12-13T12:00:00Z"
_IDS = itertools.count(1)


def said(commit, result, host, **more) -> Record:
    return Record(f"c{next(_IDS)}", host, "canary", DATE, {"commit": commit, "result": result, **more})


def judged(commit, host, lease=(1, 1), what="canary", **more) -> Record:
    return Record(f"j{next(_IDS)}", WSL, "judgement", DATE, {"what": what, "commit": commit, "host": host, "date": DATE, "lease": list(lease), **more})


class BoundTests(unittest.TestCase):
    def test_the_newest_judgement_by_the_lease_in_any_order(self):
        rows = [judged(X, MAC, (2, 1)), judged(X, HOST, (1, 9)), judged(Y, WSL, (3, 1)), judged(X, LINUX, (9, 9), what="plan-astray")]
        for records in (rows, rows[::-1]):
            self.assertEqual([C.bound(records, c) for c in (X, Y, Z)], [MAC, WSL, None])

    def test_the_lowest_that_took_it_and_none_once_a_judgement_is_there(self):
        rows = [said(X, "taken", WSL, date=DATE), said(X, "taken", MAC, date=DATE), said(Y, "taken", HOST)]
        self.assertEqual(C.bound(rows, X), MAC)
        later = said(X, "taken", WSL, date="2026-12-13T12:00:01Z")
        self.assertEqual(C.bound([*rows, later], X), MAC)           # a second after the other: both did not see it
        self.assertEqual(C.bound([*rows, judged(X, WSL)], X), WSL)

    def test_one_that_took_it_over_names_the_one_before(self):
        rows = [judged(X, MAC, date=DATE)]
        first = said(X, "taken", WSL, date="2026-12-14T12:00:00Z", after=f"{MAC} {DATE}")
        back = said(X, "taken", MAC, date="2026-12-15T12:00:00Z", after=f"{WSL} 2026-12-14T12:00:00Z")
        for more, want in (([first], WSL), ([back], MAC), ([back, first], MAC), ([first, said(X, "taken", LINUX, date=DATE, after=f"{MAC} {DATE}")], LINUX)):
            self.assertEqual(C.bound([*rows, *more], X), want)
        self.assertEqual(C.binding([*rows, back, first], X), (MAC, "2026-12-15T12:00:00Z"))
        self.assertEqual(C.bound([*rows, first, judged(X, HOST, (2, 1), date="2026-12-15T12:00:00Z")], X), HOST)
        self.assertEqual(C.bound([said(X, "taken", MAC, date=DATE), said(X, "taken", WSL, date=DATE, after=f"{MAC} {DATE}"),
                                  said(X, "taken", MAC, date=DATE, after=f"{WSL} {DATE}")], X), MAC)      # it ends

    def test_passed_is_the_word_of_the_bound_host_alone(self):
        rows = [judged(X, HOST), said(X, "passed", MAC)]
        self.assertFalse(C.passed(rows, X))
        self.assertTrue(C.passed([*rows, said(X, "passed", HOST)], X))
        self.assertFalse(C.passed([*rows, said(X, "passed", HOST), judged(X, WSL, (2, 1))], X))
        self.assertFalse(C.passed([said(X, "passed", HOST)], X))

    def test_bad_is_the_word_of_each_that_was_ever_bound(self):
        rows = [judged(X, HOST), judged(X, WSL, (2, 1))]
        for host, want in ((HOST, True), (WSL, True), (MAC, False)):
            self.assertEqual(C.bad([*rows, said(X, "bad", host)], X), want, host)
        self.assertTrue(C.bad([said(X, "taken", MAC), said(X, "bad", MAC)], X))
        self.assertFalse(C.bad([*rows, said(Y, "bad", HOST)], X))

    def test_a_record_that_cannot_be_read_says_nothing(self):
        odd = [Record("o", HOST, "canary", DATE, {"commit": X, "result": "taken"}, opaque=True), judged(X, 7), judged(X, None),
               Record("p", None, "canary", DATE, {"commit": X, "result": "taken"})]
        self.assertEqual((C.binding(odd, X), C.passed(odd, X), C.bad(odd, X)), (None, False, False))


class FollowTests(unittest.TestCase):
    LINE = [Z, Y, X, "d" * 40]

    def at(self, installed=X, refused=None, *records, host=HOST):
        return C.follow(Pairs(installed, [], refused), self.LINE, list(records), host)

    def test_what_passed_or_is_bound_to_this_host_and_the_newest_of_several(self):
        good = [judged(Y, MAC), said(Y, "passed", MAC)]
        self.assertIsNone(self.at())
        self.assertIsNone(self.at(X, None, judged(Y, MAC)))
        self.assertEqual(self.at(X, None, *good), Y)
        self.assertEqual(self.at(X, None, judged(Y, HOST)), Y)
        self.assertEqual(self.at(X, None, *good, judged(Z, HOST)), Z)
        self.assertEqual(self.at(X, None, *good, judged(Z, MAC)), Y)

    def test_never_a_bad_one(self):
        self.assertIsNone(self.at(X, None, judged(Y, HOST), said(Y, "bad", HOST)))
        self.assertIsNone(self.at(X, None, judged(Y, MAC), said(Y, "passed", MAC), judged(Y, HOST, (0, 1)), said(Y, "bad", HOST)))

    def test_nothing_at_or_below_the_installed_or_the_refused_one(self):
        rows = [judged(c, HOST) for c in (X, Y, "d" * 40)]
        self.assertEqual(self.at(X, None, *rows), Y)
        self.assertIsNone(self.at(Y, None, *rows))
        self.assertIsNone(self.at(X, Y, *rows))
        self.assertIsNone(self.at(X, Z, *rows))                         # two that failed in turn end
        self.assertEqual(self.at(X, "e" * 40, *rows), Y)                # it refused one that is not on the line

    def test_one_that_is_not_on_the_line_stays(self):
        self.assertIsNone(self.at("e" * 40, None, judged(Z, HOST)))

    def test_with_no_pair_yet(self):
        good = [judged(X, MAC), said(X, "passed", MAC)]
        self.assertEqual(self.at(None, None, *good, judged(Y, MAC)), X)
        self.assertEqual(self.at(None, None), Z)
        self.assertEqual(self.at(None, None, judged(Z, MAC), said(Z, "bad", MAC)), Y)
        both = [judged(Z, MAC), said(Z, "passed", MAC), judged(Z, LINUX, (0, 1)), said(Z, "bad", MAC)]
        self.assertEqual(self.at(None, None, *both, *good), X)
        self.assertEqual(C.follow(Pairs(None, [], None), [X], [judged(X, MAC), said(X, "bad", MAC)], HOST), None)


class WantedTests(SkillCase):
    def setUp(self):
        super().setUp()
        self.clone.fetch()
        self.good = [judged(self.merge, MAC), said(self.merge, "passed", MAC)]

    def of(self, pin, pairs, *records):
        return C.wanted(pin, pairs, self.clone, list(records), HOST)

    def test_a_pin_wins(self):
        at = Pairs(self.one, [], None)
        for pin, pairs, want, told in (
                (None, at, self.one, False), (self.two, at, self.two, False), (self.one, at, self.one, False),
                (self.side, at, self.one, True), (X, at, self.one, True),
                (self.two, Pairs(self.one, [], self.two), self.one, False),       # it failed here
                (self.merge, Pairs(self.one, [], self.two), self.merge, False)):  # and the pin has changed
            got, why = self.of(pin, pairs)
            self.assertEqual((got, why is not None), (want, told), pin)
        self.assertEqual(self.of(self.one, at, *self.good), (self.one, None))      # no canary moves a pinned host
        self.assertEqual(self.of(self.two, Pairs(self.one, [], self.two), *self.good), (self.one, None))      # nor when its pin failed

    def test_with_no_pin_the_records_say_it(self):
        self.assertEqual(self.of(None, Pairs(self.one, [], None), *self.good), (self.merge, None))
        self.assertEqual(self.of(None, Pairs(self.one, [], self.merge), *self.good), (self.one, None))

    def test_the_first_one(self):
        none = Pairs(None, [], None)
        self.assertEqual(self.of(None, none), (self.merge, None))
        self.assertEqual(self.of(self.two, none), (self.two, None))
        self.assertEqual(self.of(None, none, judged(self.one, MAC), said(self.one, "passed", MAC)), (self.one, None))
        got, why = self.of(self.side, none)
        self.assertEqual((got, bool(why)), (self.merge, True))

    def test_the_first_one_of_a_skill_that_cannot_be_read_is_told(self):
        with mock.patch.object(type(self.clone), "line", lambda _: []):
            got, why = self.of(None, Pairs(None, [], None))
        self.assertEqual((got, bool(why)), (None, True))


class FlagFileTests(SkillCase):
    def test_it_is_read_as_it_was_written(self):
        flag = Flag(self.home)
        self.assertEqual((flag.read(), flag.counts(X)), (None, False))
        flag.write(X, 7, DATE)
        self.assertEqual(flag.read(), {"schema": 1, "commit": X, "fencing": 7, "date": DATE, "done": False})
        self.assertEqual([flag.counts(c) for c in (X, Y, None)], [True, False, False])
        self.assertEqual(flag.told(X), False)
        flag.tell(X)
        self.assertEqual((flag.read()["done"], flag.told(X), flag.told(Y)), (False, True, False))      # the launcher writes it too
        flag.done()
        self.assertEqual((flag.of(X)["done"], flag.of(Y), flag.counts(X)), (True, None, False))
        flag.remove()
        flag.done()
        self.assertIsNone(flag.read())

    def test_one_of_another_shape_is_none(self):
        flag = Flag(self.home)
        flag.write(X, 7, DATE)
        good = flag.read()
        path = self.home / "revival" / "canary"
        for change in ({"schema": 2}, {"commit": "main"}, {"fencing": "7"}, {"fencing": True}, {"date": 1}, {"done": 1}):
            path.write_text(json.dumps({**good, **change}))
            self.assertIsNone(flag.read(), change)
        path.write_text("{")
        self.assertIsNone(flag.read())


class ChoreCase(SkillCase):
    """This host runs `two`, and came from `one`."""

    def setUp(self):
        super().setUp()
        self.clone.fetch()
        self.mine = self.joined(HOST)
        self.view = LedgerView(self.tmp / HOST)
        self.view.refresh()
        self.store.write(Pairs(self.two, [self.one], None))
        self.mono, self.now, self.told = 1000.0, NOW, []

    def own(self, kind="canary"):
        return [{k: r.body[k] for k in ("commit", "result")} for r in self.mine.records(HOST) if r.kind == kind]

    def seen(self):
        self.view.refresh()
        return [(r.host, r.body["commit"], r.body["result"]) for r in self.view.all_records() if r.kind == "canary"]


class ResultTests(ChoreCase):
    def setUp(self):
        super().setUp()
        self.flag, self.proofs, self.fetches = Flag(self.home), [], True
        self.chore = self.make()

    def fetched(self):
        if self.fetches:
            self.view.refresh()
        return self.view.all_records()

    def make(self, running="two"):
        return Result(self.flag, self.store, getattr(self, running) if running else None, self.mine, records=self.fetched,
                      prove=lambda: self.proofs.append(self.flag.read() is not None), raise_it=lambda c, why: self.told.append((c, why)),
                      date=lambda: self.now, window_s=86400, interval_s=120, monotonic=lambda: self.mono)

    def test_with_no_flag_it_says_nothing(self):
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.own(), self.told, self.proofs), ([], [], []))

    def test_what_still_counts_is_no_result(self):
        self.flag.write(self.two, 1, DATE)
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.seen(), self.proofs, self.flag.counts(self.two)), ([], [], True))

    def test_done_is_said_then_proved_then_removed(self):
        self.flag.write(self.two, 1, DATE)
        self.flag.done()
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.seen(), self.proofs, self.flag.read(), self.told), ([(HOST, self.two, "passed")], [True], None, []))

    def test_a_push_that_fails_keeps_the_flag_and_is_written_once(self):
        self.flag.write(self.two, 1, DATE)
        self.flag.done()
        with mock.patch.object(type(self.mine), "push", lambda _, **kw: PushOutcome.PENDING):
            for _ in range(2):
                self.assertIn("not pushed", self.chore.step())
        self.assertEqual((self.proofs, self.flag.read()["done"], self.seen()), ([], True, []))
        self.make().step()                              # a new supervisor after a cut
        self.assertEqual((self.own(), self.flag.read(), self.proofs), ([{"commit": self.two, "result": "passed"}], None, [True]))

    def test_the_flag_stays_until_this_host_has_fetched_its_word(self):
        self.fetches = False
        self.flag.write(self.two, 1, DATE)
        self.flag.done()
        for _ in range(2):
            self.assertIsNone(self.chore.step())
        self.assertEqual((self.flag.read()["done"], self.proofs, len(self.own())), (True, [], 1))
        self.fetches = True
        self.chore.step()
        self.assertEqual((self.flag.read(), self.proofs, len(self.own())), (None, [True], 1))

    def test_the_word_of_another_host_is_not_its_own(self):
        other = self.joined(MAC)
        other.append("canary", {"commit": self.two, "result": "passed"})
        other.push()
        self.view.refresh()
        self.fetches = False
        self.flag.write(self.two, 1, DATE)
        self.flag.done()
        self.chore.step()
        self.assertIsNotNone(self.flag.read())

    def test_a_bad_one_is_told_when_this_host_has_fetched_its_word(self):
        self.store.write(Pairs(self.two, [self.two], self.merge))
        self.flag.write(self.merge, 1, DATE)
        self.fetches = False
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.told, self.flag.read() is None), ([], False))
        self.fetches = True
        self.chore.step()
        self.assertEqual((len(self.told), self.flag.read(), len(self.own())), (1, None, 1))

    def test_one_that_counted_its_ticks_passed_also_when_another_commit_runs_now(self):
        self.flag.write(self.one, 1, DATE)
        self.flag.done()
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.seen(), self.flag.read(), self.proofs), ([(HOST, self.one, "passed")], None, []))

    def test_a_cut_after_the_push_says_it_no_second_time(self):
        self.flag.write(self.two, 1, DATE)
        self.flag.done()
        with mock.patch.object(Flag, "remove", side_effect=OSError("cut")), self.assertRaises(OSError):
            self.chore.step()
        self.make().step()
        self.assertEqual((len(self.own()), self.flag.read()), (1, None))

    def test_the_refused_one_is_bad_and_told_once(self):
        self.store.write(Pairs(self.two, [self.two], self.merge))
        self.flag.write(self.merge, 1, DATE)
        self.assertIsNone(self.chore.step())
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.seen(), self.flag.read()), ([(HOST, self.merge, "bad")], None))
        ((condition, why),) = self.told
        self.assertEqual((condition, self.merge[:12] in why), ("canary-bad", True))
        self.assertTrue([r for r in self.mine.records(HOST) if r.kind == "canary"][0].body["why"])
        self.assertEqual(self.proofs, [])

    def test_a_bad_one_that_is_not_pushed_is_told_to_nobody_yet(self):
        self.store.write(Pairs(self.two, [self.two], self.merge))
        self.flag.write(self.merge, 1, DATE)
        with mock.patch.object(type(self.mine), "push", lambda _, **kw: PushOutcome.PENDING):
            self.assertIn("not pushed", self.chore.step())
        self.assertEqual((self.told, self.flag.read() is None), ([], False))
        self.chore.step()
        self.assertEqual((len(self.told), self.flag.read(), len(self.own())), (1, None, 1))

    def test_the_flag_of_a_commit_that_is_not_there_yet_says_nothing(self):
        self.flag.write(self.merge, 1, DATE)
        self.assertIsNone(self.chore.step())
        self.assertEqual((self.seen(), self.flag.counts(self.merge)), ([], True))

    def test_a_window_that_is_over_is_told_once_and_marks_nothing(self):
        self.flag.write(self.two, 1, DATE)
        for seconds, n in ((86400, 0), (86401, 1), (200000, 1)):
            self.now, self.mono = NOW + timedelta(seconds=seconds), self.mono + 120
            self.assertIsNone(self.chore.step())
            self.assertEqual(len(self.told), n, seconds)
        self.assertEqual((self.told[0][0], self.seen(), self.flag.counts(self.two)), ("canary-late", [], True))

    def test_it_is_told_once_over_a_restart_too(self):
        self.flag.write(self.two, 1, DATE)
        self.now = NOW + timedelta(seconds=90000)
        for _ in range(2):
            self.make().step()
        self.assertEqual(len(self.told), 1)

    def test_github_is_asked_for_the_time_once_per_interval(self):
        asked = []
        self.chore._date = lambda: asked.append(1)
        self.flag.write(self.two, 1, DATE)
        for later in (0, 119, 1):
            self.mono += later
            self.chore.step()
        self.assertEqual((len(asked), self.told), (2, []))

    def test_a_supervisor_that_is_no_copy_says_nothing(self):
        self.flag.write(self.two, 1, DATE)
        self.flag.done()
        self.make(None).step()
        self.assertEqual((self.seen(), self.flag.read()["done"]), ([], True))


class AloneTests(ChoreCase):
    WINDOW = 900

    def setUp(self):
        super().setUp()
        self.windows, self.passes = 0, True
        self.chore = self.make()

    def make(self, ledger=None, view=None, running="two"):
        return Alone(ledger or self.mine, view or self.view, self.store, self.clone, getattr(self, running) if running else None,
                     silent=lambda: self.windows, passes=lambda: self.passes, date=lambda: self.now, window_s=self.WINDOW, canary_s=86400, monotonic=lambda: self.mono)

    def after(self, windows, chore=None):
        chore = chore or self.chore
        chore.step()
        self.windows, self.mono = windows, self.mono + windows * self.WINDOW
        return chore.step()

    def rank(self):
        return sum(1 for h in (MAC, WSL, LINUX) if h < HOST)

    def test_each_rank_at_its_time_and_not_before(self):
        self.assertEqual(self.rank(), 2)                # vadgr-linux-01 and vadgr-macos-01 come first
        self.after(3)
        self.assertEqual(self.own(), [])
        self.windows, self.mono = 4, self.mono + self.WINDOW
        self.assertIsNone(self.chore.step())
        self.assertEqual(self.seen(), [(HOST, self.merge, "taken")])
        self.assertEqual([r.body["date"] for r in self.mine.records(HOST) if r.kind == "canary"], [DATE])
        self.chore.step()
        self.assertEqual(len(self.own()), 1)

    def test_the_first_host_waits_two_windows(self):
        ledger = self.joined(LINUX)
        view = LedgerView(ledger.clone)
        view.refresh()
        chore = self.make(ledger, view)
        self.after(1, chore)
        self.assertEqual(self.seen(), [])
        self.windows, self.mono = 2, self.mono + self.WINDOW
        chore.step()
        self.assertEqual(self.seen(), [(LINUX, self.merge, "taken")])
        self.after(9)
        self.assertEqual(self.own(), [])                # the other one sees it, and takes nothing

    def test_a_pinned_host_is_waited_for_by_nobody_and_takes_nothing(self):
        self.owner_writes("skill-pin", json.dumps({"schema": 1, "every": None, "hosts": {LINUX: self.one, MAC: self.one}}), "pin")
        self.view.refresh()
        self.after(2)
        self.assertEqual(len(self.own()), 1)
        self.owner_writes("skill-pin", json.dumps({"schema": 1, "every": self.two, "hosts": {}}), "pin")
        self.mine = self.joined(MAC)
        self.after(9, self.make(self.mine, self.view))
        self.assertEqual(self.mine.records(MAC), [])

    def test_only_the_time_in_which_its_preflight_passed_counts(self):
        self.after(3)
        self.passes = False
        self.windows, self.mono = 99, self.mono + 9 * self.WINDOW
        self.chore.step()
        self.assertEqual(self.own(), [])
        self.passes = True
        for _ in range(2):
            self.chore.step()
            self.assertEqual(self.own(), [])
            self.mono += 3 * self.WINDOW
        self.windows, self.mono = 9, self.mono + self.WINDOW
        self.chore.step()
        self.assertEqual(len(self.own()), 1)

    def test_a_lease_that_was_not_silent_or_not_seen_is_no_silence(self):
        self.after(9)
        self.mine = self.joined(MAC)
        self.store.write(Pairs(self.two, [], None))
        chore = self.make(self.mine, self.view)
        chore.step()
        self.windows, self.mono = 0, self.mono + 9 * self.WINDOW
        chore.step()
        self.assertEqual(self.mine.records(MAC), [])

    def test_not_its_own_commit_and_not_one_that_it_refused(self):
        self.after(9, self.make(running="merge"))
        self.store.write(Pairs(self.two, [self.one], self.merge))
        self.after(9)
        self.assertEqual(self.own(), [])

    def test_not_one_that_a_conductor_bound(self):
        conductor = self.joined(WSL)
        conductor.fetch()
        L.claim(conductor, conductor.remote_lease().fencing_number)
        L.conductor_record(conductor, "judgement", {"what": "canary", "commit": self.merge, "host": MAC, "date": DATE})
        self.view.refresh()
        self.after(9)
        self.assertEqual(self.own(), [])

    def say(self, host, commit, result, **more):
        other = self.joined(host)
        other.append("canary", {"commit": commit, "result": result, **more})
        other.push()
        self.view.refresh()

    def test_the_host_of_the_last_bad_one_comes_last(self):
        self.say(LINUX, self.two, "taken", date=DATE)
        self.say(LINUX, self.two, "bad", why="x")
        self.after(2)
        self.assertEqual(self.own(), [])
        self.windows, self.mono = 3, self.mono + self.WINDOW          # only vadgr-macos-01 comes before it now
        self.chore.step()
        self.assertEqual(len(self.own()), 1)

    def test_this_host_waits_for_all_the_others_when_it_failed_last(self):
        self.say(HOST, self.two, "taken", date=DATE)
        self.say(HOST, self.two, "bad", why="x")
        self.mine.fetch()
        self.after(4)
        self.assertEqual(len(self.own()), 2)
        self.windows, self.mono = 5, self.mono + self.WINDOW
        self.chore.step()
        self.assertEqual(len(self.own()), 3)

    def test_one_that_took_it_and_says_nothing_for_a_window_is_waited_for_no_more(self):
        self.say(LINUX, self.merge, "taken", date=DATE)
        self.now = NOW + timedelta(seconds=86399)
        self.after(9)
        self.assertEqual(self.own(), [])
        self.now = NOW + timedelta(seconds=86400)
        self.chore.step()
        self.assertEqual(len(self.own()), 1)
        self.view.refresh()
        self.assertEqual(C.bound(self.view.all_records(), self.merge), HOST)
        self.assertEqual(self.mine.records(HOST)[-1].body["after"], f"{LINUX} {DATE}")
        self.chore.step()
        self.assertEqual(len(self.own()), 1)
        self.now = NOW + timedelta(seconds=2 * 86400)                # it said nothing either, and nobody else is there
        self.chore.step()
        self.assertEqual(len(self.own()), 2)

    def test_one_that_a_conductor_bound_and_that_says_nothing_is_taken_over(self):
        conductor = self.joined(WSL)
        conductor.fetch()
        L.claim(conductor, conductor.remote_lease().fencing_number)
        L.conductor_record(conductor, "judgement", {"what": "canary", "commit": self.merge, "host": MAC, "date": DATE})
        self.view.refresh()
        self.now = NOW + timedelta(seconds=86400)
        self.after(9)
        self.view.refresh()
        self.assertEqual(C.bound(self.view.all_records(), self.merge), HOST)

    def test_one_that_is_not_pushed_yet_is_taken_once(self):
        with mock.patch.object(type(self.mine), "push", lambda _, **kw: PushOutcome.PENDING):
            self.after(9)
            self.chore.step()
        self.assertEqual((len(self.own()), self.seen()), (1, []))

    def test_with_no_time_of_github_it_takes_nothing_and_says_so(self):
        self.now = None
        self.assertIsNone(self.after(1))                  # it is not asked before it counts
        self.assertIn("GitHub", self.after(9))
        self.assertEqual(self.own(), [])

    def test_a_supervisor_that_is_no_copy_takes_nothing(self):
        self.after(9, self.make(running=None))
        self.assertEqual(self.own(), [])

    def test_two_at_once_and_the_lower_one_acts_alone(self):
        rows = [said(self.merge, "taken", MAC), said(self.merge, "taken", HOST)]
        pairs = Pairs(self.two, [self.one], None)
        self.assertEqual([C.follow(pairs, self.clone.line(), rows, h) for h in (MAC, HOST)], [self.merge, None])


if __name__ == "__main__":
    unittest.main()
