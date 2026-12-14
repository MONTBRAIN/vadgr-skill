import contextlib
import io
import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_effects_run import HOST, REPO
from tests.test_gates_delivery import DOCS_REPO, DeliveryCase
from tests.test_gates_plan import TOKEN
from tests.test_status import NOW as THEN, FakeView, lines

from commands.probes import Call
from gates import delivery, items, review, reviewed
from gates.findings import still_open
from ledger.records import Record
from verify.checks import COMMITS
from verify.judge import verdict_file
from verify.review import FINDINGS, Outcome
from verify.verdict import Verdict, dump, read

APP, NOW = 77, "2026-12-13T12:00:00Z"
EARLY, OLD = "1" * 40, "2" * 40
DOCS_HEAD = "d" * 40
D, E = "a" * 64, "b" * 64


def summary(verdict="fail", on=("diff",), manifest="c" * 64):
    return dump(Verdict(verdict, "none" if verdict == "error" else "claude-fable-5-2", D, E, manifest, tuple(on) if verdict == "fail" else ()))


class ReviewedCase(DeliveryCase):
    """The review app's checks of a pull request, and the artifacts its runs left."""

    def setUp(self):
        super().setUp()
        self.calls, self.files, self.fail_download = [], {}, False
        for name, value in (("settings_of", lambda view: {"owner": "TheOwner", "docs": DOCS_REPO}), ("run_tool", self.tool),
                            ("now_text", lambda: self.now)):
            patch = mock.patch.object(delivery, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.now = NOW
        self.api.answers[f"repos/{REPO}/rules/branches/main"] = self.rule(APP)
        self.api.answers[f"repos/{DOCS_REPO}/rules/branches/master"] = self.rule(APP)
        self.api.answers[f"repos/{DOCS_REPO}"] = {"default_branch": "master"}
        self.api.answers[f"repos/{DOCS_REPO}/pulls/3"] = {
            "number": 3, "state": "open", "head": {"sha": DOCS_HEAD},
            "base": {"ref": "master", "repo": {"full_name": DOCS_REPO, "default_branch": "master"}}}
        self.commits(self.head)
        self.inputs(0)
        self.artifacts()

    @staticmethod
    def rule(app):
        return [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "review", "integration_id": app}]}}]

    def commits(self, *shas, repo=REPO, number=7):
        rows = [{"sha": sha} for sha in shas]
        for page in range(1, 4):
            self.api.answers[f"repos/{repo}/pulls/{number}/commits?per_page=100&page={page}"] = rows[(page - 1) * 100:page * 100]

    def runs(self, sha, *rows, repo=REPO):
        self.api.answers[f"repos/{repo}/commits/{sha}/check-runs?per_page=100&page=1"] = {"total_count": len(rows), "check_runs": list(rows)}

    def check(self, verdict="fail", title=None, sha=None, at="2026-12-13T10:00:00Z", number=1, app=APP, **kw):
        row = {"id": number, "name": "review", "head_sha": sha or self.head, "app": {"id": app}, "status": "completed",
               "conclusion": "success" if verdict == "pass" else "failure", "completed_at": at,
               "output": {"title": title or ("error: time" if verdict == "error" else verdict), "summary": summary(verdict)}}
        for key in ("summary", "conclusion", "status"):
            if key in kw:
                (row["output"] if key == "summary" else row)[key] = kw[key]
        return row

    def inputs(self, count, day="2026-12-13"):
        run = {"id": 1, "head_branch": "master", "repository_id": 5, "head_repository_id": 5}
        self.api.answers[f"repos/{DOCS_REPO}/actions/artifacts?name=review-input&per_page=100&page=1"] = {
            "artifacts": [{"name": "review-input", "created_at": f"{day}T01:00:00Z", "workflow_run": run} for _ in range(count)]}

    def artifacts(self, *rows):
        """(run id, created_at, expired) of each `verdict`, newest first."""
        self.api.answers[f"repos/{DOCS_REPO}/actions/artifacts?name=verdict&per_page=100&page=1"] = {
            "artifacts": [{"name": "verdict", "created_at": at, "expired": gone, "workflow_run": {"id": run}} for run, at, gone in rows]}

    def verdict(self, run, reasons=(("diff", "src/x.txt", "It is wrong."),), **kw):
        """As the workflow writes it, with what a test puts in place of its parts."""
        of = SimpleNamespace(repositories={"vadgr": REPO, "docs": DOCS_REPO}, repo=REPO, head=self.head)
        doc = json.loads(verdict_file(of, Outcome(read(summary()), None, tuple(reasons)), None))
        self.files[str(run)] = json.dumps({**doc, **kw})

    def tool(self, args, timeout_s, cwd=None):
        self.calls.append(args)
        if args[:3] != ["gh", "run", "download"] or self.fail_download:
            return Call(None, "", "no answer")
        folder = Path(args[args.index("-D") + 1])
        self.assertTrue(folder.is_relative_to(self.home))
        (folder / "verdict.json").write_text(self.files[args[3]], encoding="utf-8")
        return Call(0, "", "")

    def found(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "finding"]

    def docs_gate(self):
        with mock.patch.object(self, "head", DOCS_HEAD):
            return self.gate("review-docs", pr="3")[1]

    def says(self, want, why):
        got = self.gate("review")[1]
        self.assertEqual((got["result"], got["why"]), (want, why), got)


class CheckTests(ReviewedCase):
    def test_the_newest_check_of_the_app_on_the_head_decides(self):
        for rows, want, why in (
                ([self.check("pass")], "pass", ""), ([self.check("error")], "refused", "error: time"),
                ([self.check("error", number=1), self.check("pass", at="2026-12-13T11:00:00Z", number=2)], "pass", ""),
                ([self.check("pass", number=1), self.check("error", number=2)], "refused", "error: time")):
            self.runs(self.head, *rows)
            self.says(want, why)

    def test_a_fail_is_refused_with_what_it_is_on(self):
        self.runs(self.head, self.check())
        self.says("refused", "fail on diff")
        self.runs(self.head, self.check(summary=summary(on=("diff", "evidence"), manifest="e" * 64)))
        self.says("refused", "fail on diff and evidence")

    def test_what_cannot_be_read_records_nothing(self):
        cases = [self.check(status="in_progress"), self.check("pass", conclusion="failure"), self.check(conclusion="success"),
                 self.check("error", title="error: luck"), self.check("error", title="time"), self.check(summary="{}"), self.check(summary=None)]
        for row in cases:
            self.runs(self.head, row)
            self.assertEqual(self.result("review"), "error", row)
        self.runs(self.head, self.check("pass"))
        for path in (f"repos/{REPO}/commits/{self.head}/check-runs?per_page=100&page=1", f"repos/{REPO}/rules/branches/main"):
            with mock.patch.dict(self.api.answers, {path: 502}):
                self.assertEqual(self.result("review"), "error", path)
        self.assertEqual((self.recorded(), self.found()), ([], []))

    def test_no_check_of_the_app_is_no_review_yet(self):
        for rows in ([], [self.check("pass", app=78)], [self.check("pass", sha=OLD)], [{**self.check("pass"), "name": "other"}]):
            self.runs(self.head, *rows)
            got = self.gate("review")[1]
            self.assertEqual((got["result"], got["why"]), ("error", "no review yet"), rows)

    def test_with_no_review_app_there_is_no_answer(self):
        self.api.answers[f"repos/{REPO}/rules/branches/main"] = []
        for row in (self.check("pass"), {**self.check("pass"), "app": None}):
            self.runs(self.head, row)
            self.says("error", "the rules name no review app")

    def test_the_cap_of_the_day(self):
        self.runs(self.head)
        self.inputs(39)
        self.says("error", "no review yet")
        self.inputs(40, day="2026-12-12")
        self.says("error", "no review yet")
        self.inputs(40)
        self.says("refused", "cap")

    def test_a_pull_request_that_is_not_open(self):
        self.runs(self.head, self.check("pass"))
        self.api.answers[f"repos/{REPO}/pulls/7"] = {**self.pull, "state": "closed"}
        self.assertEqual(self.result("review"), "error")

    def test_the_same_answer_is_recorded_once_a_day(self):
        self.runs(self.head, self.check("error"))
        self.says("refused", "error: time")
        self.now = self.mine.records(HOST)[-1].at
        self.says("refused", "error: time")
        self.assertEqual(len(self.recorded()), 1)
        self.runs(self.head, self.check("error", title="error: model"))
        self.says("refused", "error: model")
        self.assertEqual(len(self.recorded()), 2)
        self.now = "2099-01-01T00:00:00Z"
        self.says("refused", "error: model")
        self.assertEqual(len(self.recorded()), 3)

    def test_the_pull_request_of_the_documents(self):
        self.commits(DOCS_HEAD, repo=DOCS_REPO, number=3)
        self.runs(DOCS_HEAD, self.check("pass", sha=DOCS_HEAD), repo=DOCS_REPO)
        self.assertEqual(self.docs_gate()["result"], "pass")
        self.runs(DOCS_HEAD, self.check(sha=DOCS_HEAD), repo=DOCS_REPO)
        self.assertEqual(self.docs_gate()["why"], "fail on diff")
        self.assertEqual([(g["gate"], g["head"], g["pr"]) for g in self.recorded()], [("review-docs", DOCS_HEAD, "3")] * 2)
        self.assertEqual([(f["gate"], f["head"]) for f in self.found()], [("review", DOCS_HEAD)])


class EarlierTests(ReviewedCase):
    def test_a_fail_on_an_earlier_commit_still_stands(self):
        self.commits(EARLY, OLD, self.head)
        self.runs(EARLY, self.check(sha=EARLY))
        self.runs(OLD)
        self.runs(self.head)
        self.says("refused", f"fail on diff of {EARLY[:12]}, unless its input changed")
        self.assertEqual([f["head"] for f in self.found()], [EARLY])

    def test_a_pass_on_the_head_reads_no_other_commit(self):
        self.commits(EARLY, self.head)
        self.runs(self.head, self.check("pass"))
        self.says("pass", "")
        self.assertFalse([p for p in self.api.asked if EARLY in p or "/commits?" in p])

    def test_a_fail_before_a_pass_stands_no_more(self):
        self.commits(EARLY, OLD, self.head)
        self.runs(EARLY, self.check(sha=EARLY, at="2026-12-13T08:00:00Z"))
        self.runs(OLD, self.check("pass", sha=OLD, at="2026-12-13T09:00:00Z"))
        self.runs(self.head)
        self.says("error", "no review yet")
        self.assertEqual(self.found(), [])

    def test_the_time_of_the_checks_orders_them_and_not_the_commits(self):
        self.commits(EARLY, OLD, self.head)
        self.runs(EARLY, self.check(sha=EARLY, at="2026-12-13T09:00:00Z", number=1))
        self.runs(OLD, self.check("pass", sha=OLD, at="2026-12-13T08:00:00Z", number=2))
        self.runs(self.head)
        self.assertEqual(self.result("review"), "refused")

    def test_the_heads_own_fail_is_copied_when_an_older_head_passed_after_it(self):
        self.commits(EARLY, self.head)
        self.runs(EARLY, self.check("pass", sha=EARLY, at="2026-12-13T11:00:00Z"))
        self.runs(self.head, self.check())
        self.says("refused", "fail on diff")
        self.assertEqual([f["head"] for f in self.found()], [self.head])

    def test_its_findings_are_pushed_also_when_the_head_cannot_be_read(self):
        self.commits(EARLY, self.head)
        self.runs(EARLY, self.check(sha=EARLY))
        self.runs(self.head, self.check(status="queued"))
        self.assertEqual(self.result("review"), "error")
        self.assertEqual(([f["head"] for f in self.found()], self.recorded(), self.mine.pending()), ([EARLY], [], 0))

    def test_an_earlier_check_that_does_not_read_is_passed_over(self):
        self.commits(EARLY, self.head)
        self.runs(EARLY, self.check(sha=EARLY, summary="x"), self.check(sha=EARLY, status="queued"), {**self.check(sha=EARLY), "id": "5"})
        self.runs(self.head)
        self.says("error", "no review yet")

    def test_as_many_commits_as_the_workflow_reads(self):
        many = [f"{n:040x}" for n in range(COMMITS - 2)]
        for sha in many:
            self.runs(sha)
        self.runs(many[0], self.check(sha=many[0]))
        self.runs(self.head)
        self.commits(*many, self.head)
        self.assertEqual(self.result("review"), "refused")
        self.runs(OLD)
        self.commits(*many, OLD, self.head)
        self.assertEqual(self.result("review"), "error")

    def test_a_list_without_the_head_is_no_answer(self):
        self.commits(EARLY)
        self.runs(EARLY)
        self.runs(self.head, self.check("error"))
        self.assertEqual(self.result("review"), "error")


class ReasonsTests(ReviewedCase):
    def setUp(self):
        super().setUp()
        self.runs(self.head, self.check())

    def test_each_reason_is_a_finding(self):
        self.artifacts((9, "2026-12-13T09:58:00Z", False))
        self.verdict(9, reasons=[("diff", "src/x.txt", "It is wrong."), ("evidence", "e2e_evidence/v/a.log", "z" * 5000)])
        self.says("refused", "fail on diff")
        first, second = sorted(self.found(), key=lambda b: b["finding"])
        self.assertEqual(first, {"item": "item-1", "epoch": 4, "finding": "review-check-1-" + "c" * 12, "gate": "review", "head": self.head,
                                 "kind": "read", "title": "the review check", "where": "src/x.txt", "detail": "It is wrong.",
                                 "observed": 0, "on_demand": False})
        self.assertEqual((second["finding"], second["detail"]), ("review-check-2-" + "c" * 12, "z" * 4000))

    def test_only_the_file_of_this_check_is_taken(self):
        self.artifacts(*((n, "2026-12-13T09:58:00Z", False) for n in (1, 2, 3, 4, 5)))
        self.verdict(1, head=OLD)
        self.verdict(2, repo=DOCS_REPO)
        self.verdict(3, summary=summary(manifest="f" * 64))
        self.files["4"] = "{"
        self.verdict(5, reasons=[("diff", "right", "r")])
        self.gate("review")
        self.assertEqual([f["where"] for f in self.found()], ["right"])

    def test_the_hour_before_the_check_is_read_and_no_more(self):
        self.artifacts((1, "2026-12-13T10:00:01Z", False), (2, "2026-12-13T09:00:00Z", False), (3, "2026-12-13T08:59:59Z", False))
        self.verdict(1, head=OLD)
        self.verdict(2, head=OLD)
        self.verdict(3)
        self.gate("review")
        self.assertEqual([c[3] for c in self.calls], ["2"])

    def test_no_more_than_the_workflow_writes_goes_to_the_ledger(self):
        self.artifacts((9, "2026-12-13T09:58:00Z", False))
        self.verdict(9, reasons=[("diff", "p" * 5000, "r")] * (FINDINGS + 1))
        self.gate("review")
        self.assertEqual((len(self.found()), {len(f["where"]) for f in self.found()}), (FINDINGS, {4000}))

    def test_gone_reasons_are_one_finding(self):
        for rows in ((), ((9, "2026-12-13T09:58:00Z", True),)):
            self.artifacts(*rows)
            self.verdict(9)
            self.gate("review")
        (one,) = self.found()
        self.assertEqual((one["where"], one["detail"]), ("diff", "The review failed on diff, and its reasons are gone."))
        self.assertEqual(self.calls, [])

    def test_a_reason_of_another_shape_counts_as_gone(self):
        self.artifacts((9, "2026-12-13T09:58:00Z", False))
        for n, reasons in enumerate(([], [["diff", "x"]], [["diff", "x", 1]], ["abc"], "x", None), 1):
            said = summary(manifest=f"{n}" * 64)
            self.runs(self.head, self.check(summary=said))
            self.verdict(9, summary=said)
            self.files["9"] = json.dumps({**json.loads(self.files["9"]), "reasons": reasons})
            self.says("refused", "fail on diff")
            self.assertEqual([f["detail"] for f in self.found()], ["The review failed on diff, and its reasons are gone."] * n, reasons)

    def test_no_answer_takes_no_reason_away(self):
        self.artifacts((9, "2026-12-13T09:58:00Z", False))
        self.verdict(9)
        self.fail_download = True
        self.assertEqual(self.result("review"), "error")
        self.fail_download = False
        with mock.patch.dict(self.api.answers, {f"repos/{DOCS_REPO}/actions/artifacts?name=verdict&per_page=100&page=1": 502}):
            self.assertEqual(self.result("review"), "error")
        self.assertEqual((self.found(), self.recorded()), ([], []))
        self.assertEqual(self.result("review"), "refused")
        self.assertEqual(len(self.found()), 1)

    def test_every_page_of_the_hour(self):
        path = f"repos/{DOCS_REPO}/actions/artifacts?name=verdict&per_page=100&page="
        self.artifacts(*((n, "2026-12-13T09:59:00Z", True) for n in range(100)))
        self.api.answers[path + "2"] = {"artifacts": [{"name": "verdict", "created_at": "2026-12-13T09:58:00Z", "expired": False,
                                                       "workflow_run": {"id": 500}}]}
        self.verdict(500)
        self.gate("review")
        self.assertEqual([f["where"] for f in self.found()], ["src/x.txt"])

    def test_the_folder_of_the_download_is_gone_after(self):
        before = {p.name for p in self.home.iterdir()}
        self.artifacts((9, "2026-12-13T09:58:00Z", False))
        self.verdict(9)
        self.gate("review")
        self.assertEqual({p.name for p in self.home.iterdir()} - before, set())


class FindingTests(ReviewedCase):
    def setUp(self):
        super().setUp()
        self.runs(self.head, self.check())
        self.artifacts((9, "2026-12-13T09:58:00Z", False))
        self.verdict(9, reasons=[("diff", "a", "x"), ("diff", "b", "y")])

    def close(self, finding, *how):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            review.main(["close", "--key", self.key, "--finding", finding, *how, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return json.loads(out.getvalue())

    def test_a_fail_is_copied_once(self):
        for _ in range(2):
            self.gate("review")
        self.assertEqual((len(self.found()), len(self.calls)), (2, 1))

    def test_what_another_host_copied_is_not_copied_again(self):
        self.gate("review")
        theirs = [replace(r, host="vadgr-linux-01") for r in self.mine.records(HOST) if r.kind == "finding"]
        said = reviewed.newest([self.check()], APP, self.head)
        self.assertTrue(reviewed.copied(theirs, "item-1", said))
        self.assertFalse(reviewed.copied(theirs, "item-2", said))

    def test_the_item_does_not_move_while_one_is_open(self):
        for name in items.REQUIRED[("planned", "designed")]:
            self.mine.append("gate", {"item": "item-1", "epoch": 4, "gate": name, "head": self.head, "result": "pass", "why": ""})
        self.mine.push()
        self.gate("review")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            items.main(["move", "--item", "item-1", "--to", "designed", "--head", self.head, "--nonce", self.nonce, "--token", TOKEN,
                        "--home", str(self.home)])
        got = json.loads(out.getvalue())
        self.assertEqual((got["result"], len(got["missing"])), ("refused", 2), got)

    def test_a_copy_that_was_cut_short_is_made_again(self):
        # The first finding is written last, so without it the rest are not all there.
        self.gate("review")
        bodies = self.found()
        self.assertEqual([b["finding"][:15] for b in bodies], ["review-check-2-", "review-check-1-"])
        with mock.patch.object(reviewed, "findings", lambda records, item: [r for r in self.mine.records(HOST)
                                                                          if r.body.get("finding", "").startswith("review-check-2")]):
            self.gate("review")
        self.assertEqual(len(self.calls), 2)

    def test_only_a_fix_closes_a_defect_of_what_was_released(self):
        self.mine.append("finding", {"item": "item-1", "epoch": 4, "finding": "revert:1", "gate": "oracle", "head": "", "kind": "oracle", "title": "t",
                                     "where": "vadgr", "detail": "d", "observed": 0, "on_demand": False})
        self.mine.push()
        got = self.close("revert:1", "--reply", "It is right.")
        self.assertEqual((got["result"], "give the fix" in got["why"]), ("error", True))

    def test_only_a_fix_closes_it(self):
        self.gate("review")
        names = still_open(self.mine.records(HOST), "item-1")
        self.assertEqual(len(names), 2)
        self.assertEqual(self.close(names[0], "--reply", "It is right.")["result"], "error")
        fix = self.write({"src/x.txt": "better"})
        for name in names:
            self.assertEqual(self.close(name, "--fix", fix)["result"], "done")
        self.assertEqual(still_open(self.mine.records(HOST), "item-1"), [])


class ReviewCiTests(ReviewedCase):
    def build(self, *more):
        self.runs(self.head, {"name": "build", "status": "completed", "conclusion": "success"}, *more)

    def test_the_review_apps_check_is_not_ci(self):
        for row in (self.check(), self.check("error"), self.check(status="queued")):
            self.build(row)
            self.assertEqual(self.result("ci"), "pass", row)

    def test_the_same_name_of_another_app_or_with_no_review_app_is_ci(self):
        self.build(self.check(app=78))
        self.assertEqual(self.result("ci"), "refused")
        self.api.answers[f"repos/{REPO}/rules/branches/main"] = []
        self.build(self.check())
        self.assertEqual(self.result("ci"), "refused")

    def test_rules_that_cannot_be_read_are_no_answer(self):
        self.build()
        self.api.answers[f"repos/{REPO}/rules/branches/main"] = 502
        self.assertEqual(self.result("ci"), "error")


class StatusTests(ReviewedCase):
    def lines(self, today=None):
        records = self.mine.records(HOST)
        return reviewed.lines(records, today or records[-1].at[:10])

    def record(self, gate, why, result="refused", pr=7, epoch=4):
        self.mine.append("gate", {"item": "item-1", "epoch": epoch, "gate": gate, "head": "h", "result": result, "why": why, "pr": pr})

    def test_what_stands_is_shown(self):
        self.assertEqual(self.lines(), [])
        self.record("review", "fail on diff")
        self.record("review-docs", "cap")
        self.record("ci", "not green: x")
        self.assertEqual(self.lines(), ["review item-1 #7 fail on diff", "review-docs item-1 #7 cap"])
        self.record("review", "", "pass")
        self.assertEqual(self.lines(), ["review-docs item-1 #7 cap"])

    def test_an_error_and_the_cap_are_of_their_day(self):
        self.record("review", "error: time")
        self.record("review-docs", "cap")
        self.assertEqual(len(self.lines()), 2)
        self.assertEqual(self.lines("2099-01-01"), [])
        self.record("review", "fail on diff")
        self.assertEqual(self.lines("2099-01-01"), ["review item-1 #7 fail on diff"])

    def test_each_pull_request_of_the_documents_has_its_own_line(self):
        self.record("review-docs", "fail on diff", pr=3)
        self.record("review-docs", "", "pass", pr=4)
        self.assertEqual(self.lines(), ["review-docs item-1 #3 fail on diff"])

    def test_the_pull_request_of_an_earlier_epoch_shows_none(self):
        self.record("review", "fail on diff", epoch=3)
        self.assertEqual(self.lines(), [])

    def test_the_newest_record_of_every_host_counts(self):
        self.record("review", "fail on diff")
        records = self.mine.records(HOST)
        last = replace(records[-1], host="vadgr-linux-01", at="2098-01-01T00:00:00Z", body={**records[-1].body, "result": "pass", "why": ""})
        self.assertEqual(reviewed.lines([last, *records], "2098-01-01"), [])
        self.assertEqual(len(reviewed.lines([replace(last, at="2020-01-01T00:00:00Z"), *records], "2098-01-01")), 1)

    def test_an_item_that_cannot_be_read_hides_no_fail(self):
        self.record("review", "fail on diff")
        self.mine.append("item", {"item": "item-1", "epoch": "x"})
        self.assertEqual(self.lines(), ["review item-1 #7 fail on diff"])

    def test_a_merged_item_shows_none(self):
        self.record("review", "fail on diff")
        self.mine.append("item", items.Item("item-1", 4, "merged", self.head, "", "", 1, 14, REPO, self.minor).body())
        self.assertEqual(self.lines(), [])


class StatusScreenTests(unittest.TestCase):
    def shown(self, count):
        at, rows = THEN.strftime("%Y-%m-%dT%H:%M:%SZ"), []
        for n in range(1, count + 1):
            item = items.Item(f"item-{n}", 4, "proving", "h", "", "", 1, 14, REPO, "0.9.9").body()
            gate = {"item": f"item-{n}", "epoch": 4, "gate": "review", "head": "h", "result": "refused", "why": "error: time", "pr": 7}
            rows += [Record(f"i{n}", "vadgr-win-01", "item", at, item), Record(f"g{n}", "vadgr-win-01", "gate", at, gate)]
        return lines(FakeView(records={"vadgr-win-01": rows}))

    def test_the_lines_are_below_the_hosts_and_need_no_owner(self):
        shown = self.shown(1)
        self.assertFalse([line for line in shown if line.startswith("NEEDS YOU")])
        self.assertGreater(shown.index("review item-1 #7 error: time"), next(n for n, line in enumerate(shown) if line.startswith("win-01")))

    def test_many_leave_room_for_the_hosts(self):
        shown = self.shown(9)
        reviews = [line for line in shown if "review" in line]
        self.assertEqual(reviews, ["review item-1 #7 error: time", "review item-2 #7 error: time", "+7 reviews"])
        # Nine items are open too, so the hosts are one line for each machine, and none is cut.
        self.assertEqual([line.split()[0] for line in shown if " admitted, " in line], ["m1", "m2"])
        self.assertLessEqual(len(shown), 15)
