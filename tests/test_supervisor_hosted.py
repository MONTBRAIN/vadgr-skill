"""The two scheduled workflows as a host watches them: a stall, the cap and the cost."""

import json
import tempfile
import unittest
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from tests.support import discard
from tests.test_status import FakeView, lines, record
from tests.test_status import NOW as THEN

from commands.protections import Answer
from commands.status import _spend_line
from ledger.records import Record
from supervisor import hosted as H
from supervisor.state import State
from verify.judge import verdict_file
from verify.review import Outcome
from verify.verdict import Verdict, dump, read

DOCS, ME, OTHER = "ORG/docs", "vadgr-win-01", "vadgr-linux-01"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
A, B = H.FILES
STALL = {A: "2026-12-13T09:00:00Z"}


def at(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


class Api:
    """GitHub, by path, with its own clock in each answer."""

    def __init__(self):
        self.now, self.answers, self.asked = NOW, {}, []

    def get(self, path):
        self.asked.append(path)
        value = self.answers.get(path, 404)
        headers = {"date": self.now.strftime("%a, %d %b %Y %H:%M:%S GMT")}
        return Answer(value, None, headers) if value is None or type(value) is int else Answer(200, value, headers)


class HostedCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.home)
        self.api, self.mono, self.holds, self.cap = Api(), 0.0, True, 40
        self.ledger, self.theirs, self.raised, self.refuse, self.files, self.downloaded = [], [], [], False, {}, []
        self.no_download = False
        self.api.answers[f"repos/{DOCS}"] = {"full_name": DOCS, "default_branch": "master"}
        for name in H.FILES:
            self.success(name, NOW - timedelta(minutes=20))
        self.inputs(0)
        self.verdicts()
        self.chore = self.new()

    def new(self):
        def run(work):
            done = Future()
            try:
                done.set_result(work())
            except BaseException as exc:
                done.set_exception(exc)
            return done

        def escalate(condition, why):
            self.raised.append((condition, why))
            if self.refuse:
                raise RuntimeError("HALT")
        return H.Hosted(self.home, self.api, docs=lambda: DOCS, download=self.download, mine=lambda: self.ledger,
                        records=lambda: self.theirs + self.ledger, record=self.record, cap=lambda: self.cap,
                        holds=lambda: self.holds, raise_it=escalate, monotonic=lambda: self.mono, run=run)

    def record(self, kind, body):
        self.ledger.append(Record(str(len(self.ledger)), ME, kind, at(self.api.now), json.loads(json.dumps(body))))

    def success(self, name, when):
        runs = [] if when is None else [{"updated_at": at(when)}]
        self.api.answers[f"repos/{DOCS}/actions/workflows/{name}/runs?status=success&branch=master&per_page=1"] = {"workflow_runs": runs}

    def inputs(self, count, day="2026-12-13"):
        run = {"id": 1, "head_branch": "master", "repository_id": 5, "head_repository_id": 5}
        self.api.answers[f"repos/{DOCS}/actions/artifacts?name=review-input&per_page=100&page=1"] = {
            "artifacts": [{"name": "review-input", "created_at": f"{day}T01:00:00Z", "workflow_run": run} for _ in range(count)]}

    def verdicts(self, *rows):
        """(run, time, usd) or a whole row, newest first. The file is the one the workflow's writer makes."""
        listed = []
        for row in rows:
            if isinstance(row, dict):
                listed.append(row)
                continue
            run, when, usd = row
            listed.append(self.artifact(run, when))
            m = SimpleNamespace(repositories={"docs": DOCS}, repo=DOCS, head="a" * 40)
            said = read(dump(Verdict("pass", "claude-fable-5-2", "0" * 64, "1" * 64, "2" * 64, ())))
            self.files[run] = verdict_file(m, Outcome(said, None, ()), usd).decode()
        self.api.answers[f"repos/{DOCS}/actions/artifacts?name=verdict&per_page=100&page=1"] = {"artifacts": listed}

    @staticmethod
    def artifact(run, when, branch="master", repo=5, expired=False):
        return {"name": "verdict", "created_at": when, "expired": expired,
                "workflow_run": {"id": run, "head_branch": branch, "repository_id": 5, "head_repository_id": repo}}

    def download(self, docs, run, folder):
        self.downloaded.append(run)
        if self.no_download:
            return False
        if self.files.get(run) is not None:
            (folder / "verdict.json").write_text(self.files[run], encoding="utf-8")
        return True

    def step(self, minutes=15):
        """One reading: the clock of the host and of GitHub go on, and the step sees it done."""
        why = self.chore.step()
        self.mono += minutes * 60
        self.api.now += timedelta(minutes=minutes)
        return why

    def kept(self, kind):
        return [r.body for r in self.ledger if r.kind == kind]


class SinceTests(HostedCase):
    def since(self, name=A):
        return H.since(self.api, DOCS, name, "master")

    def test_the_end_of_the_newest_success(self):
        self.assertEqual(self.since(), NOW - timedelta(minutes=20))
        self.assertEqual(len(self.api.asked), 1)

    def test_with_none_the_start_of_the_file_with_its_offset(self):
        self.success(A, None)
        self.api.answers[f"repos/{DOCS}/actions/workflows/{A}"] = {"created_at": "2026-12-13T04:33:53.000-05:00"}
        self.assertEqual(self.since(), datetime(2026, 12, 13, 9, 33, 53, tzinfo=timezone.utc))

    def test_a_file_that_is_not_there(self):
        self.assertIsNone(self.since("none.yml"))
        self.success(A, None)
        self.assertIsNone(self.since())

    def test_what_is_no_answer(self):
        path = f"repos/{DOCS}/actions/workflows/{A}/runs?status=success&branch=master&per_page=1"
        for value in (None, 403, 502, [], {}, {"workflow_runs": [{}]}, {"workflow_runs": [{"updated_at": "soon"}]},
                      {"workflow_runs": [{"updated_at": "2026-12-13T09:00:00"}]}):
            self.api.answers[path] = value
            with self.assertRaises(ValueError, msg=value):
                self.since()


class StallTests(HostedCase):
    def test_while_both_succeed_nothing_is_written(self):
        self.assertIsNone(self.step())
        self.assertEqual((self.ledger, self.raised), ([], []))

    def test_the_edge_of_the_limit(self):
        self.success(A, NOW - timedelta(seconds=H.LIMIT_S))
        self.step(0)
        self.assertEqual(self.kept("hosted"), [])
        self.chore = self.new()
        self.success(A, NOW - timedelta(seconds=H.LIMIT_S + 1))
        self.step()
        self.assertEqual(self.kept("hosted"), [{"stalled": {A: at(NOW - timedelta(seconds=H.LIMIT_S + 1))}}])
        self.assertEqual([c for c, _ in self.raised], [f"workflow {A}"])
        self.assertIn("09:29:59", self.raised[0][1])

    def test_it_is_told_once_also_after_a_restart_and_again_after_a_success(self):
        self.success(A, NOW - timedelta(hours=3))
        self.step()
        self.step()
        self.chore = self.new()
        self.step()
        self.assertEqual((self.kept("hosted"), len(self.raised)), ([{"stalled": STALL}], 1))
        self.success(A, self.api.now)
        self.step()
        self.assertEqual(self.kept("hosted")[-1], {"stalled": {}})
        self.step(180)
        self.step()
        self.assertEqual((len(self.kept("hosted")), len([c for c, _ in self.raised if c.endswith(A)])), (3, 2))

    def test_both_at_once_are_two(self):
        for name in H.FILES:
            self.success(name, NOW - timedelta(hours=3))
        self.step()
        self.assertEqual([c for c, _ in self.raised], [f"workflow {A}", f"workflow {B}"])
        self.assertEqual(len(self.kept("hosted")), 1)

    def test_the_second_one_is_told_alone_while_the_first_lasts(self):
        self.success(A, NOW - timedelta(hours=3))
        self.step()
        self.success(B, NOW - timedelta(hours=4))
        self.step()
        self.assertEqual([c for c, _ in self.raised], [f"workflow {A}", f"workflow {B}"])
        self.assertEqual(sorted(self.kept("hosted")[-1]["stalled"]), [A, B])

    def test_a_record_of_this_host_that_cannot_be_read_is_none(self):
        self.ledger = [Record("t", ME, "hosted", at(NOW), {"stalled": STALL}, schema=9, opaque=True)]
        self.success(A, NOW - timedelta(hours=3))
        self.step()
        self.assertEqual((len(self.kept("hosted")), len(self.raised)), (2, 1))

    def test_a_new_one_after_a_success_that_was_not_read_is_told(self):
        self.success(A, NOW - timedelta(hours=3))
        self.step(60 * 6)
        self.success(B, self.api.now)
        self.success(A, self.api.now - timedelta(hours=4))
        self.step()
        self.assertEqual((len(self.kept("hosted")), [c for c, _ in self.raised]), (2, [f"workflow {A}"] * 2))

    def test_another_hosts_stall_is_not_this_ones(self):
        self.theirs = [Record("t", OTHER, "hosted", at(NOW), {"stalled": STALL})]
        self.success(A, NOW - timedelta(hours=3))
        self.step()
        self.assertEqual((len(self.kept("hosted")), len(self.raised)), (1, 1))

    def test_a_host_that_does_not_conduct_tells_a_stall(self):
        self.holds = False
        self.success(A, NOW - timedelta(hours=3))
        self.step()
        self.assertEqual(len(self.raised), 1)

    def test_under_halt_the_record_is_there_once_and_the_issue_is_tried_again(self):
        self.refuse = True
        self.success(A, NOW - timedelta(hours=3))
        self.step(0)
        asked = len(self.api.asked)
        for _ in range(3):
            self.step(0)
        self.assertEqual((len(self.kept("hosted")), len(self.raised), len(self.api.asked)), (1, 4, asked))
        self.refuse = False
        self.step(0)
        self.step(0)
        self.assertEqual(len(self.raised), 5)

    def test_one_that_lasts_past_midnight_is_told_when_halt_ends(self):
        self.refuse = True
        self.success(A, NOW - timedelta(hours=3))
        for name in (B,):
            self.success(name, NOW + timedelta(days=2))
        self.step(60 * 14)
        self.step()
        self.refuse, before = False, len(self.raised)
        self.step()
        self.assertEqual([c for c, _ in self.raised[before:]], [f"workflow {A}"])

    def test_one_that_ended_is_not_told_later(self):
        self.refuse = True
        self.success(A, NOW - timedelta(hours=3))
        self.step()
        self.success(A, self.api.now)
        self.step()
        self.refuse, before = False, len(self.raised)
        self.step()
        self.assertEqual(self.raised[before:], [])

    def test_a_file_that_is_not_there_yet_is_no_stall(self):
        for name in H.FILES:
            del self.api.answers[f"repos/{DOCS}/actions/workflows/{name}/runs?status=success&branch=master&per_page=1"]
        self.assertIsNone(self.step())
        self.assertEqual((self.ledger, self.raised), ([], []))

    def test_a_repository_that_is_not_seen_is_a_fault_told_at_each_step(self):
        self.api.answers[f"repos/{DOCS}"] = 404
        self.assertIn(f"{DOCS}: ", self.step(1))
        asked = len(self.api.asked)
        self.assertIsNotNone(self.step(1))
        self.assertEqual((len(self.api.asked), self.ledger), (asked, []))
        self.api.answers[f"repos/{DOCS}"] = {"default_branch": "master"}
        self.mono += 900
        self.assertIsNone(self.step())

    def test_every_fifteen_minutes(self):
        self.step(14)
        asked = len(self.api.asked)
        self.step(1)
        self.assertEqual(len(self.api.asked), asked)
        self.step()
        self.assertGreater(len(self.api.asked), asked)

    def test_a_record_that_cannot_be_written_is_tried_again_and_told(self):
        self.success(A, NOW - timedelta(hours=3))
        write, self.chore._record = self.chore._record, lambda kind, body: (_ for _ in ()).throw(OSError("no clone"))
        self.assertIn("no clone", self.step())
        self.assertEqual(self.raised, [])
        self.chore._record = write
        self.assertIsNone(self.step())
        self.assertEqual((len(self.kept("hosted")), len(self.raised)), (1, 1))


class CostTests(HostedCase):
    def test_each_verdict_is_counted_once(self):
        self.inputs(2)
        self.verdicts((2, "2026-12-13T11:00:00Z", 1.25), (1, "2026-12-13T10:00:00Z", 0.5))
        self.step()
        self.step()
        self.assertEqual(self.kept("reviews"), [{"day": "2026-12-13", "inputs": 2, "cap": 40, "usd": 1.75}])
        self.assertEqual(sorted(self.downloaded), [1, 2])
        self.assertEqual([p.name for p in self.home.iterdir() if p.name.startswith("verdict-")], [])

    def test_a_day_with_nothing_has_no_record(self):
        self.step()
        self.assertEqual(self.kept("reviews"), [])

    def test_a_new_conductor_reads_the_day_again_and_writes_nothing_new(self):
        self.inputs(1)
        self.verdicts((1, "2026-12-13T10:00:00Z", 0.5))
        self.step()
        self.theirs, self.ledger = [replace(r, host=OTHER) for r in self.ledger], []
        State(self.home).remove(H.BOOK)
        self.chore = self.new()
        self.step()
        self.assertEqual((self.kept("reviews"), self.downloaded), ([], [1, 1]))

    def test_a_kill_before_the_record_heals(self):
        self.inputs(1)
        self.verdicts((1, "2026-12-13T10:00:00Z", 0.5))
        self.step()
        self.ledger = []
        self.chore = self.new()
        self.step()
        self.assertEqual((len(self.kept("reviews")), self.downloaded), (1, [1]))

    def test_a_record_that_fails_at_the_change_of_day_loses_no_cost(self):
        self.inputs(1)
        self.verdicts((1, "2026-12-13T10:00:00Z", 0.5))
        self.step(60 * 12 + 5)
        self.inputs(1, day="2026-12-14")
        self.verdicts((3, "2026-12-14T00:01:00Z", 4), (2, "2026-12-13T23:58:00Z", 2), (1, "2026-12-13T10:00:00Z", 0.5))
        for name in H.FILES:
            self.success(name, self.api.now)
        write = self.chore._record
        for fails in (1, 2):              # the first day's record, then the second's
            left = [fails]

            def some(kind, body):
                left[0] -= 1
                if not left[0]:
                    raise OSError("no clone")
                write(kind, body)
            self.chore._record = some
            self.assertIn("no clone", self.step())
            self.chore = self.new()
        self.assertIsNone(self.step())
        self.assertEqual([(b["day"], b["usd"]) for b in self.kept("reviews")], [("2026-12-13", 0.5), ("2026-12-13", 2.5), ("2026-12-14", 4)])

    def test_a_cost_with_no_input_counted_is_recorded(self):
        self.inputs(0)
        self.verdicts((1, "2026-12-13T00:01:00Z", 1))
        self.step(60 * 12 + 5)
        self.verdicts((2, "2026-12-13T23:58:00Z", 2), (1, "2026-12-13T00:01:00Z", 1))
        for name in H.FILES:
            self.success(name, self.api.now)
        self.step()
        self.assertEqual([(b["day"], b["usd"]) for b in self.kept("reviews")], [("2026-12-13", 1), ("2026-12-13", 3)])

    def test_the_first_cost_of_a_day_that_is_over_is_recorded_alone(self):
        State(self.home).write(H.BOOK, {"schema": 1, "runs": {"1": ["2026-12-12", None]}})
        self.verdicts((2, "2026-12-12T23:58:00Z", 2))
        self.step()
        self.step()
        self.assertEqual(self.kept("reviews"), [{"day": "2026-12-12", "usd": 2}])

    def test_a_day_whose_files_expired_keeps_its_cost(self):
        State(self.home).write(H.BOOK, {"schema": 1, "runs": {"1": ["2026-12-01", 1]}})
        self.theirs = [Record("t", OTHER, "reviews", "2026-12-01T23:00:00Z", {"day": "2026-12-01", "inputs": 9, "cap": 40, "usd": 30})]
        self.verdicts(self.artifact(2, "2026-12-01T10:00:00Z", expired=True))
        self.step()
        self.assertEqual(self.kept("reviews"), [])

    def test_another_hosts_clock_ahead_writes_no_record_at_each_reading(self):
        self.cap = 2
        self.theirs = [Record("t", OTHER, "reviews", at(NOW + timedelta(hours=3)), {"day": "2026-12-13", "inputs": 1, "cap": 2, "usd": 0})]
        self.inputs(2)
        for _ in range(4):
            self.step()
        self.assertEqual((len(self.kept("reviews")), len(self.raised)), (1, 1))
        self.inputs(3)
        self.step()
        self.assertEqual((len(self.kept("reviews")), len(self.raised)), (2, 1))

    def test_a_late_verdict_is_added_to_its_own_day(self):
        self.cap = 2
        self.inputs(1)
        self.verdicts((1, "2026-12-13T10:00:00Z", 0.5))
        self.step(60 * 12 + 5)
        self.inputs(2, day="2026-12-14")
        self.verdicts((3, "2026-12-14T00:01:00Z", 4), (2, "2026-12-13T23:58:00Z", 2), (1, "2026-12-13T10:00:00Z", 0.5))
        for name in H.FILES:
            self.success(name, self.api.now)
        self.step()
        self.assertEqual(self.kept("reviews")[1:], [{"day": "2026-12-13", "inputs": 1, "cap": 2, "usd": 2.5},
                                                    {"day": "2026-12-14", "inputs": 2, "cap": 2, "usd": 4}])
        self.assertEqual([c for c, _ in self.raised], ["review-cap 2026-12-14"])
        self.step()
        self.step()
        self.assertEqual((len(self.kept("reviews")), self.downloaded), (3, [1, 3, 2]))
        self.assertEqual(set(State(self.home).read(H.BOOK)["runs"]), {"3"})

    def test_what_is_not_counted(self):
        self.inputs(1)
        row = self.artifact
        self.verdicts(row(1, "2026-12-13T10:00:00Z", branch="other"), row(2, "2026-12-13T10:00:00Z", repo=6),
                      row(3, "2026-12-13T10:00:00Z", expired=True), {**row(4, "2026-12-13T10:00:00Z"), "workflow_run": None},
                      row(5, "2026-12-12T23:59:59Z"))
        self.step()
        self.assertEqual((self.downloaded, self.kept("reviews")[0]["usd"]), ([], 0))

    def test_one_with_no_cost_is_not_read_twice(self):
        self.inputs(4)
        self.verdicts((5, "2026-12-13T10:00:00Z", 1), (4, "2026-12-13T10:00:00Z", None), (3, "2026-12-13T10:00:00Z", 1), (2, "2026-12-13T10:00:00Z", 1),
                      (1, "2026-12-13T10:00:00Z", 1))
        self.files.update({1: "{", 2: None, 3: json.dumps({"usd": True}), 5: json.dumps({"reasons": []})})
        self.assertIsNone(self.step())
        self.assertIsNone(self.step())
        self.assertEqual((self.downloaded, self.kept("reviews")[0]["usd"]), ([5, 4, 3, 2, 1], 0))

    def test_a_cost_that_is_no_number_of_money_leaves_both_readings_whole(self):
        self.success(A, NOW - timedelta(hours=3))
        self.inputs(1)
        self.verdicts((1, "2026-12-13T10:00:00Z", 1))
        self.files[1] = '{"usd": 1' + "0" * 400 + "}"
        self.assertIsNone(self.step())
        self.assertEqual((len(self.kept("hosted")), self.kept("reviews")[0]["usd"]), (1, 0))

    def test_a_download_with_no_answer_leaves_the_stall_whole(self):
        self.success(A, NOW - timedelta(hours=3))
        self.inputs(1)
        self.verdicts((1, "2026-12-13T10:00:00Z", 1))
        self.no_download = True
        self.assertIsNotNone(self.step())
        self.assertEqual((len(self.kept("hosted")), self.kept("reviews")), (1, []))
        self.no_download = False
        self.assertIsNone(self.step())
        self.assertEqual(self.kept("reviews")[0]["usd"], 1)

    def test_runs_with_no_answer_leave_the_cost_whole(self):
        self.api.answers[f"repos/{DOCS}/actions/workflows/{A}/runs?status=success&branch=master&per_page=1"] = 502
        self.inputs(1)
        self.assertIsNotNone(self.step())
        self.assertEqual((self.kept("hosted"), len(self.kept("reviews"))), ([], 1))

    def test_a_book_that_cannot_be_read_is_none(self):
        for book in ({"schema": 2, "runs": {"1": ["2026-12-13", 1]}}, {"schema": 1, "runs": []}, {"schema": 1, "runs": {"1": ["2026-12-13", "x"]}}, {"schema": 1, "runs": {"1": 5}}):
            State(self.home).write(H.BOOK, book)
            self.assertEqual(H.book_of(State(self.home)), {}, book)


class CapTests(HostedCase):
    def test_the_cap_is_told_once_a_day(self):
        self.inputs(39)
        self.step()
        self.assertEqual(self.raised, [])
        self.inputs(40)
        self.step()
        self.step()
        self.assertEqual([c for c, _ in self.raised], ["review-cap 2026-12-13"])
        self.assertEqual([b["inputs"] for b in self.kept("reviews")], [39, 40])

    def test_another_hosts_record_tells_none(self):
        self.theirs = [Record("t", OTHER, "reviews", at(NOW), {"day": "2026-12-13", "inputs": 40, "cap": 40, "usd": 0})]
        self.inputs(40)
        self.step()
        self.inputs(41)
        self.step()
        self.assertEqual((self.raised, len(self.kept("reviews"))), ([], 1))

    def test_a_host_that_does_not_conduct_reads_and_writes_none(self):
        self.holds = False
        self.inputs(40)
        self.step()
        self.assertEqual((self.ledger, self.raised, [p for p in self.api.asked if "artifacts" in p]), ([], [], []))

    def test_a_lease_lost_during_the_reading_writes_nothing(self):
        self.inputs(40)
        looks = iter([True, False])
        self.chore._holds = lambda: next(looks)
        self.assertIsNone(self.step())
        self.assertEqual((self.ledger, self.raised), ([], []))

    def test_under_halt_it_is_told_when_halt_ends_that_day(self):
        self.refuse = True
        self.inputs(40)
        self.step()
        self.step()
        self.refuse, before = False, len(self.raised)
        self.step()
        self.step()
        self.assertEqual([c for c, _ in self.raised[before:]], ["review-cap 2026-12-13"])

    def test_a_day_that_is_over_is_not_told(self):
        self.refuse = True
        self.inputs(40)
        self.step(60 * 13)
        for name in H.FILES:
            self.success(name, self.api.now)
        self.step()
        self.refuse, before = False, len(self.raised)
        self.step()
        self.assertEqual(self.raised[before:], [])


    def test_a_day_that_is_over_is_not_told_by_a_host_that_lost_the_lease(self):
        self.refuse = True
        self.inputs(40)
        self.step(60 * 13)
        self.holds = False
        for name in H.FILES:
            self.success(name, self.api.now)
        self.refuse, before = False, len(self.raised)
        self.step()
        self.assertEqual(self.raised[before:], [])


class ThreadTests(HostedCase):
    def test_a_start_that_fails_is_tried_at_the_next_step(self):
        holds = self.chore._holds
        self.chore._holds = lambda: 1 / 0
        with self.assertRaises(ZeroDivisionError):
            self.step(0)
        self.chore._holds = holds
        self.success(A, NOW - timedelta(hours=3))
        self.step(0)
        self.assertEqual(len(self.raised), 1)

    def test_a_reading_that_takes_long_holds_no_step(self):
        flight = Future()
        self.chore._run = lambda work: flight
        self.assertIsNone(self.step())
        self.assertIsNone(self.step())
        flight.set_exception(ValueError("cut"))
        self.assertIn("cut", self.step())


class StatusTests(unittest.TestCase):
    def test_the_newest_record_of_all_hosts_counts(self):
        rows = {ME: [record(ME, "hosted", 60, {"stalled": STALL})]}
        self.assertEqual(H.lines(rows[ME]), [f"{A} no success since 12-13 09:00"])
        self.assertIn(f"{A} no success since 12-13 09:00", lines(FakeView(records=rows)))
        self.assertEqual(H.lines(rows[ME] + [record(OTHER, "hosted", 30, {"stalled": {}})]), [])
        self.assertEqual(len(H.lines(rows[ME] + [record(OTHER, "hosted", 90, {"stalled": {}})])), 1)

    def test_what_is_no_such_record_shows_nothing(self):
        for body in ({}, {"stalled": []}, {"stalled": {A: 5}}, {"stalled": {A: "x"}}):
            self.assertEqual(H.lines([record(ME, "hosted", 60, body)]), [], body)

    def test_the_cost_of_today_joins_the_spend(self):
        day = THEN.strftime("%Y-%m-%d")
        spend = record(ME, "spend", 60, {"day": day, "usd": 61, "ceiling": 50})
        reviews = record(ME, "reviews", 60, {"day": day, "inputs": 2, "cap": 40, "usd": 3.2})
        old = record(ME, "reviews", 30, {"day": "2026-11-29", "inputs": 2, "cap": 40, "usd": 9})
        self.assertIn("spend $64/$200 today, $3 reviews", lines(FakeView(records={ME: [spend, reviews, old]})))
        self.assertIn("spend $61/$200 today", lines(FakeView(records={ME: [spend, old]})))
        self.assertIsNone(_spend_line([None], 3.0))


if __name__ == "__main__":
    unittest.main()
