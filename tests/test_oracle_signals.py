"""The signals of the oracle, read from git, GitHub and the cell records."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import discard, git
from tests.test_effects_kinds import FakeApi

from gates.mode import Iteration, iterations
from ledger.records import Record
from oracle import signals as S
from oracle.signals import Line, Minor, Pulls, Repo, Times

FULL = "MONTBRAIN/vadgr"
NO_RUNS = {"total_count": 0, "workflow_runs": []}


class Clone:
    """A real repository whose commits have the committer dates a test gives."""

    def __init__(self):
        self.path = Path(tempfile.mkdtemp())
        git(self.path, "init", "-q", "-b", "master")
        self.n = 0

    def commit(self, files: dict, message: str = "", when: str = "2026-12-06T00:00:00Z") -> str:
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                target.unlink()
            else:
                target.write_text(text, encoding="utf-8")
        git(self.path, "add", "-A")
        self.n += 1
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}):
            git(self.path, "commit", "-q", "--allow-empty", "-m", message or f"change {self.n}")
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def tag(self, name: str, commit: str = "HEAD") -> str:
        git(self.path, "tag", name, commit)
        return git(self.path, "rev-parse", f"{name}^{{commit}}").stdout.strip()

    def repo(self) -> Repo:
        return Repo("vadgr", FULL, self.path, "refs/heads/master", "refs/tags/", "master")


class FixedTimes:
    """GitHub's clock for the tests: a commit's time is given, or the line's order."""

    def __init__(self, commits=None, tags=None):
        self.commits, self.tags = commits or {}, tags or {}

    def commit(self, sha):
        return self.commits.get(sha, "2026-12-06T00:00:00Z")

    def tag(self, tag, commit):
        return self.tags.get(tag, "2026-12-07T00:00:00Z")


class FakePulls(Pulls):
    def __init__(self, merged=(), commits=None, files=None):
        self.merged, self._commits, self._files = list(merged), commits or {}, files or {}

    def commits(self, number):
        return self._commits.get(number, [])

    def files(self, number):
        return self._files[number]


def pull(number, merge, ref="feature", title="x", body="", merged_at="2026-12-06T00:00:00Z"):
    return {"number": number, "merge_commit_sha": merge, "head": {"ref": ref}, "title": title, "body": body,
            "merged_at": merged_at, "base": {"ref": "master"}}


def forget():
    """What a process keeps of merged pull requests, which another test's numbers would reuse."""
    for kept in (S._COMMITS, S._FILES, S._MERGED):
        kept.clear()


class CloneCase(unittest.TestCase):
    def setUp(self):
        forget()
        self.c = Clone()
        self.addCleanup(discard, self.c.path)

    def line(self):
        return Line(self.c.repo())


class StartTests(CloneCase):
    def test_a_signal_before_the_start_is_none_and_a_later_revert_of_an_older_commit_counts(self):
        old = self.c.commit({"src/a.rs": "1"}, when="2026-11-01T00:00:00Z")
        self.c.commit({"src/a.rs": "0"}, f"Revert\n\nThis reverts commit {old}.", when="2026-11-02T00:00:00Z")
        early = FixedTimes({git(self.c.path, "rev-parse", "HEAD").stdout.strip(): "2026-11-02T00:00:00Z"})
        self.assertEqual(S.reverts(self.c.repo(), self.line(), early, FakePulls()), [])
        late = self.c.commit({"src/a.rs": "1"}, f"Revert again\n\nThis reverts commit {old}.")
        (one,) = S.reverts(self.c.repo(), self.line(), early, FakePulls())
        self.assertEqual((one.kind, one.commits, one.source), ("revert", frozenset({late, old}), f"revert:{late}"))


class EarlyTests(CloneCase):
    def test_a_revert_dated_within_a_day_of_the_start_but_merged_before_it_is_none(self):
        old = self.c.commit({"src/a.rs": "1"}, when="2026-11-01T00:00:00Z")
        early = self.c.commit({"src/a.rs": "0"}, f"Revert\n\nThis reverts commit {old}.", when="2026-12-04T12:00:00Z")
        self.assertEqual(S.reverts(self.c.repo(), self.line(), FixedTimes({early: "2026-12-04T12:00:00Z"}), FakePulls()), [])


class TimeTests(CloneCase):
    def setUp(self):
        super().setUp()
        self.api = FakeApi()

    def times(self):
        return Times(self.api, self.c.repo(), self.line())

    def test_a_commit_takes_its_earliest_pull_requests_merged_at(self):
        sha = self.c.commit({"src/a.rs": "1"})
        self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = [
            {"merged_at": "2026-12-09T00:00:00Z", "base": {"ref": "master"}},
            {"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "master"}},
            {"merged_at": "2026-12-01T00:00:00Z", "base": {"ref": "other"}},
            {"merged_at": None, "base": {"ref": "master"}}]
        self.assertEqual(self.times().commit(sha), "2026-12-08T00:00:00Z")

    def test_a_commit_without_one_takes_its_date_bounded_by_the_line(self):
        first = self.c.commit({"a": "1"}, when="2026-12-10T00:00:00Z")
        second = self.c.commit({"a": "2"}, when="2026-12-01T00:00:00Z")
        for sha in (first, second):
            self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = []
        self.assertEqual(self.times().commit(second), "2026-12-10T00:00:00Z")

    def test_a_tag_takes_the_earlier_of_release_and_push_run_and_no_other_run(self):
        sha = self.c.commit({"a": "1"}, when="2026-12-06T00:00:00Z")
        self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = []
        self.api.answers[f"repos/{FULL}/releases/tags/v0.7.9"] = {"published_at": "2026-12-12T00:00:00Z", "draft": False}
        run = {"event": "push", "head_sha": sha, "head_repository": {"full_name": FULL}, "created_at": "2026-12-11T00:00:00Z"}
        fake = [dict(run, event="pull_request", created_at="2026-12-07T00:00:00Z"),
                dict(run, head_sha="f" * 40, created_at="2026-12-07T00:00:00Z"),
                dict(run, head_repository={"full_name": "fork/vadgr"}, created_at="2026-12-07T00:00:00Z")]
        self.api.answers[f"repos/{FULL}/actions/runs?branch=v0.7.9&per_page=100&page=1"] = {"total_count": 4, "workflow_runs": [run, *fake]}
        self.assertEqual(self.times().tag("v0.7.9", sha), "2026-12-11T00:00:00Z")
        self.api.answers[f"repos/{FULL}/actions/runs?branch=v0.7.9&per_page=100&page=1"] = NO_RUNS
        self.assertEqual(self.times().tag("v0.7.9", sha), "2026-12-12T00:00:00Z")

    def test_a_tag_is_never_earlier_than_its_commit(self):
        sha = self.c.commit({"a": "1"})
        self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = [{"merged_at": "2026-12-20T00:00:00Z", "base": {"ref": "master"}}]
        self.api.answers[f"repos/{FULL}/releases/tags/v1.0.0"] = {"published_at": "2026-12-12T00:00:00Z", "draft": False}
        self.api.answers[f"repos/{FULL}/actions/runs?branch=v1.0.0&per_page=100&page=1"] = NO_RUNS
        self.assertEqual(self.times().tag("v1.0.0", sha), "2026-12-20T00:00:00Z")

    def test_a_tag_with_neither_takes_its_commit_time_without_a_pull_request_and_none_with_one(self):
        sha = self.c.commit({"a": "1"}, when="2026-12-06T05:00:00Z")
        self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = []
        self.api.answers[f"repos/{FULL}/actions/runs?branch=v0.1.0&per_page=100&page=1"] = NO_RUNS
        self.assertEqual(self.times().tag("v0.1.0", sha), "2026-12-06T05:00:00Z")
        self.api.answers[f"repos/{FULL}/commits/{sha}/pulls"] = [{"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "master"}}]
        self.assertIsNone(self.times().tag("v0.1.0", sha))

    def test_a_commits_merge_times_are_kept_once_found_and_an_empty_answer_is_read_again(self):
        sha = self.c.commit({"a": "1"})
        path = f"repos/{FULL}/commits/{sha}/pulls"
        self.api.answers[path] = []
        self.times().commit(sha)
        self.times().commit(sha)
        self.assertEqual(self.api.asked.count(path), 2)
        self.api.answers[path] = [{"merged_at": "2026-12-08T00:00:00Z", "base": {"ref": "master"}}]
        self.assertEqual(self.times().commit(sha), "2026-12-08T00:00:00Z")
        del self.api.answers[path]
        self.assertEqual(self.times().commit(sha), "2026-12-08T00:00:00Z")
        self.assertEqual(self.api.asked.count(path), 3)


LIST = f"repos/{FULL}/pulls?state=closed&base=master&sort=updated&direction=desc&per_page=100&page="


class PullsTests(CloneCase):
    def setUp(self):
        super().setUp()
        self.api = FakeApi()

    def test_merged_pull_requests_are_listed_by_update_down_to_a_page_that_ends_before_the_start(self):
        fresh = [dict(pull(n, "a" * 40), updated_at="2026-12-09T00:00:00Z") for n in range(100)]
        self.api.answers[LIST + "1"] = fresh
        self.api.answers[LIST + "2"] = [dict(pull(100, "b" * 40, merged_at="2026-12-06T00:00:00Z"), updated_at="2026-12-07T00:00:00Z"),
                                        dict(pull(101, "c" * 40, merged_at="2026-11-01T00:00:00Z"), updated_at="2026-12-06T00:00:00Z"),
                                        dict(pull(102, "d" * 40, merged_at=None), updated_at="2026-12-06T00:00:00Z"),
                                        *[dict(pull(103 + n, "e" * 40, merged_at="2026-11-01T00:00:00Z"), updated_at="2026-11-02T00:00:00Z")
                                          for n in range(97)]]
        merged = Pulls(self.api, self.c.repo()).merged
        self.assertEqual([p["number"] for p in merged], [*range(100), 100])
        self.assertNotIn(LIST + "3", self.api.asked)

    def test_more_than_the_page_cap_since_the_start_is_no_answer(self):
        for page in range(1, 21):
            self.api.answers[LIST + str(page)] = [dict(pull(n, "a" * 40), updated_at="2026-12-09T00:00:00Z") for n in range(100)]
        with self.assertRaises(ValueError):
            Pulls(self.api, self.c.repo())

    def test_the_commits_and_the_files_of_a_merged_pull_request_are_read_once_per_process(self):
        self.api.answers[LIST + "1"] = []
        self.api.answers[f"repos/{FULL}/pulls/7/commits?per_page=100&page=1"] = [{"sha": "a" * 40}]
        self.api.answers[f"repos/{FULL}/pulls/7/files?per_page=100&page=1"] = [
            {"filename": "src/a.rs"}, {"filename": "src/new.rs", "previous_filename": "src/old.rs"}]
        for _ in range(2):
            pulls = Pulls(self.api, self.c.repo())
            self.assertEqual(pulls.commits(7), [{"sha": "a" * 40}])
            self.assertEqual(pulls.files(7), ["src/a.rs", "src/new.rs", "src/old.rs"])
        self.assertEqual([p for p in self.api.asked if "/pulls/7/" in p],
                         [f"repos/{FULL}/pulls/7/commits?per_page=100&page=1", f"repos/{FULL}/pulls/7/files?per_page=100&page=1"])


class RunsTests(unittest.TestCase):
    def test_the_candidate_runs_are_read_from_the_start(self):
        api = FakeApi()
        api.answers[f"repos/{FULL}/actions/workflows/candidate.yml/runs?created=%3E%3D2026-12-05&per_page=100&page=1"] = NO_RUNS
        self.assertEqual(S.runs(api, FULL, workflow="candidate.yml"), [])

    def test_a_page_set_whose_rows_do_not_equal_the_total_is_refused(self):
        api = FakeApi()
        api.answers[f"repos/{FULL}/actions/runs?branch=v0.7.0&per_page=100&page=1"] = {"total_count": 3, "workflow_runs": [{}, {}]}
        with self.assertRaises(ValueError):
            S.runs(api, FULL, branch="v0.7.0")


class LineTests(CloneCase):
    def test_git_answers_yes_or_no_and_a_failing_git_is_no_answer(self):
        first = self.c.commit({"a": "1"})
        second = self.c.commit({"a": "2"})
        line = self.line()
        self.assertEqual((line.resolve(first[:8]), line.resolve("0123456789abcdef")), (first, None))
        self.assertEqual((line.ancestor(first, second), line.ancestor(second, first)), (True, False))
        with self.assertRaises(ValueError):
            line.ancestor("0123456789abcdef0123456789abcdef01234567", second)
        (self.c.path / ".git").rename(self.c.path / "moved")
        with self.assertRaises(ValueError):
            line.resolve(first[:8])


class RevertTests(CloneCase):
    def test_a_full_and_an_abbreviated_id_count_and_the_minor_shipped_the_reverted_commit(self):
        bad = self.c.commit({"src/a.rs": "1"})
        self.c.tag("v0.7.8")
        self.c.tag("v0.7.9")
        full = self.c.commit({"src/a.rs": "0"}, f'Revert "a"\n\nThis reverts commit {bad}.')
        short = self.c.commit({"src/a.rs": "1"}, f"Revert again\n\nThis reverts commit {bad[:8]}.")
        found = S.reverts(self.c.repo(), self.line(), FixedTimes(), FakePulls())
        self.assertEqual([(s.source, s.minor, s.weight) for s in found], [(f"revert:{full}", "0.7.8", 1), (f"revert:{short}", "0.7.8", 1)])

    def test_one_inside_a_merge_commit_counts_for_the_line_commit(self):
        bad = self.c.commit({"src/a.rs": "1"})
        git(self.c.path, "checkout", "-q", "-b", "side")
        self.c.commit({"src/a.rs": "0"}, f"Revert\n\nThis reverts commit {bad}.")
        git(self.c.path, "checkout", "-q", "master")
        self.c.commit({"src/b.rs": "1"})
        git(self.c.path, "merge", "-q", "--no-ff", "-m", "Merge pull request #5", "side")
        merge = git(self.c.path, "rev-parse", "HEAD").stdout.strip()
        (one,) = S.reverts(self.c.repo(), self.line(), FixedTimes(), FakePulls())
        self.assertEqual((one.source, one.commits), (f"revert:{merge}", frozenset({merge, bad})))

    def test_one_inside_a_squash_of_two_commits_and_a_revert_pull_request_count(self):
        bad = self.c.commit({"src/a.rs": "1"})
        squash = self.c.commit({"src/a.rs": "0", "src/c.rs": "1"}, "Fix things (#7)")
        branch_commit = "e" * 40
        pulls = FakePulls([pull(7, squash)], {7: [{"sha": branch_commit, "commit": {"message": f"Revert\n\nThis reverts commit {bad[:10]}."}},
                                                   {"sha": "d" * 40, "commit": {"message": "more"}}]})
        (one,) = S.reverts(self.c.repo(), self.line(), FixedTimes(), pulls)
        self.assertEqual(one.commits, frozenset({squash, bad}))
        target = self.c.commit({"src/d.rs": "1"}, "Add d (#8)")
        button = self.c.commit({"src/d.rs": None}, 'Revert "Add d" (#9)')
        pulls = FakePulls([pull(8, target), pull(9, button, title='Revert "Add d"', body=f"Reverts {FULL}#8")])
        found = S.reverts(self.c.repo(), self.line(), FixedTimes(), pulls)
        self.assertIn(frozenset({button, target}), [s.commits for s in found])

    def test_the_revert_button_needs_its_title_and_this_repository(self):
        self.c.commit({"src/z.rs": "0"})
        target = self.c.commit({"src/d.rs": "1"}, "Add d (#8)")
        button = self.c.commit({"src/d.rs": None}, "Undo d (#9)")
        for title, body in (("Undo d", f"Reverts {FULL}#8"), ('Revert "Add d"', "Reverts other/vadgr#8")):
            pulls = FakePulls([pull(8, target), pull(9, button, title=title, body=body)])
            self.assertEqual(S.reverts(self.c.repo(), self.line(), FixedTimes(), pulls), [], title)

    def test_a_revert_of_a_commit_inside_an_earlier_pull_request_counts(self):
        self.c.commit({"src/z.rs": "0"})
        git(self.c.path, "checkout", "-q", "-b", "side")
        nested = self.c.commit({"src/a.rs": "1"})
        self.c.commit({"src/b.rs": "1"})
        git(self.c.path, "checkout", "-q", "master")
        git(self.c.path, "merge", "-q", "--no-ff", "-m", "Merge pull request #3", "side")
        later = self.c.commit({"src/a.rs": None}, f"Revert\n\nThis reverts commit {nested}.")
        (one,) = S.reverts(self.c.repo(), self.line(), FixedTimes(), FakePulls())
        self.assertEqual(one.commits, frozenset({later, nested}))

    def test_an_unresolved_id_a_commit_not_before_it_or_one_of_the_same_pull_request_is_none(self):
        self.c.commit({"src/a.rs": "1"}, "Revert\n\nThis reverts commit 0123456789abcdef.")
        git(self.c.path, "checkout", "-q", "-b", "side")
        own = self.c.commit({"src/b.rs": "1"})
        self.c.commit({"src/b.rs": None}, f"Revert\n\nThis reverts commit {own}.")
        git(self.c.path, "checkout", "-q", "master")
        git(self.c.path, "merge", "-q", "--no-ff", "-m", "Merge pull request #4", "side")
        self.assertEqual(S.reverts(self.c.repo(), self.line(), FixedTimes(), FakePulls()), [])


PLAN = """# Plan

## Phase 4: Fourth

### The iterations in this phase

| # | `vadgr` | `vadgr-computer-use` | `vadgr-mobile` |
|---|---|---|---|
| 1 | `0.7.0` | - | - |
| 2 | `0.7.7` | - | - |
| 3 | `0.8.0` | - | - |
"""


class PatchTests(CloneCase):
    def tags(self, *names):
        self.c.commit({"src/a.rs": "0"})
        made = {}
        for name in names:
            made[name] = self.c.commit({"src/a.rs": name})
            self.c.tag(name)
        return made

    def found(self, logged, planned):
        return {s.minor for s in S.patches(self.c.repo(), self.line(), FixedTimes(), logged, planned)}

    def test_planned_and_unplanned_tags_on_two_lines(self):
        self.tags("v0.7.0", "v0.7.7", "v0.7.8", "v0.7.9", "v0.8.0", "v0.8.1")
        planned = {"0.7.0", "0.7.7", "0.8.0", "0.8.1"}
        logged = {"0.7.8": "`dogfood` E2E", "0.8.1": "the 0.8.0 runbook", "0.7.9": "planned, plus a fix"}
        # 0.7.7 is planned and ends above zero; 0.8.1 is planned and has its row; 0.7.9 has a
        # planned row that counts only while the plan does not name it.
        self.assertEqual(self.found(logged, planned), {"0.7.8", "0.7.9", "0.8.1"})
        self.assertEqual(self.found(logged, planned | {"0.7.9"}), {"0.7.8", "0.8.1"})

    def test_a_reworded_plan_cell_and_an_unplanned_x_y_0(self):
        self.tags("v0.7.0", "v0.9.0")
        reworded = PLAN.replace("| `0.7.0` |", "| `0.7.0`, shipped with its notes |")
        self.assertEqual(self.found({}, S.planned_of(iterations(reworded), "vadgr")), {"0.9.0"})

    def test_a_patch_confined_to_lock_files_pins_and_workflows_does_not_count(self):
        self.c.commit({"src/a.rs": "0"})
        self.c.tag("v0.7.0")
        self.c.commit({"Cargo.lock": "1", "rust-toolchain.toml": "1", ".github/workflows/ci.yml": "1"})
        self.c.tag("v0.7.1")
        self.assertEqual(self.found({}, {"0.7.0"}), set())
        self.c.commit({"src/a.rs": "1"})
        self.c.tag("v0.7.2")
        self.assertEqual(self.found({}, {"0.7.0"}), {"0.7.2"})

    def test_a_patch_tag_before_the_start_is_none(self):
        self.tags("v0.9.0", "v0.9.1")
        early = FixedTimes(tags={"v0.9.0": "2026-12-04T23:59:59Z"})
        self.assertEqual({s.minor for s in S.patches(self.c.repo(), self.line(), early, {}, set())}, {"0.9.1"})

    def test_logged_of_strips_backquotes_and_planned_of_reads_the_plan(self):
        text = "| Patch | Repo | Phase | Found by | What it fixed |\n|---|---|---|---|---|\n| `0.7.8` | `vadgr` | 3 | `planned`, plus x | y |\n| `0.1.1` | `vadgr-mobile` | 0 | E2E | z |\n"
        self.assertEqual(S.logged_of(text, "vadgr"), {"0.7.8": "planned, plus x"})
        self.assertEqual(S.planned_of(iterations(PLAN), "vadgr"), {"0.7.0", "0.7.7", "0.8.0"})


class MinorTests(CloneCase):
    def order(self, versions):
        return [Iteration(4, 1, {"vadgr": list(versions)})]

    def test_a_versions_merge_is_the_first_iteration_pull_request_after_the_tag_before_it(self):
        self.c.commit({"a": "0"})
        design = self.c.commit({"src/a.rs": "d"})
        first = self.c.commit({"src/a.rs": "1"})
        self.c.commit({"src/a.rs": "2"})
        self.c.tag("v0.7.0")
        patch = self.c.commit({"src/a.rs": "p"})
        second = self.c.commit({"src/b.rs": "1"})
        pulls = FakePulls([pull(1, design, "vadgr/4.1/design"), pull(2, first, "vadgr/4.1/one"),
                           pull(3, patch, "vadgr/4.1/patch-0.7.0"), pull(4, second, "vadgr/4.1/two")])
        found = S.minors_of(self.c.repo(), self.line(), self.order(["0.7.0", "0.8.0"]), pulls)
        self.assertEqual(found, [Minor("0.7.0", first, "v0.7.0", 2), Minor("0.8.0", second, None, 4)])

    def test_a_later_version_has_no_merge_while_the_one_before_has_no_tag(self):
        self.c.commit({"a": "0"})
        first = self.c.commit({"src/a.rs": "1"})
        pulls = FakePulls([pull(1, first, "vadgr/4.1/one")])
        found = S.minors_of(self.c.repo(), self.line(), self.order(["0.7.0", "0.8.0"]), pulls)
        self.assertEqual(found, [Minor("0.7.0", first, None, 1)])

    def test_a_patch_branch_of_an_untagged_or_unnamed_version_is_an_ordinary_merge(self):
        self.c.commit({"a": "0"})
        own = self.c.commit({"src/a.rs": "1"})
        for ref in ("vadgr/4.1/patch-0.7.0", "vadgr/4.1/patch-0.6.0"):
            found = S.minors_of(self.c.repo(), self.line(), self.order(["0.7.0"]), FakePulls([pull(1, own, ref)]))
            self.assertEqual(found, [Minor("0.7.0", own, None, 1)], ref)

    def test_a_branch_of_another_iteration_is_not_its_merge(self):
        self.c.commit({"a": "0"})
        other = self.c.commit({"src/a.rs": "1"})
        self.assertEqual(S.minors_of(self.c.repo(), self.line(), self.order(["0.7.0"]), FakePulls([pull(1, other, "vadgr/4.2/x")])), [])


class QuietTests(CloneCase):
    def found(self, minors, files, merged=(), order=()):
        return S.quiet(self.c.repo(), self.line(), FixedTimes(), minors, FakePulls(merged, files=files))

    def test_a_commit_between_the_merge_and_the_tag_on_the_merged_source_counts_twice(self):
        self.c.commit({"src/a.rs": "0", "lib/test/x.dart": "0"})
        merge = self.c.commit({"src/a.rs": "1", "tests/t.rs": "1", "lib/test/x.dart": "1"})
        fix = self.c.commit({"src/a.rs": "2"})
        self.c.commit({"tests/t.rs": "2", "docs/x.md": "2", "Cargo.toml": "2", "Cargo.lock": "2", "src/z.rs": "2"})
        under_lib = self.c.commit({"lib/test/x.dart": "2"})
        self.c.tag("v0.7.0")
        self.c.commit({"src/a.rs": "3"})
        found = self.found([Minor("0.7.0", merge, "v0.7.0", 1)], {1: ["src/a.rs", "tests/t.rs", "lib/test/x.dart"]})
        self.assertEqual([(s.source, s.minor, s.weight) for s in found],
                         [(f"quiet-fix:{fix}", "0.7.0", 2), (f"quiet-fix:{under_lib}", "0.7.0", 2)])

    def test_a_version_file_the_merge_bumped_is_no_source_after_it(self):
        self.c.commit({"src/a.rs": "0", "Cargo.toml": "0.6.0"})
        merge = self.c.commit({"src/a.rs": "1", "Cargo.toml": "0.7.0"})
        self.c.commit({"Cargo.toml": "0.7.0\n"})
        self.assertEqual(self.found([Minor("0.7.0", merge, None, 1)], {1: ["src/a.rs", "Cargo.toml"]}), [])

    def test_an_untagged_version_reads_up_to_the_tip(self):
        self.c.commit({"src/a.rs": "0"})
        merge = self.c.commit({"src/a.rs": "1"})
        fix = self.c.commit({"src/a.rs": "2"})
        (one,) = self.found([Minor("0.7.0", merge, None, 1)], {1: ["src/a.rs"]})
        self.assertEqual(one.commits, frozenset({fix}))

    def test_the_source_is_that_of_the_whole_pull_request_whatever_its_merge_commit_kept(self):
        # A rebase merge's merge commit is only its last commit, here a test.
        self.c.commit({"src/a.rs": "0"})
        self.c.commit({"src/a.rs": "1"})
        merge = self.c.commit({"tests/t.rs": "1"})
        fix = self.c.commit({"src/a.rs": "2"})
        (one,) = self.found([Minor("0.7.0", merge, None, 1)], {1: ["src/a.rs", "tests/t.rs"]})
        self.assertEqual(one.commits, frozenset({fix}))

    def test_a_quiet_fix_before_the_start_is_none(self):
        self.c.commit({"src/a.rs": "0"})
        merge = self.c.commit({"src/a.rs": "1"})
        fix = self.c.commit({"src/a.rs": "2"})
        early = FixedTimes({fix: "2026-12-04T23:59:59Z"})
        found = S.quiet(self.c.repo(), self.line(), early, [Minor("0.7.0", merge, None, 1)], FakePulls(files={1: ["src/a.rs"]}))
        self.assertEqual(found, [])

    def test_a_patch_branch_merged_after_a_later_minors_merge_is_a_fix_before_its_release(self):
        # No branch is exempt: a patch of 0.7.0 that changes 0.8.0's merged source before
        # 0.8.0 ships is also 0.8.0's fix before release, whatever its branch is named.
        self.c.commit({"src/a.rs": "0"})
        first = self.c.commit({"src/a.rs": "1"})
        self.c.tag("v0.7.0")
        later = self.c.commit({"src/a.rs": "2"})
        patch = self.c.commit({"src/a.rs": "3"})
        order = [Iteration(4, 1, {"vadgr": ["0.7.0"]}), Iteration(4, 2, {"vadgr": ["0.8.0"]})]
        for ref in ("vadgr/4.1/patch-0.7.0", "vadgr/4.1/patch-0.6.0"):
            merged = [pull(1, first, "vadgr/4.1/one"), pull(2, later, "vadgr/4.2/one"), pull(3, patch, ref)]
            minors = S.minors_of(self.c.repo(), self.line(), order, FakePulls(merged))
            self.assertEqual(minors, [Minor("0.7.0", first, "v0.7.0", 1), Minor("0.8.0", later, None, 2)], ref)
            found = self.found(minors, {1: ["src/a.rs"], 2: ["src/a.rs"]}, merged, order)
            self.assertEqual([(s.source, s.minor) for s in found], [(f"quiet-fix:{patch}", "0.8.0")], ref)


class PathTests(unittest.TestCase):
    def test_a_requirements_text_file_is_a_lock_file_and_e2e_is_not_source(self):
        from oracle.paths import pinned, source
        self.assertTrue(pinned("requirements/x.txt") and pinned("requirements/x.lock"))
        self.assertFalse(source("E2E/0.7.0/e2e.md") or source("E2E/run.py"))
        self.assertTrue(source("lib/E2E/run.py") and source("requirements.py"))


def run(n, sha, conclusion, created, path=".github/workflows/candidate.yml", status="completed", attempt=1):
    return {"id": n, "run_number": n, "head_sha": sha, "conclusion": conclusion, "status": status,
            "created_at": created, "path": path, "run_attempt": attempt}


class FailedTests(CloneCase):
    def setUp(self):
        super().setUp()
        self.c.commit({"src/a.rs": "0"})
        self.merge = self.c.commit({"src/a.rs": "1"})
        self.c.tag("v0.7.0")
        self.api = FakeApi()

    def found(self, runs):
        return S.failed(self.c.repo(), self.line(), runs, self.api)

    def test_a_failed_timed_out_or_not_started_first_run_counts(self):
        for conclusion in ("failure", "timed_out", "startup_failure"):
            (one,) = self.found([run(1, self.merge, conclusion, "2026-12-08T00:00:00Z")])
            self.assertEqual((one.minor, one.at, one.source), ("0.7.0", "2026-12-08T00:00:00Z", "failed-gate:1"))

    def test_a_cancelled_first_run_does_not_hide_a_failing_second(self):
        found = self.found([run(1, self.merge, "cancelled", "2026-12-08T00:00:00Z"), run(2, self.merge, "failure", "2026-12-08T01:00:00Z")])
        self.assertEqual([s.source for s in found], ["failed-gate:2"])

    def test_a_later_failing_dispatch_or_another_workflow_does_not(self):
        self.assertEqual(self.found([run(1, self.merge, "success", "2026-12-08T00:00:00Z"), run(2, self.merge, "failure", "2026-12-08T01:00:00Z")]), [])
        self.assertEqual(self.found([run(1, self.merge, "failure", "2026-12-08T00:00:00Z", path=".github/workflows/ci.yml")]), [])
        self.assertEqual(self.found([run(1, "f" * 40, "failure", "2026-12-08T00:00:00Z")]), [])

    def test_a_first_run_not_completed_is_no_verdict_yet_and_a_later_run_is_not_read(self):
        found = self.found([run(1, self.merge, None, "2026-12-08T00:00:00Z", status="in_progress"),
                            run(2, self.merge, "failure", "2026-12-08T01:00:00Z")])
        self.assertEqual(found, [])
        # Attempted again and not ended: its first attempt failed, and still it says nothing yet.
        self.api.answers[f"repos/{FULL}/actions/runs/1/attempts/1"] = {"id": 1, "conclusion": "failure", "status": "completed",
                                                                     "created_at": "2026-12-08T00:00:00Z"}
        self.assertEqual(self.found([run(1, self.merge, None, "2026-12-08T00:00:00Z", status="in_progress", attempt=2)]), [])

    def test_the_first_run_is_by_run_number(self):
        self.assertEqual(self.found([run(2, self.merge, "failure", "2026-12-08T01:00:00Z"), run(1, self.merge, "success", "2026-12-08T00:00:00Z")]), [])
        found = self.found([run(2, self.merge, "success", "2026-12-08T01:00:00Z"), run(1, self.merge, "failure", "2026-12-08T00:00:00Z")])
        self.assertEqual([s.source for s in found], ["failed-gate:1"])

    def test_a_run_attempted_again_is_judged_by_its_first_attempt(self):
        self.api.answers[f"repos/{FULL}/actions/runs/1/attempts/1"] = {"id": 1, "run_attempt": 1, "conclusion": "failure",
                                                                     "status": "completed", "created_at": "2026-12-08T00:00:00Z"}
        (one,) = self.found([run(1, self.merge, "success", "2026-12-08T00:00:00Z", attempt=2)])
        self.assertEqual((one.at, one.source), ("2026-12-08T00:00:00Z", "failed-gate:1"))
        self.api.answers[f"repos/{FULL}/actions/runs/1/attempts/1"] = 500
        with self.assertRaises(ValueError):
            self.found([run(1, self.merge, "success", "2026-12-08T00:00:00Z", attempt=2)])

    def test_a_failed_gate_before_the_start_is_none(self):
        self.assertEqual(self.found([run(1, self.merge, "failure", "2026-12-04T23:59:59Z")]), [])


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
        (one,) = S.regressions(self.records(), self.RELEASES)
        self.assertEqual((one.minor, one.at, one.source, one.commits), ("0.8.0", "2026-12-12T00:00:00Z", "regression:b:linux:A1", frozenset({"b" * 40})))

    def test_a_changed_definition_another_platform_or_an_unreleased_item_does_not(self):
        for case in (dict(definition="d2"), dict(platform="windows"), dict(released=False)):
            self.assertEqual(S.regressions(self.records(**case), self.RELEASES), [], case)

    def test_an_older_tree_or_a_fail_then_pass_on_one_tree_does_not(self):
        newer = ("cell", {"item": "b", "platform": "linux", "head": "c" * 40, "qualified": "qc", "cells": {"A1": {"result": "pass"}},
                          "definitions": {"A1": "d1"}})
        self.assertEqual(S.regressions(self.records(extra=[newer]), self.RELEASES), [])
        again = ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qb", "cells": {"A1": {"result": "pass"}},
                          "definitions": {"A1": "d1"}})
        self.assertEqual(S.regressions(self.records(extra=[again]), self.RELEASES), [])
        other_cell = ("cell", {"item": "b", "platform": "linux", "head": "c" * 40, "qualified": "qc", "cells": {"A2": {"result": "pass"}},
                               "definitions": {"A2": "d1"}})
        self.assertEqual(S.regressions(self.records(extra=[other_cell]), self.RELEASES), [])

    def test_the_newest_result_is_by_the_time_it_was_written_and_not_by_the_order_of_hosts(self):
        rows = self.records(second="pass")
        # A second host wrote a failing result of an older tree earlier; its file comes later.
        older = Record("h2-0", "h2", "cell", "2026-12-04T00:00:00Z", {
            "item": "b", "platform": "linux", "head": "c" * 40, "qualified": "qold", "cells": {"A1": {"result": "fail"}},
            "definitions": {"A1": "d1"}})
        self.assertEqual(S.regressions([*rows, older], self.RELEASES), [])

    def test_a_result_that_cannot_be_read_is_left_out(self):
        broken = [("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qb", "cells": {"A2": "pass"},
                            "definitions": {}}),
                  ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qz", "cells": {"A1": {"result": "pass"}},
                            "definitions": None}),
                  ("cell", {"item": "b", "platform": "linux", "head": "b" * 40, "qualified": "qz", "cells": "fail", "definitions": {}})]
        (one,) = S.regressions(self.records(extra=broken), self.RELEASES)
        self.assertEqual(one.source, "regression:b:linux:A1")

    def test_a_regression_released_before_the_start_is_none(self):
        early = {**self.RELEASES, (FULL, "0.8.0"): "2026-12-04T23:59:59Z"}
        self.assertEqual(S.regressions(self.records(), early), [])


if __name__ == "__main__":
    unittest.main()
