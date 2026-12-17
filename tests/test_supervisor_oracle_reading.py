"""What a host does to read the oracle: its answers from the clones under the home and from GitHub,
the fetch of the upstream's refs, and the regression signal from the records."""

import tempfile
import unittest
from dataclasses import replace
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

from tests.support import discard, git
from tests.test_effects_kinds import FakeApi
from tests.test_oracle_brake import DAY, SOAK, at, defect
from tests.test_oracle_read import FULL, ReadCase, commit

from commands.protections import Answer
from ledger import gitcmd
from ledger.lease import NotHolder
from ledger.records import Record
from oracle.read import Reading
from oracle import signals as S
from oracle.signals import Repo
from supervisor import oracle_reading as R
from supervisor.cycle import SAME
from supervisor.oracle_reading import RETRY_S, HostAnswers, Oracle

PULLS = f"repos/{FULL}/commits/{'a' * 40}/pulls"
COMMITS = f"repos/{FULL}/pulls/7/commits?per_page=100&page=1"


class HostAnswersTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.home)
        self.clone = self.home / "repos" / "vadgr"
        git(self.home, "init", "-q", "-b", "master", str(self.clone))
        git(self.clone, "commit", "-q", "--allow-empty", "-m", "first")
        self.api = FakeApi()
        self.host = HostAnswers(self.home, self.api)
        self.host.repos["vadgr"] = Repo("vadgr", FULL, "refs/heads/master", "refs/tags/", "master")

    def test_git_is_asked_in_the_products_clone_under_the_home(self):
        run = self.host.git("vadgr", "rev-parse", "HEAD")
        self.assertEqual((run.code, run.out.strip()), (0, git(self.clone, "rev-parse", "HEAD").stdout.strip()))
        self.assertEqual(self.host.git("vadgr", "rev-parse", "--verify", "--quiet", "nothing^{commit}").code, 1)

    def test_git_is_given_the_one_time_out(self):
        with mock.patch.object(gitcmd, "run", wraps=gitcmd.run) as run:
            self.host.git("vadgr", "rev-parse", "HEAD")
        self.assertEqual(run.call_args.kwargs["timeout"], 600)

    def test_a_failed_git_says_why(self):
        run = self.host.git("vadgr", "log", "no-such-ref")
        self.assertNotEqual(run.code, 0)
        self.assertIn("no-such-ref", run.err)

    def test_each_answer_is_held_by_its_own_repository(self):
        self.host.repos["vadgr-mobile"] = Repo("vadgr-mobile", "MONTBRAIN/vadgr-mobile", "refs/heads/main", "refs/tags/", "main")
        mobile = f"repos/MONTBRAIN/vadgr-mobile/commits/{'b' * 40}/pulls"
        self.api.answers[mobile] = [{"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "main"}}]
        self.api.answers[PULLS] = [{"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "main"}}]
        for _ in range(2):
            self.host.get(mobile)
            self.host.get(PULLS)
        self.assertEqual((self.api.asked.count(mobile), self.api.asked.count(PULLS)), (1, 2))

    def test_a_git_that_gives_no_exit_code_is_no_answer(self):
        for error in (gitcmd.GitTimeout(("log",), None, "no answer in 600 s"), FileNotFoundError("git")):
            with self.subTest(error=error), mock.patch.object(gitcmd, "run", side_effect=error):
                with self.assertRaises(ValueError):
                    self.host.git("vadgr", "log")
        with self.assertRaises(ValueError):
            self.host.git("missing", "log")

    def test_an_answer_that_never_changes_is_asked_once_per_process(self):
        self.api.answers[COMMITS] = [{"sha": "a" * 40}]
        self.api.answers[PULLS] = [{"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "master"}}]
        for _ in range(2):
            self.assertEqual(self.host.get(COMMITS).body, [{"sha": "a" * 40}])
            self.assertEqual(self.host.get(PULLS).status, 200)
        self.assertEqual((self.api.asked.count(COMMITS), self.api.asked.count(PULLS)), (1, 1))

    def test_a_200_that_cannot_be_read_is_asked_again(self):
        self.api.answers[COMMITS] = None
        with mock.patch.object(self.api, "get", wraps=lambda path: Answer(200, None, {})) as get:
            self.host.get(COMMITS)
            self.host.get(COMMITS)
        self.assertEqual(get.call_count, 2)

    def test_any_other_answer_is_asked_each_time(self):
        cases = [(PULLS, []), (PULLS, [{"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "other"}}]),
                 (COMMITS, 502), (f"repos/{FULL}/releases/tags/v1.0.0", {"published_at": "x"})]
        for path, answer in cases:
            with self.subTest(path=path, answer=answer):
                self.api.asked.clear()
                self.api.answers[path] = answer
                self.host.get(path)
                self.host.get(path)
                self.assertEqual(self.api.asked.count(path), 2)
                del self.api.answers[path]


class RegressionTests(unittest.TestCase):
    RELEASES = {(FULL, "0.7.0"): "2026-12-08T00:00:00Z", (FULL, "0.8.0"): "2026-12-12T00:00:00Z"}

    def records(self, second="fail", definition="d1", platform="linux", released=True, extra=()):
        item = lambda name, minor, state: {"item": name, "epoch": 1, "state": state, "head": name * 40, "from": "", "why": "",
                                           "phase": 4, "iteration": 1, "repo": FULL, "minor": minor}
        cell = lambda name, result, plat, d, q: {"item": name, "platform": plat, "head": name * 40, "qualified": q,
                                                 "cells": {"A1": {"result": result}}, "definitions": {"A1": d}}
        rows = [("item", item("a", "0.7.0", "released")), ("cell", cell("a", "pass", "linux", "d1", "qa")),
                ("item", item("b", "0.8.0", "released" if released else "merged")),
                ("cell", cell("b", second, platform, definition, "qb")), *extra]
        return [Record(f"h1-{n}", "h1", kind, "2026-12-05T00:00:00Z", body) for n, (kind, body) in enumerate(rows)]

    def test_pass_then_fail_on_two_released_versions_counts(self):
        (one,) = R.regressions(self.records(), self.RELEASES)
        self.assertEqual((one.minor, one.at, one.source, one.commits), ("0.8.0", "2026-12-12T00:00:00Z", "regression:b:linux:A1", frozenset({"b" * 40})))

    def test_a_changed_definition_another_platform_or_an_unreleased_item_does_not(self):
        for case in (dict(definition="d2"), dict(platform="windows"), dict(released=False)):
            self.assertEqual(R.regressions(self.records(**case), self.RELEASES), [], case)

    def test_an_older_tree_or_a_fail_then_pass_on_one_tree_does_not(self):
        newer = ("cell", {"item": "b", "platform": "linux", "head": "c" * 40, "qualified": "qc", "cells": {"A1": {"result": "pass"}},
                          "definitions": {"A1": "d1"}})
        self.assertEqual(R.regressions(self.records(extra=[newer]), self.RELEASES), [])
        again = ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qb", "cells": {"A1": {"result": "pass"}},
                          "definitions": {"A1": "d1"}})
        self.assertEqual(R.regressions(self.records(extra=[again]), self.RELEASES), [])
        other_cell = ("cell", {"item": "b", "platform": "linux", "head": "c" * 40, "qualified": "qc", "cells": {"A2": {"result": "pass"}},
                               "definitions": {"A2": "d1"}})
        self.assertEqual(R.regressions(self.records(extra=[other_cell]), self.RELEASES), [])

    def test_the_newest_result_is_by_the_time_it_was_written_and_not_by_the_order_of_hosts(self):
        rows = self.records(second="pass")
        # A second host wrote a failing result of an older tree earlier; its file comes later.
        older = Record("h2-0", "h2", "cell", "2026-12-04T00:00:00Z", {
            "item": "b", "platform": "linux", "head": "c" * 40, "qualified": "qold", "cells": {"A1": {"result": "fail"}},
            "definitions": {"A1": "d1"}})
        self.assertEqual(R.regressions([*rows, older], self.RELEASES), [])

    def test_a_clock_that_goes_back_makes_no_result_of_a_host_older(self):
        again = Record("h1-9", "h1", "cell", "2026-12-04T00:00:00Z", {
            "item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qb", "cells": {"A1": {"result": "pass"}},
            "definitions": {"A1": "d1"}})
        self.assertEqual(R.regressions([*self.records(), again], self.RELEASES), [])

    def test_a_result_that_cannot_be_read_is_left_out(self):
        broken = [("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qb", "cells": {"A2": "pass"},
                            "definitions": {}}),
                  ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qz", "cells": {"A1": {"result": "pass"}},
                            "definitions": None}),
                  ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qz", "cells": "fail", "definitions": {}})]
        (one,) = R.regressions(self.records(extra=broken), self.RELEASES)
        self.assertEqual(one.source, "regression:b:linux:A1")

    def test_the_start_is_the_signals_start_when_it_reads(self):
        early = {**self.RELEASES, (FULL, "0.8.0"): "2026-12-04T23:59:59Z"}
        with mock.patch.object(S, "START", "2026-12-01T00:00:00Z"):
            (one,) = R.regressions(self.records(), early)
        self.assertEqual(one.at, "2026-12-04T23:59:59Z")

    def test_a_regression_released_before_the_start_is_none(self):
        early = {**self.RELEASES, (FULL, "0.8.0"): "2026-12-04T23:59:59Z"}
        self.assertEqual(R.regressions(self.records(), early), [])


class RegressionReadingTests(ReadCase):
    def records(self):
        def item(name, minor):
            return {"item": name, "epoch": 1, "state": "released", "head": name * 40, "from": "", "why": "", "phase": 4,
                    "iteration": 1, "repo": FULL, "minor": minor}

        def cell(name, result):
            return {"item": name, "platform": "linux", "head": name * 40, "qualified": "q" + name,
                    "cells": {"A1": {"result": result}}, "definitions": {"A1": "d1"}}

        rows = [("item", item("a", "0.7.0")), ("cell", cell("a", "pass")), ("item", item("b", "0.8.0")), ("cell", cell("b", "fail"))]
        return [Record(f"h1-{n}", "h1", kind, "2026-12-05T00:00:00Z", body) for n, (kind, body) in enumerate(rows)]

    def test_a_release_not_published_gives_no_regression_and_no_error(self):
        self.api.answers[f"repos/{FULL}/releases/tags/v0.7.0"] = {"published_at": "2026-12-08T00:00:00Z"}
        reading = self.read(self.records())
        self.assertNotIn("regression", [k for d in reading.defects for k in d.kinds])

    def test_an_item_of_another_repository_is_not_read_for_this_one(self):
        rows = self.records()
        rows[2] = Record("h1-2", "h1", "item", "2026-12-05T00:00:00Z", {**rows[2].body, "repo": "MONTBRAIN/other", "minor": "0.9.9"})
        self.read(rows)
        self.assertFalse(any("releases/tags/v0.9.9" in p for p in self.api.asked))

    def test_records_none_reads_no_regression(self):
        for minor, at in (("0.7.0", "2026-12-08T00:00:00Z"), ("0.8.0", "2026-12-12T00:00:00Z")):
            self.api.answers[f"repos/{FULL}/releases/tags/v{minor}"] = {"published_at": at}
        self.assertIn("regression:b:linux:A1", [d.key for d in self.read(self.records()).defects])
        asked = len(self.api.asked)
        reading = self.read(None)
        self.assertNotIn("regression", [k for d in reading.defects for k in d.kinds])
        self.assertFalse(any("releases/tags/v0.8.0" in p for p in self.api.asked[asked:]))


class HostReadingTests(ReadCase):
    def test_the_default_branch_is_the_one_github_gives(self):
        self.api.answers[f"repos/{FULL}"] = {"default_branch": "trunk"}
        with self.assertRaisesRegex(ValueError, "cannot be fetched"):
            self.read()

    def test_a_default_branch_that_is_not_a_word_is_refused(self):
        for given in (5, "", None, ["master"]):
            with self.subTest(given=given):
                self.api.answers[f"repos/{FULL}"] = {"default_branch": given}
                with self.assertRaisesRegex(ValueError, "default branch"):
                    self.read()

    def test_a_plan_that_cannot_be_judged_is_no_reading(self):
        with mock.patch.object(R, "plan_at_tip", side_effect=R.Unjudged("no plan")):
            with self.assertRaisesRegex(ValueError, "no plan"):
                self.read()

    def test_a_patch_log_that_cannot_be_read_is_no_reading(self):
        docs = self.tmp / "docs"
        git(docs, "rm", "-q", "general/PATCHES.md")
        git(docs, "commit", "-q", "-m", "no log")
        with self.assertRaisesRegex(ValueError, "PATCHES.md cannot be read"):
            self.read()

    def test_the_patch_log_is_read_at_the_one_path_the_oracle_names(self):
        import oracle.read
        self.assertEqual(oracle.read.PATCH_LOG, "general/PATCHES.md")
        self.assertIs(R.PATCH_LOG, oracle.read.PATCH_LOG)
        self.assertNotIn("PATCHES.md", Path(R.__file__).read_text(encoding="utf-8"))
        with mock.patch.object(R, "PATCH_LOG", "general/ELSEWHERE.md"):
            with self.assertRaisesRegex(ValueError, "ELSEWHERE.md cannot be read"):
                self.read()

    def test_a_fetched_product_is_known_to_the_answers(self):
        host = HostAnswers(self.home, self.api)
        repo = R.fetched(self.home, host, FULL)
        self.assertEqual(host.repos, {"vadgr": repo})

    def test_one_set_of_answers_asks_what_never_changes_once_across_readings(self):
        host = HostAnswers(self.home, self.api)
        settings = {"docs": "MONTBRAIN/vadgr-docs", "products": [FULL]}
        for _ in range(2):
            R.read(self.home, settings, host, None, "2026-12-20T00:00:00Z")
        self.assertEqual(self.api.asked.count(f"repos/{FULL}/commits/{self.tagged}/pulls"), 1)


class TagTests(ReadCase):
    def test_only_the_upstreams_tags_are_read_into_the_private_refs(self):
        reading = self.read()
        self.assertEqual(self.private(), {"v0.9.0"})
        self.assertEqual([d.key for d in reading.defects], ["patch:v0.9.0"])
        self.assertFalse(any("v9.9.9" in p or "v8.8.8" in p for p in self.api.asked))

    def test_a_tag_deleted_upstream_is_pruned(self):
        later = commit(self.up, {"src/a.rs": "2"})
        git(self.up, "tag", "v0.9.1")
        self.untimed("v0.9.1", later)
        self.assertEqual({d.key for d in self.read().defects}, {"patch:v0.9.0", "patch:v0.9.1"})
        git(self.up, "tag", "-d", "v0.9.1")
        reading = self.read()
        self.assertEqual(self.private(), {"v0.9.0"})
        self.assertEqual([d.key for d in reading.defects], ["patch:v0.9.0"])


def done(work) -> Future:
    """The reading run at once, so a step sees it finished."""
    future = Future()
    try:
        future.set_result(work())
    except Exception as exc:
        future.set_exception(exc)
    return future


class ChoreTests(unittest.TestCase):
    def setUp(self):
        self.written, self.raised, self.records, self.seen = [], [], [], []
        self.now = at(DAY)
        self.reading = Reading((defect(0, "0.7.8"),), (), self.now)
        self.holds, self.fail_raise, self.clock = True, False, [0.0]
        self.fail_record = self.fail_records = None
        self.run = done

        def record(kind, body):
            if self.fail_record is not None:
                raise self.fail_record
            self.written.append((kind, body))
            self.records.append(Record(f"r{len(self.records)}", "h", kind, "", {**body, "lease": [1, len(self.records)]}))

        def records():
            if self.fail_records is not None:
                raise self.fail_records
            return list(self.records)

        def raise_it(condition, why):
            if self.fail_raise:
                raise RuntimeError("no issue")
            self.raised.append(condition)

        def reading(first_seen):
            self.seen.append(first_seen)
            if isinstance(self.reading, Exception):
                raise self.reading
            return self.reading

        self.oracle = Oracle(record=record, records=records, reading=reading,
                             constants=lambda: {"oracle_events_freeze": 2, "evidence_soak_attended_s": SOAK},
                             holds=lambda: self.holds() if callable(self.holds) else self.holds, raise_it=raise_it,
                             monotonic=lambda: self.clock[0], now=lambda: self.now, interval_s=3600,
                             run=lambda work: self.run(work))

    def step(self):
        self.clock[0] += 3600
        return self.oracle.step()

    def kinds(self):
        return [k for k, _ in self.written]

    def test_each_defect_is_recorded_and_reported_once_and_the_first_reading_writes_the_brake(self):
        self.assertIsNone(self.step())
        self.assertEqual(self.kinds(), ["defect", "brake"])
        self.assertEqual(self.written[1][1]["state"], "off")
        self.assertEqual(self.raised, ["defect vadgr revert:0"])
        self.step()
        self.assertEqual((self.kinds(), self.raised), (["defect", "brake"], ["defect vadgr revert:0"]))

    def test_a_defect_that_changes_is_recorded_again_and_not_reported_again(self):
        self.step()
        self.reading = Reading((defect(0, "0.7.9", key="revert:0"),), (), self.now)
        self.step()
        self.assertEqual(self.kinds(), ["defect", "brake", "defect"])
        self.assertEqual(self.raised, ["defect vadgr revert:0"])

    def test_the_same_patch_tag_of_two_repositories_is_two_defects_each_recorded_once(self):
        one = defect(0, "0.6.1", key="patch:v0.6.1")
        self.reading = Reading((one,), (), self.now)
        self.step()
        self.reading = Reading((one, replace(one, repo="vadgr-mobile")), (), self.now)
        self.step()
        self.step()
        self.assertEqual([b["repo"] for k, b in self.written if k == "defect"], ["vadgr", "vadgr-mobile"])
        self.assertEqual([r for r in self.raised if r.startswith("defect")],
                         ["defect vadgr patch:v0.6.1", "defect vadgr-mobile patch:v0.6.1"])

    def test_a_defect_with_one_more_source_is_recorded_again(self):
        self.step()
        (one,) = self.reading.defects
        self.reading = Reading((replace(one, sources=(*one.sources, "revert:more")),), (), self.now)
        self.step()
        self.assertEqual((self.kinds(), self.raised), (["defect", "brake", "defect"], ["defect vadgr revert:0"]))

    def test_a_trip_writes_the_brake_and_escalates_once(self):
        self.reading = Reading((defect(0, "0.7.8"), defect(DAY / 2, "0.7.8")), (), self.now)
        self.step()
        self.assertEqual(self.written[-1], ("brake", {"state": "on", "tripped_at": at(DAY / 2), "lifts_after": at(DAY / 2 + SOAK),
                                                      "minors": ["vadgr 0.7.8"]}))
        self.assertEqual(self.raised.count("brake"), 1)
        self.step()
        self.assertEqual(self.raised.count("brake"), 1)
        self.assertEqual(self.kinds().count("brake"), 1)

    def test_a_brake_is_written_again_when_only_its_minors_or_only_its_lift_change(self):
        two = (defect(0, "0.7.8"), defect(DAY / 2, "0.7.8"))
        self.reading = Reading(two, (), self.now)
        self.step()
        # The same time as the defect it tripped at, so neither the trip nor the lift moves.
        self.reading = Reading((*two, defect(DAY / 2, "0.7.9", key="revert:z")), (), self.now)
        self.step()
        self.assertEqual([b["minors"] for k, b in self.written if k == "brake"], [["vadgr 0.7.8"], ["vadgr 0.7.8", "vadgr 0.7.9"]])
        # A later defect of a minor already braked moves only the lift.
        self.reading = Reading((*two, defect(DAY / 2, "0.7.9", key="revert:z"), defect(DAY, "0.7.9", key="revert:y")), (), self.now)
        self.step()
        brakes = [b for k, b in self.written if k == "brake"]
        self.assertEqual([(b["tripped_at"], b["lifts_after"]) for b in brakes[1:]], [(at(DAY / 2), at(DAY / 2 + SOAK)), (at(DAY / 2), at(DAY + SOAK))])

    def test_a_brake_that_cannot_be_read_is_written_anew(self):
        # Every reader takes it as none, and the verifying job releases nothing: only a new one heals it.
        self.records.append(Record("old", "h", "brake", "", {"state": "on", "minors": [1], "lease": [9, 9]}))
        self.assertIsNone(self.step())
        self.assertEqual(self.kinds(), ["defect", "brake"])

    def test_an_untimed_tag_is_reported_once(self):
        self.reading = Reading((), (("vadgr", "v0.4.11"),), self.now)
        self.step()
        self.step()
        self.assertEqual(self.raised, ["untimed-tag vadgr v0.4.11"])

    def test_an_untimed_tag_counts_from_the_first_reading_that_saw_it(self):
        self.reading = Reading((), (("vadgr", "v0.4.11"),), "2027-01-02T00:00:00Z")
        self.step()
        self.reading = Reading((), (("vadgr", "v0.4.11"), ("vadgr", "v0.4.12")), "2027-01-02T01:00:00Z")
        self.step()
        self.step()
        self.assertEqual(self.seen, [{}, {("vadgr", "v0.4.11"): "2027-01-02T00:00:00Z"},
                                     {("vadgr", "v0.4.11"): "2027-01-02T00:00:00Z", ("vadgr", "v0.4.12"): "2027-01-02T01:00:00Z"}])

    def test_a_failing_reading_writes_nothing_and_gives_its_reason_until_one_succeeds(self):
        self.reading = ValueError("PLANS.md cannot be read")
        for _ in range(3):
            self.assertIn("PLANS.md cannot be read", self.step())
        self.assertEqual((self.written, self.raised), ([], []))      # the cycle tells of what lasts
        self.reading = Reading((), (), self.now)
        self.assertIsNone(self.step())

    def test_a_reading_that_ends_while_the_lease_is_away_is_dropped(self):
        from concurrent.futures import Future
        pending = Future()
        self.run = lambda work: pending
        self.step()
        self.holds = False
        pending.set_result(Reading((), (), self.now))     # a late result with no defect
        self.step()
        self.holds, self.run = True, done
        self.step()
        self.assertEqual(self.kinds(), ["defect", "brake"])   # the fresh reading, not the late one

    def test_an_untimed_tags_first_time_is_taken_from_its_defect_record_after_a_restart(self):
        self.records.append(Record("old", "h", "defect", "", {"key": "patch:v0.4.11", "repo": "vadgr", "minors": ["0.4.11"],
                                                             "at": at(5), "weight": 1, "kinds": ["patch"],
                                                             "sources": ["patch:v0.4.11"], "lease": [1, 0]}))
        self.step()
        self.assertEqual(self.seen[0], {("vadgr", "v0.4.11"): at(5)})

    def test_the_seed_takes_the_earliest_of_the_records_of_a_tag(self):
        for n, when in ((1, at(9)), (2, at(3))):
            self.records.append(Record(f"old{n}", "h", "defect", "", {"key": "patch:v0.4.11", "repo": "vadgr", "minors": ["0.4.11"],
                                                                     "at": when, "weight": 1, "kinds": ["patch"],
                                                                     "sources": ["patch:v0.4.11"], "lease": [1, n]}))
        self.step()
        self.assertEqual(self.seen[0], {("vadgr", "v0.4.11"): at(3)})

    def test_any_exception_in_the_reading_is_a_failed_reading(self):
        for exc in (gitcmd.GitTimeout(("fetch",), None, "timed out"), KeyError("vadgr"), TypeError("no")):
            self.reading = exc
            self.assertIsInstance(self.step(), str, exc)
        self.assertEqual((self.written, self.raised), ([], []))

    def test_an_exception_while_recording_stops_the_step_and_is_reported_the_same_way(self):
        self.fail_records = RuntimeError("the ledger is gone")
        self.assertIn("the ledger is gone", self.step())
        self.fail_records, self.fail_record = None, OSError("no disk")
        self.assertIn("no disk", self.step())
        self.assertEqual((self.written, self.raised), ([], []))
        self.fail_record = None
        self.assertIsNone(self.step())
        self.assertEqual(self.kinds(), ["defect", "brake"])

    def test_losing_the_role_while_recording_is_quiet(self):
        self.fail_record = NotHolder("gone")
        self.assertIsNone(self.step())
        self.assertEqual((self.written, self.raised), ([], []))

    def test_between_two_readings_it_did_not_look(self):
        self.reading = ValueError("no plan")
        self.assertIsNot(self.step(), SAME)
        self.clock[0] += 10
        self.assertIs(self.oracle.step(), SAME)
        self.assertEqual(len(self.seen), 1)

    def test_after_a_failed_reading_the_next_is_due_after_the_retry_and_after_a_good_one_after_the_interval(self):
        self.reading = ValueError("no plan")
        self.oracle.step()
        self.clock[0] += RETRY_S - 1
        self.oracle.step()
        self.assertEqual(len(self.seen), 1)
        self.clock[0] += 1
        self.reading = Reading((), (), self.now)
        self.assertIsNone(self.oracle.step())
        self.assertEqual(len(self.seen), 2)
        self.clock[0] += RETRY_S
        self.oracle.step()
        self.assertEqual(len(self.seen), 2)
        self.clock[0] += 3600 - RETRY_S
        self.oracle.step()
        self.assertEqual(len(self.seen), 3)

    def test_a_reading_in_flight_writes_nothing_and_the_step_returns_at_once(self):
        flights: list[tuple[Future, object]] = []

        def later(work):
            flights.append((Future(), work))
            return flights[-1][0]

        self.run = later
        self.assertIs(self.step(), SAME)
        self.assertIs(self.step(), SAME)
        self.assertEqual((len(flights), self.written), (1, []))
        future, work = flights[0]
        future.set_result(work())
        self.assertIsNone(self.oracle.step())
        self.assertEqual(self.kinds(), ["defect", "brake"])

    def test_a_reading_that_ends_after_the_lease_was_lost_writes_nothing(self):
        flights: list[tuple[Future, object]] = []

        def later(work):
            flights.append((Future(), work))
            return flights[-1][0]

        self.run = later
        self.step()
        future, work = flights[0]
        future.set_result(work())
        answers = iter([True, False])
        self.holds = lambda: next(answers)
        self.assertIsNone(self.oracle.step())
        self.holds = False
        self.step()
        self.assertEqual((self.written, self.raised), ([], []))
        self.run, self.holds = done, True
        self.step()
        self.assertEqual(self.kinds(), ["defect", "brake"])

    def test_a_report_that_raises_is_tried_again_at_the_next_step(self):
        self.fail_raise = True
        self.step()
        self.assertEqual(self.kinds(), ["defect", "brake"])
        self.fail_raise = False
        self.step()
        self.assertEqual(self.raised, ["defect vadgr revert:0"])

    def test_nothing_is_done_without_the_lease_or_before_the_interval(self):
        self.holds = False
        self.step()
        self.assertEqual((self.written, self.seen), ([], []))
        self.holds = True
        self.oracle.step()
        self.clock[0] += 10
        self.oracle.step()
        self.assertEqual(self.kinds(), ["defect", "brake"])


class DefaultRunTests(unittest.TestCase):
    def test_the_default_reading_thread_does_not_hold_the_process_open(self):
        import threading
        import time
        gate, written = threading.Event(), []

        def reading(first_seen):
            gate.wait(10)
            return Reading((), (), at(DAY))

        oracle = Oracle(record=lambda kind, body: written.append(kind), records=lambda: [], reading=reading,
                        constants=lambda: {"oracle_events_freeze": 2, "evidence_soak_attended_s": SOAK}, holds=lambda: True,
                        raise_it=lambda condition, why: None, monotonic=lambda: 0.0, now=lambda: at(DAY))
        self.assertIs(oracle.step(), SAME)
        live = [t for t in threading.enumerate() if t.name == "reading"]
        self.assertTrue(live and all(t.daemon for t in live))
        gate.set()
        for _ in range(100):
            if oracle.step() is None and written:
                break
            time.sleep(0.05)
        self.assertEqual(written, ["brake"])


if __name__ == "__main__":
    unittest.main()
