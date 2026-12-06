"""What a host does to read the oracle: its answers from the clones under the home and from GitHub,
the fetch of the upstream's refs, and the regression signal from the records."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import discard, git
from tests.test_effects_kinds import FakeApi
from tests.test_oracle_read import FULL, ReadCase, commit

from ledger import gitcmd
from ledger.records import Record
from oracle.signals import Repo
from supervisor import oracle_reading as R
from supervisor.oracle_reading import HostAnswers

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

    def test_a_result_that_cannot_be_read_is_left_out(self):
        broken = [("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qb", "cells": {"A2": "pass"},
                            "definitions": {}}),
                  ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qz", "cells": {"A1": {"result": "pass"}},
                            "definitions": None}),
                  ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qz", "cells": "fail", "definitions": {}})]
        (one,) = R.regressions(self.records(extra=broken), self.RELEASES)
        self.assertEqual(one.source, "regression:b:linux:A1")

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

    def test_records_none_reads_no_regression(self):
        for minor, at in (("0.7.0", "2026-12-08T00:00:00Z"), ("0.8.0", "2026-12-12T00:00:00Z")):
            self.api.answers[f"repos/{FULL}/releases/tags/v{minor}"] = {"published_at": at}
        self.assertIn("regression:b:linux:A1", [d.key for d in self.read(self.records()).defects])
        asked = len(self.api.asked)
        reading = self.read(None)
        self.assertNotIn("regression", [k for d in reading.defects for k in d.kinds])
        self.assertFalse(any("releases/tags/v0.8.0" in p for p in self.api.asked[asked:]))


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


if __name__ == "__main__":
    unittest.main()
