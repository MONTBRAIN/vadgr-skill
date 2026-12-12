"""The act job over a world of local clones: the fetch and compute decide from the stand-in, and act
then reads and writes through the API module over the same stand-in, which applies each merge to
the clone and keeps every request. Nothing reaches a host, and no socket opens."""

import ast
import contextlib
import hashlib
import io
import os
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.compute_world import APP, BOT, DOCS, SKILL, VADGR, World, owner_files
from tests.github_writes import GitHubWrites
from tests.support import SKILL_ROOT, discard
from tests import test_verify_api
from verify import act as A
from verify import api, fetch as F, guard as G
from verify.api import Answer
from verify.compute import decide
from verify.decision import dump
from verify.verdict import Verdict, dump as verdict

# A test module that can set the API module's limit: it calls limit, imports act in any form, names
# act's module to a loader or a patch, or imports a live driver that imports act.
REACHES_ACT = re.compile(r"\bapi\.limit\(|from verify import (?:\([^)]*|[^\n]*)\bact\b|(?:from|import) verify\.act\b"
                         r"|(?:import_module|__import__|patch)\(\s*[\"']verify\.act\b|\be2e_(?:act|release)\b")

C1, C2, H, TIP = "c" * 40, "e" * 40, "a" * 40, "b" * 40
STOPPED = "the run stopped on an unknown write"
MOVED_IN_RUN = "the control branch moved in this run"
NOT_MERGED_IN_RUN = "its product pull request did not merge in this run"


class ActCase(unittest.TestCase):
    """One world per class. Each test starts with no limit on the API module, and every branch a
    merge or a test moves is put back after it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = World(cls.tmp / "world")

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    def setUp(self):
        test_verify_api.ApiTests.setUp(self)
        state = mock.patch.object(api, "_allowed", None)
        state.start()
        self.addCleanup(state.stop)
        for clone, branch in ((self.w.docs, "main"), (self.w.docs, "control"), (self.w.product, "main"),
                              (self.w.skill, "main")):
            self.keep(clone, branch)
        self.gh = self.w.github(GitHubWrites)
        seam = mock.patch.object(api, "transport", lambda: self.gh)
        seam.start()
        self.addCleanup(seam.stop)

    def keep(self, clone, branch: str) -> None:
        self.addCleanup(self.w.put_back, clone, branch, self.w.ref(clone, branch))

    def reset(self) -> None:
        """The documents' and the product's default branches back at the world's tips."""
        self.w.put_back(self.w.docs, "main", self.w.docs_tip)
        self.w.put_back(self.w.product, "main", self.w.tip)

    def store(self) -> Path:
        path = Path(tempfile.mkdtemp())
        self.addCleanup(discard, path)
        return path

    def env(self, **changes) -> dict:
        env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": self.w.docs.tip(), "GITHUB_RUN_ID": "7"}
        return {**env, **changes}

    def decided(self, releases: bool = False):
        """The decision of the world; with the compute job's release entries only when asked, so a
        test of the merges reads the merges' lines alone."""
        d = decide(self.w.fetched(self.gh, self.store()))
        self.gh.log.clear()
        return d if releases else replace(d, releases=[])

    def acted(self, d, env=None, get=None) -> list:
        env = env or self.env()
        return A.act(d, env) if get is None else A.act(d, env, get)

    @staticmethod
    def said(lines) -> list:
        return [(line.what, line.repo, line.number) for line in lines]

    def merges(self) -> list:
        return [path for method, path in self.gh.writes() if method == "PUT"]

    def put(self, repo: str, number: int) -> str:
        return f"repos/{repo}/pulls/{number}/merge"

    def skill_pull(self, number: int = 3, branch: str = "vadgr-win-01/better", head: str | None = None) -> str:
        """A plain pull request of the skill repository, green and reviewed; it merges first."""
        head = head or self.w.skill_head
        self.w.open(self.gh, SKILL, number, head, branch, self.w.skill_tip)
        return head

    def move(self, clone, branch: str, name: str) -> str:
        """A new commit on that branch of the clone, its files kept."""
        return self.w.on(clone, branch, {f"moved-{name}.txt": name + "\n"})

    def call_main(self, d_bytes: bytes, sha: str | None = None, env=None) -> tuple[int, str, str]:
        path = self.store() / "decision.json"
        path.write_bytes(d_bytes)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or self.env()), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = A.main(["--decision", str(path), "--sha", sha or hashlib.sha256(d_bytes).hexdigest()])
        return code, out.getvalue(), err.getvalue()


# -- the closed list ---------------------------------------------------------------------------------

class WriteListTests(ActCase):
    def test_writes_holds_the_five_pairs_and_the_merge_pattern_is_exact(self):
        self.assertEqual(A.WRITES, (("PUT", A.MERGE), ("POST", A.DISPATCH), ("POST", A.TAG), ("PATCH", A.PUBLISH),
                                    ("POST", A.RERUN)))
        self.assertTrue(A.MERGE.fullmatch(f"repos/{VADGR}/pulls/5/merge"))
        for path in (f"repos/{VADGR}/pulls/5/merge/x", f"repos/{VADGR}/pulls/0/merge", f"repos/{VADGR}/issues/5/comments",
                     f"repos/{VADGR}/pulls/5", "repos/o/r/x/pulls/5/merge", f"repos/{VADGR}/pulls/05/merge"):
            with self.subTest(path=path):
                self.assertIsNone(A.MERGE.fullmatch(path))

    def test_under_writes_the_check_run_raises_and_sends_nothing(self):
        api.limit(A.WRITES)
        repos = {"d": DOCS, "p": VADGR}
        with self.assertRaises(ValueError):
            api.check_run(lambda: True, repos, VADGR, self.w.head, "success", "t", "s")
        for method, path in (("PUT", f"repos/{DOCS}/issues/9/comments"), ("POST", self.put(VADGR, 5)),
                             ("DELETE", self.put(VADGR, 5)), ("PATCH", f"repos/{VADGR}/pulls/5")):
            with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                api._request(method, path, {})
        self.assertEqual(self.gh.log, [])
        self.assertEqual(api.merge(lambda: True, repos, VADGR, 5, self.w.head).status, 200)
        self.assertEqual(self.gh.writes(), [("PUT", self.put(VADGR, 5))])

    def test_a_second_limit_that_widens_raises_and_one_that_narrows_holds(self):
        api.limit(A.WRITES)
        with self.assertRaises(ValueError):
            api.limit(A.WRITES + (("POST", re.compile(r"repos/.+")),))
        api.limit(())
        with self.assertRaises(ValueError):
            api.merge(lambda: True, {"p": VADGR}, VADGR, 5, self.w.head)
        self.assertEqual(api.get(f"repos/{VADGR}").status, 200)
        self.assertEqual(self.gh.writes(), [])

    def test_main_calls_limit_before_its_first_request(self):
        d = self.decided()
        real = A.limit

        def marked(allowed):
            self.gh.log.append(("LIMIT", ""))
            return real(allowed)

        with mock.patch.object(A, "limit", marked):
            code, _, err = self.call_main(dump(d))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.gh.log[0], ("LIMIT", ""))
        self.assertGreater(len(self.gh.log), 1)

    def test_act_takes_get_limit_and_the_five_writes_alone_from_the_api_module(self):
        tree = ast.parse((SKILL_ROOT / "verify" / "act.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "verify.api":
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module == "verify":
                self.assertNotIn("api", {a.name for a in node.names})
            elif isinstance(node, ast.Import):
                self.assertNotIn("verify.api", {a.name for a in node.names})
        self.assertEqual(names, {"get", "limit", "merge", "dispatch", "tag", "publish", "rerun"})


# -- the run -----------------------------------------------------------------------------------------

class ReleaseWriteListTests(ActCase):
    """The release writes the list allows, and every other write it refuses before any request."""

    def test_each_of_the_five_writes_passes_the_list(self):
        api.limit(A.WRITES)
        repos = {"d": DOCS, "p": VADGR}
        api.merge(lambda: True, repos, VADGR, 5, self.w.head)
        api.dispatch(lambda: True, repos, VADGR, "main", "x64")
        api.tag(lambda: True, repos, VADGR, "v0.7.0", self.w.tip)
        api.publish(lambda: True, repos, VADGR, 123456789012345678)
        api.rerun(lambda: True, repos, VADGR, 987654321)
        self.assertEqual(self.gh.writes(), [
            ("PUT", self.put(VADGR, 5)), ("POST", f"repos/{VADGR}/actions/workflows/candidate.yml/dispatches"),
            ("POST", f"repos/{VADGR}/git/refs"), ("PATCH", f"repos/{VADGR}/releases/123456789012345678"),
            ("POST", f"repos/{VADGR}/actions/runs/987654321/rerun-failed-jobs")])

    def test_a_release_creation_deletion_asset_change_run_cancel_pull_request_change_or_other_dispatch_is_refused(self):
        api.limit(A.WRITES)
        for method, path in (("POST", f"repos/{VADGR}/releases"), ("DELETE", f"repos/{VADGR}/releases/5"),
                             ("POST", f"repos/{VADGR}/releases/5/assets"), ("PATCH", f"repos/{VADGR}/releases/assets/5"),
                             ("DELETE", f"repos/{VADGR}/releases/assets/5"), ("POST", f"repos/{VADGR}/actions/runs/5/cancel"),
                             ("POST", f"repos/{VADGR}/actions/runs/5/force-cancel"), ("PATCH", f"repos/{VADGR}/pulls/5"),
                             ("POST", f"repos/{VADGR}/actions/workflows/release.yml/dispatches"),
                             ("POST", f"repos/{VADGR}/actions/runs/5/rerun"), ("PATCH", f"repos/{VADGR}/git/refs/tags/v0.7.0"),
                             ("DELETE", f"repos/{VADGR}/git/refs/tags/v0.7.0"), ("POST", f"repos/{VADGR}/git/refs/tags/v0.7.0"),
                             ("POST", f"repos/{VADGR}/git/refs/heads/main"), ("PATCH", f"repos/{VADGR}/releases/0"),
                             ("PATCH", f"repos/{VADGR}/releases/1234567890123456789"),
                             ("POST", f"repos/{VADGR}/actions/runs/0/rerun-failed-jobs")):
            with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                api._request(method, path, {})
        self.assertEqual(self.gh.log, [])


class SameRunTests(ActCase):
    def test_a_file_whose_sha256_is_not_the_one_given_exits_1_with_no_request(self):
        d = self.decided()
        code, out, err = self.call_main(dump(d), sha="0" * 64)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("sha256", err)
        self.assertEqual(self.gh.log, [])

    def test_bytes_load_refuses_exit_1_with_no_request(self):
        for data in (b"{}", dump(self.decided()) + b"\n"):
            with self.subTest(data=data[:10]):
                self.assertEqual(self.call_main(data)[:2], (1, ""))
        self.assertEqual(self.gh.log, [])

    def test_another_run_id_commit_or_repository_exits_1_with_no_request(self):
        d = self.decided()
        for changes in ({"GITHUB_RUN_ID": "8"}, {"GITHUB_SHA": C1}, {"GITHUB_REPOSITORY": "ORG/other"}):
            with self.subTest(changes=changes):
                code, out, err = self.call_main(dump(d), env=self.env(**changes))
                self.assertEqual((code, out), (1, ""))
                self.assertIn(next(iter(changes)), err)
        self.assertEqual(self.gh.log, [])
        self.assertEqual(A.same_run(d, self.env()), "")

    def test_a_second_attempt_prints_one_nothing_line_and_exits_0_with_no_request(self):
        d = self.decided()
        code, out, _ = self.call_main(dump(d), env=self.env(GITHUB_RUN_ATTEMPT="2"))
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f"nothing {DOCS}: not the first attempt at the documents' tip"])
        self.assertEqual(self.gh.log, [])


class GuardTests(ActCase):
    def test_the_guard_and_the_control_ref_are_read_at_the_start_and_before_each_write(self):
        d = self.decided()
        asked = []

        def spy(path, *args):
            asked.append(path)
            return api.get(path, *args)

        lines = self.acted(d, get=spy)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.assertEqual(asked.count(f"repos/{DOCS}"), 3)
        self.assertEqual(asked.count(f"repos/{DOCS}/git/ref/heads/control"), 3)
        control, docs, tip = (("GET", f"repos/{DOCS}/git/ref/heads/control"), ("GET", f"repos/{DOCS}"),
                              ("GET", f"repos/{DOCS}/git/ref/heads/main"))
        self.assertEqual(self.gh.log[:3], [docs, tip, control])
        for n, entry in enumerate(self.gh.log):
            if entry[0] == "PUT":
                self.assertEqual(self.gh.log[n - 3:n], [control, docs, tip])

    def test_a_documents_tip_moved_before_the_second_write_sends_nothing_and_stops_the_run(self):
        self.skill_pull()
        d = self.decided()
        self.assertEqual([(m["repo"], m["number"]) for m in d.merges], [(SKILL, 3), (VADGR, 5), (DOCS, 9)])
        self.gh.after = lambda method, path: self.move(self.w.docs, "main", "late") if path == self.put(SKILL, 3) else None
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", SKILL, 3), ("skipped", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertEqual(lines[1].text, "the documents' tip moved in this run")
        self.assertEqual(lines[2].text, "the documents' tip moved in this run")
        self.assertEqual(self.merges(), [self.put(SKILL, 3)])

    def test_the_documents_merge_is_last_and_only_its_two_reads_follow_it(self):
        d = self.decided()
        self.acted(d)
        last = max(n for n, (method, _) in enumerate(self.gh.log) if method == "PUT")
        self.assertEqual(self.gh.log[last], ("PUT", self.put(DOCS, 9)))
        self.assertEqual(self.gh.log[last + 1:], [("GET", f"repos/{DOCS}/pulls/9"), ("GET", f"repos/{DOCS}/git/ref/heads/main")])

    def test_fetch_act_and_the_guard_hold_one_check(self):
        self.assertIs(A.first_attempt_at_tip, G.first_attempt_at_tip)
        self.assertIs(F.first_attempt_at_tip, G.first_attempt_at_tip)

    def test_a_guard_that_cannot_be_read_is_an_unread_line_and_no_write(self):
        d = self.decided()
        self.gh.faults[f"repos/{DOCS}"] = [(500, {"message": "x"})]
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("unread", DOCS, None)])
        self.assertEqual(self.gh.writes(), [])


class RereadTests(ActCase):
    def test_the_control_ref_moved_before_the_first_write_writes_nothing(self):
        d = self.decided()
        self.w.control(owner_files(**{"notes.txt": "moved\n"}))
        lines = self.acted(d)
        self.assertEqual([(l.what, l.text) for l in lines], [("nothing", "the control branch moved after the fetch")])
        self.assertEqual(self.gh.writes(), [])
        self.assertEqual(self.call_main(dump(d))[0], 0)

    def test_the_control_ref_moving_between_two_merges_stops_every_later_write(self):
        self.skill_pull()
        d = self.decided()
        moved = lambda method, path: self.w.control(owner_files(HALT="stop\n")) if path == self.put(SKILL, 3) else None
        self.gh.after = moved
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", SKILL, 3), ("skipped", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertEqual([l.text for l in lines[1:]], [MOVED_IN_RUN, MOVED_IN_RUN])
        self.assertEqual(self.merges(), [self.put(SKILL, 3)])

    def test_each_field_of_the_pull_request_that_differs_skips_that_entry_alone(self):
        changes = {"state": ({"state": "closed"}, "state"),
                   "author": ({"user": {"login": "someone-else"}}, "author"),
                   "base": ({"base": {"ref": "release"}}, "base"),
                   "head": ({"head": {"ref": "vadgr-win-01/better", "sha": C1}}, "head"),
                   "status": (None, "404")}
        for name, (change, word) in changes.items():
            with self.subTest(field=name):
                self.gh = self.w.github(GitHubWrites)
                self.skill_pull()
                d = self.decided()
                if change is None:
                    self.gh.faults[f"repos/{SKILL}/pulls/3"] = [(404, {"message": "Not Found"})]
                else:
                    self.gh.pulls[(SKILL, 3)] = {**self.gh.pull(SKILL, 3), **change}
                lines = self.acted(d)
                self.assertEqual(self.said(lines), [("skipped", SKILL, 3), ("merged", VADGR, 5), ("merged", DOCS, 9)])
                self.assertIn(word, lines[0].text)
                self.reset()

    def test_a_pull_request_read_with_a_status_other_than_200_or_404_is_unread_and_exits_1(self):
        for status in (403, 500, 502):
            with self.subTest(status=status):
                self.reset()
                self.gh = self.w.github(GitHubWrites)
                self.skill_pull()
                d = self.decided()
                self.gh.faults[f"repos/{SKILL}/pulls/3"] = [(status, {"message": "x"})] * 2
                lines = self.acted(d)
                self.assertEqual(self.said(lines), [("unread", SKILL, 3), ("merged", VADGR, 5), ("merged", DOCS, 9)])
                self.assertIn(str(status), lines[0].text)
                self.reset()
                self.gh = self.w.github(GitHubWrites)
                self.skill_pull()
                d = self.decided()
                self.gh.faults[f"repos/{SKILL}/pulls/3"] = [(status, {"message": "x"})] * 2
                self.assertEqual(self.call_main(dump(d))[0], 1)

    def test_the_machine_account_in_another_case_is_kept(self):
        self.skill_pull()
        d = self.decided()
        self.gh.pulls[(SKILL, 3)] = {**self.gh.pull(SKILL, 3), "user": {"login": BOT.upper()}}
        self.assertEqual(self.said(self.acted(d))[0], ("merged", SKILL, 3))

    def test_a_tip_that_moved_after_the_fetch_skips_the_entry_and_the_next_goes_on(self):
        self.skill_pull()
        d = self.decided()
        self.move(self.w.skill, "main", "owner")
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("skipped", SKILL, 3), ("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.assertEqual(lines[0].text, f"the tip of {SKILL} moved after the fetch")

    def test_an_evidence_entry_whose_head_moved_is_skipped(self):
        d = self.decided()
        row = self.gh.pull(DOCS, 9)
        self.gh.pulls[(DOCS, 9)] = {**row, "head": {**row["head"], "sha": C1}}
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertIn("head", lines[1].text)
        self.assertEqual(self.merges(), [self.put(VADGR, 5)])

    def test_two_plain_merges_into_one_repository_merge_the_first_and_skip_the_second(self):
        self.keep(self.w.skill, "vadgr-win-01/other")
        other = self.w.on(self.w.skill, "vadgr-win-01/other", {"SKILL.md": "skill, other\n"}, parents=[self.w.skill_tip])
        self.skill_pull()
        self.skill_pull(4, "vadgr-win-01/other", other)
        d = self.decided()
        self.assertEqual([(m["repo"], m["number"]) for m in d.merges], [(SKILL, 3), (SKILL, 4), (VADGR, 5), (DOCS, 9)])
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", SKILL, 3), ("skipped", SKILL, 4), ("merged", VADGR, 5),
                                            ("merged", DOCS, 9)])
        self.assertEqual(lines[1].text, f"the tip of {SKILL} moved after the fetch")


class ReviewRereadTests(ActCase):
    def runs(self) -> list:
        return self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"]

    def first(self, d) -> tuple:
        lines = self.acted(d)
        return lines[0].what, lines[0].text, self.said(lines)

    def test_the_decided_check_newest_successful_and_passing_merges(self):
        d = self.decided()
        self.assertEqual(d.merges[0]["check"], 2)
        self.assertEqual(self.first(d)[0], "merged")

    def test_each_change_of_the_review_check_skips_the_entry(self):
        summary = self.runs()[1]["output"]["summary"]
        failed = summary.replace('"verdict":"pass"', '"verdict":"fail"')
        changes = {"newer": lambda runs: runs.append({**runs[1], "id": 3, "completed_at": "2026-12-19T01:00:00Z"}),
                   "running": lambda runs: runs.append({**runs[1], "id": 3, "status": "in_progress", "completed_at": None,
                                                        "conclusion": None}),
                   "failure": lambda runs: runs[1].update(conclusion="failure"),
                   "fail": lambda runs: runs[1].update(output={**runs[1]["output"], "summary": failed}),
                   "unread": lambda runs: runs[1].update(output={**runs[1]["output"], "summary": "pass"}),
                   "gone": lambda runs: runs.pop(1)}
        for name, change in changes.items():
            with self.subTest(change=name):
                self.gh = self.w.github(GitHubWrites)
                d = self.decided()
                change(self.runs())
                what, text, said = self.first(d)
                self.assertEqual(said, [("skipped", VADGR, 5), ("skipped", DOCS, 9)], text)
                self.assertEqual(self.merges(), [])

    def test_a_review_check_of_another_app_or_another_head_is_left_out(self):
        d = self.decided()
        runs = self.runs()
        runs.append({**runs[1], "id": 30, "app": {"id": APP + 1}, "completed_at": "2026-12-19T02:00:00Z"})
        runs.append({**runs[1], "id": 31, "head_sha": C1, "completed_at": "2026-12-19T02:00:00Z"})
        self.assertEqual(self.first(d)[0], "merged")

    def test_twenty_one_full_pages_fail_the_reading_and_exit_1(self):
        d = self.decided()
        filler = {"id": 1000, "name": "test", "status": "completed", "conclusion": "success", "app": {"id": 1},
                  "head_sha": self.w.head, "completed_at": "2026-12-19T00:00:00Z", "output": {}}
        self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"] = [dict(filler, id=n) for n in range(2100)]
        what, text, said = self.first(d)
        self.assertEqual(said, [("unread", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertIn("20 pages", text)
        self.assertEqual(self.merges(), [])
        self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"] = [dict(filler, id=n) for n in range(2100)]
        self.assertEqual(self.call_main(dump(d))[0], 1)


# -- the outcome of a write --------------------------------------------------------------------------

def answer(status, body=None) -> Answer:
    return Answer(status, body, "no answer" if status is None else f"GitHub answered {status}")


def pull(merged=True, head=H, commit=C1, status=200) -> Answer:
    return answer(status, {"state": "closed" if merged else "open", "merged": merged, "head": {"sha": head},
                           "merge_commit_sha": commit if merged else None})


def ref(sha, status=200) -> Answer:
    return answer(status, {"object": {"type": "commit", "sha": sha}})


class OutcomeTests(unittest.TestCase):
    def test_refusals_are_the_answers_of_a_merge_that_prove_no_merge(self):
        self.assertEqual(A.REFUSALS, (403, 404, 405, 409, 422))

    def test_merged_needs_the_pull_request_merged_on_its_head_and_its_commit_the_tip(self):
        self.assertEqual(A.merged(answer(200, {"sha": C1, "merged": True}), pull(), ref(C1), H, TIP), "merged")
        self.assertEqual(A.merged(answer(None), pull(), ref(C1), H, TIP), "merged")
        for put in (answer(500, {}), answer(409, {}), answer(404, {})):
            with self.subTest(put=put.status):
                self.assertEqual(A.merged(put, pull(), ref(C1), H, TIP), "merged")

    def test_a_200_whose_sha_is_not_the_merge_commit_is_unknown(self):
        self.assertEqual(A.merged(answer(200, {"sha": C2, "merged": True}), pull(), ref(C1), H, TIP), "unknown")
        self.assertEqual(A.merged(answer(200, {"merged": True}), pull(), ref(C1), H, TIP), "unknown")

    def test_each_refusal_with_nothing_moved_is_not_merged(self):
        for status in A.REFUSALS:
            with self.subTest(status=status):
                self.assertEqual(A.merged(answer(status, {}), pull(merged=False), ref(TIP), H, TIP), "not merged")

    def test_every_other_combination_is_unknown(self):
        cases = {"no answer, not merged": (answer(None), pull(merged=False), ref(TIP)),
                 "a 409 with the tip moved": (answer(409, {}), pull(merged=False), ref(C2)),
                 "a 500 with nothing moved": (answer(500, {}), pull(merged=False), ref(TIP)),
                 "a 200 with merged false": (answer(200, {"merged": False}), pull(merged=False), ref(TIP)),
                 "merged on another head": (answer(None), pull(head=C2), ref(C1)),
                 "the tip past the merge commit": (answer(None), pull(), ref(C2)),
                 "a merge commit of another shape": (answer(None), pull(commit="C" * 40), ref("C" * 40)),
                 "the pull request read gave no answer": (answer(409, {}), answer(None), ref(TIP)),
                 "the pull request read gave a 404": (answer(409, {}), answer(404, {}), ref(TIP)),
                 "the tip read gave no answer": (answer(409, {}), pull(merged=False), answer(None)),
                 "the tip read gave a 404": (answer(None), pull(), ref(C1, status=404)),
                 "merged neither true nor false": (answer(409, {}), answer(200, {"merged": None, "head": {"sha": H}}), ref(TIP))}
        for name, (put, pr, tip) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(A.merged(put, pr, tip, H, TIP), "unknown")


class UnknownTests(ActCase):
    def test_a_merge_applied_whose_answer_was_lost_is_proved_and_its_evidence_merges(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose after"
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.assertEqual(self.merges(), [self.put(VADGR, 5), self.put(DOCS, 9)])

    def test_a_merge_lost_before_it_was_applied_stops_the_run_and_the_next_run_decides_it_again(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose before"
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("unknown", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertEqual(lines[1].text, STOPPED)
        self.assertEqual(self.merges(), [self.put(VADGR, 5)])
        last = max(n for n, (method, _) in enumerate(self.gh.log) if method == "PUT")
        self.assertEqual([method for method, _ in self.gh.log[last + 1:]], ["GET", "GET"])
        again = self.decided()
        self.assertEqual([(m["repo"], m["number"], m["after"]) for m in again.merges], [(VADGR, 5, None), (DOCS, 9, 0)])

    def test_a_product_merged_with_no_answer_whose_evidence_is_refused_leaves_the_lone_evidence_case(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose after"
        self.gh.script[(DOCS, 9)] = ("status", 405)
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("refused", DOCS, 9)])
        again = self.decided()
        self.assertEqual([(m["repo"], m["number"], m["after"]) for m in again.merges], [(DOCS, 9, None)])
        self.assertEqual([p["number"] for p in again.pulls], [9])

    def test_a_merge_applied_whose_200_body_is_not_json_is_proved_by_the_reads(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "garbled"
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.assertEqual(self.w.product.tip(), self.gh.pull(VADGR, 5)["merge_commit_sha"])

    def test_a_merge_that_raises_before_it_is_sent_is_unknown_and_the_lines_are_printed(self):
        d = self.decided()

        def unsent(guard, *args):
            self.assertIs(guard(), True)
            raise ValueError("GH_TOKEN is not set, or holds a character no token has")

        with mock.patch.object(A, "merge", unsent):
            lines = self.acted(d)
            self.assertEqual(self.said(lines), [("unknown", VADGR, 5), ("skipped", DOCS, 9)])
            self.assertIn("GH_TOKEN", lines[0].text)
            self.assertEqual(lines[1].text, STOPPED)
            code, out, err = self.call_main(dump(d))
        self.assertEqual(code, 1, err)
        self.assertEqual([row.split(":")[0] for row in out.splitlines()], [f"unknown {VADGR}#5", f"skipped {DOCS}#9"])
        self.assertEqual(self.gh.writes(), [])

    def test_the_unknown_line_says_what_each_read_gave(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose before"
        line = self.acted(d)[0]
        for word in ("no answer", "200", "merged False"):
            self.assertIn(word, line.text)


class AfterTests(ActCase):
    def test_a_product_refused_with_409_skips_its_evidence_and_writes_nothing_for_it(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = ("status", 409)
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("refused", VADGR, 5), ("skipped", DOCS, 9)])
        self.assertIn("409", lines[0].text)
        self.assertEqual(lines[1].text, NOT_MERGED_IN_RUN)
        self.assertEqual(self.merges(), [self.put(VADGR, 5)])

    def test_a_product_merged_lets_its_evidence_merge_last(self):
        d = self.decided()
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("merged", DOCS, 9)])
        self.assertEqual(self.w.product.tip(), self.gh.pull(VADGR, 5)["merge_commit_sha"])
        self.assertEqual(self.w.docs.tip(), self.gh.pull(DOCS, 9)["merge_commit_sha"])

    def test_an_after_naming_an_unknown_merge_is_never_reached(self):
        d = self.decided()
        self.gh.script[(VADGR, 5)] = "lose before"
        lines = self.acted(d)
        self.assertEqual(lines[1].text, STOPPED)


# -- the entry ---------------------------------------------------------------------------------------

class CliTests(ActCase):
    def test_every_write_proved_exits_0_with_one_line_per_entry(self):
        d = self.decided()
        code, out, _ = self.call_main(dump(d))
        self.assertEqual(code, 0)
        self.assertEqual([line.split(":")[0] for line in out.splitlines()], [f"merged {VADGR}#5", f"merged {DOCS}#9"])

    def test_a_refusal_an_unknown_write_and_a_failed_reading_exit_1(self):
        for name, prepare in (("refused", lambda: self.gh.script.update({(VADGR, 5): ("status", 422)})),
                              ("unknown", lambda: self.gh.script.update({(VADGR, 5): "lose before"})),
                              ("unread", lambda: self.gh.faults.update({f"repos/{VADGR}/pulls/5": [OSError("cut")]}))):
            with self.subTest(case=name):
                self.gh = self.w.github(GitHubWrites)
                d = self.decided()
                prepare()
                code, out, _ = self.call_main(dump(d))
                self.assertEqual(code, 1)
                self.assertEqual(out.splitlines()[0].split()[0], name)
                self.reset()

    def test_a_decision_with_no_merge_prints_each_pull_requests_findings_and_exits_0(self):
        for full in (DOCS, SKILL, VADGR):
            self.gh.fixture[f"repos/{full}/rules/branches/main"] = []
        d = self.decided()
        self.assertEqual(d.merges, [])
        code, out, _ = self.call_main(dump(d))
        self.assertEqual(code, 0)
        rows = out.splitlines()
        self.assertEqual([r.split(":")[0] for r in rows], [f"skipped {DOCS}#9", f"skipped {VADGR}#5"])
        for row in rows:
            self.assertIn("review owner: the rules name no review app", row)
        self.assertEqual(self.gh.writes(), [])
        self.assertEqual([path for _, path in self.gh.log],
                         [f"repos/{DOCS}", f"repos/{DOCS}/git/ref/heads/main", f"repos/{DOCS}/git/ref/heads/control"])

    def test_an_idle_decision_says_so_and_exits_0(self):
        for full in (DOCS, VADGR):
            self.gh.lists[f"repos/{full}/pulls?state=open&base=main&sort=created&direction=asc&"] = []
        code, out, _ = self.call_main(dump(self.decided()))
        self.assertEqual((code, out), (0, f"nothing {DOCS}: the decision lists no pull request\n"))

    def test_a_decision_file_that_cannot_be_read_exits_1(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = A.main(["--decision", str(self.store() / "missing.json"), "--sha", "0" * 64])
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertEqual(self.gh.log, [])


# -- the tests themselves ----------------------------------------------------------------------------

class LimitTests(unittest.TestCase):
    def test_no_public_name_of_the_api_module_resets_or_widens_the_list(self):
        public = {n for n in vars(api) if not n.startswith("_")}
        self.assertEqual({n for n in public if any(w in n.lower() for w in ("reset", "unlimit", "widen", "clear"))}, set())

    def test_each_test_module_that_can_set_a_limit_puts_the_private_state_back(self):
        found = []
        for path in sorted((SKILL_ROOT / "tests").glob("test_*.py")):
            text = path.read_text(encoding="utf-8")
            if REACHES_ACT.search(text):
                found.append(path.name)
                self.assertIn('mock.patch.object(api, "_allowed", None)', text, path.name)
        self.assertIn("test_verify_act.py", found)
        self.assertIn("test_verify_api.py", found)

    def test_the_rule_sees_each_way_to_reach_act_and_not_its_name_as_data(self):
        for text in ("api.limit(x)", "from verify import act as A", "from verify import api, act",
                     "from verify import (\n    api,\n    act,\n)", "from verify.act import Line", "import verify.act",
                     'importlib.import_module("verify.act")', "__import__('verify.act')",
                     'mock.patch("verify.act.api.limit")', "from tests import e2e_act", "import tests.e2e_release"):
            with self.subTest(text=text):
                self.assertRegex(text, REACHES_ACT)
        for text in ('MODULES = ["verify.fetch", "verify.compute", "verify.act"]', "then `verify.act` over the decision",
                     "from verify import actions", "from verify import api, compute", "the act job",
                     "import tests.my_e2e_act", "import tests.e2e_actions", 'importlib.import_module("verify.actions")',
                     "from verify.actions import x"):
            with self.subTest(text=text):
                self.assertNotRegex(text, REACHES_ACT)


if __name__ == "__main__":
    unittest.main()
