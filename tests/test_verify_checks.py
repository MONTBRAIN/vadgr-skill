"""The rules over one considered pull request: each gives no finding or one, from values alone."""

import ast
import hashlib
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from oracle.plans import Iteration
from verify import cells, checks
from verify.cells import ATTRIBUTES, CONVERTED, blob
from verify.checks import (GREEN, Finding, approval, branch, ci_row, design_held, diff_digest, evidence_digest,
                           item_gates, iteration, mode, product, review, review_app, tip_held)
from verify.closure import File
from verify.control import Mode
from verify.mode import Facts, Pull as ModePull
from verify.pulls import Pull, kind
from verify.records import Record
from verify.verdict import Verdict, dump

SKILL = Path(__file__).resolve().parents[1]
HEAD, TIP, OTHER = "a" * 40, "b" * 40, "c" * 40
APP, OWNER = 77, "the-owner"
D, E, M = "1" * 64, "2" * 64, "3" * 64
PRODUCT, DOCS, SKILL_REPO = "ORG/vadgr", "ORG/docs", "ORG/skill"
PRODUCTS = (PRODUCT, "ORG/vadgr-mobile")


def pull(ref="vadgr/4.2/x", repo=PRODUCT, number=5, head=HEAD):
    return Pull(repo, number, head, ref, 0)


def f(data: bytes, mode_: str = "100644") -> File:
    return File(mode_, data, blob(data))


def canon(rows) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()


class FindingTests(unittest.TestCase):
    def test_a_finding_has_one_of_six_kinds(self):
        self.assertEqual(Finding("ci", "wait", "x"), Finding(gate="ci", kind="wait", text="x"))
        for k in ("wait", "refused", "lost", "owner", "unread", "held"):
            Finding("g", k, "t")
        with self.assertRaises(ValueError):
            Finding("g", "fine", "t")


class BranchTests(unittest.TestCase):
    def test_a_products_branch_of_no_iteration_is_refused_and_no_other_is(self):
        self.assertEqual(branch("product", kind(pull("host-01/x"), "product")),
                         Finding("branch", "refused", "names no iteration branch"))
        self.assertEqual(branch("product", kind(pull("vadgr/04.2/x"), "product")).kind, "refused")
        for role, ref in (("product", "vadgr/4.2/x"), ("product", "vadgr/4.2/patch-vadgr-1.2.3"), ("docs", "host-01/x"),
                          ("docs", "vadgr/4.2/design"), ("skill", "anything")):
            with self.subTest(role=role, ref=ref):
                self.assertIsNone(branch(role, kind(pull(ref, repo=DOCS if role == "docs" else PRODUCT), role)))


def commit(sha, *parents):
    return {"sha": sha, "parents": [{"sha": p} for p in parents]}


class TipTests(unittest.TestCase):
    def test_the_tip_is_held_when_it_is_the_head_or_a_parent_of_a_listed_commit(self):
        self.assertIsNone(tip_held([commit(HEAD, OTHER)], HEAD, HEAD))
        self.assertIsNone(tip_held([commit(OTHER, TIP), commit(HEAD, OTHER)], HEAD, TIP))
        self.assertIsNone(tip_held([commit(OTHER, "d" * 40), commit(HEAD, OTHER, TIP)], HEAD, TIP))

    def test_behind_the_tip_is_refused(self):
        self.assertEqual(tip_held([commit(OTHER, "d" * 40), commit(HEAD, OTHER)], HEAD, TIP),
                         Finding("tip", "refused", "behind the tip"))

    def test_a_list_that_may_be_cut_or_is_not_this_heads_is_unread(self):
        rows = [commit(f"{i:040x}", f"{i + 1:040x}") for i in range(249)] + [commit(HEAD, TIP)]
        self.assertEqual(tip_held(rows, HEAD, TIP).kind, "unread")
        self.assertIsNone(tip_held(rows[1:], HEAD, TIP))
        self.assertEqual(tip_held([commit(OTHER, TIP)], HEAD, TIP).kind, "unread")
        for bad in ([{"sha": HEAD}], [{"sha": HEAD, "parents": [{"sha": 3}]}], ["x"], [{"parents": []}]):
            with self.subTest(bad=bad):
                self.assertEqual(tip_held(bad, HEAD, TIP).kind, "unread")


def run(name="test", status="completed", conclusion="success", app=1, head=HEAD, summary=None, at="2026-12-08T01:00:00Z",
        id_=1):
    return {"name": name, "status": status, "conclusion": conclusion, "app": None if app is None else {"id": app},
            "head_sha": head, "completed_at": at if status == "completed" else None, "id": id_,
            "output": {"title": "", "summary": summary, "text": None}}


class CiTests(unittest.TestCase):
    def ci(self, runs, total=None):
        return ci_row(runs, len(runs) if total is None else total, APP)

    def test_the_conclusions_of_a_green_row(self):
        self.assertIsNone(self.ci([run()]))
        self.assertIsNone(self.ci([run(), run("lint", conclusion="skipped"), run("x", conclusion="neutral")]))
        self.assertEqual(self.ci([run(conclusion="failure"), run("lint", conclusion="cancelled")]),
                         Finding("ci", "refused", "not green: lint, test"))
        self.assertEqual(self.ci([run(conclusion="skipped")]), Finding("ci", "refused", "no check succeeded"))

    def test_a_run_that_runs_or_no_run_waits(self):
        self.assertEqual(self.ci([run(status="queued", conclusion=None)]).kind, "wait")
        self.assertEqual(self.ci([run(), run("lint", status="in_progress", conclusion=None)]).kind, "wait")
        self.assertEqual(self.ci([]).kind, "wait")

    def test_the_review_apps_review_run_is_left_out_and_another_apps_is_kept(self):
        self.assertIsNone(self.ci([run(), run("review", app=APP, conclusion="failure")]))
        self.assertIsNone(self.ci([run(), run("review", app=APP, status="in_progress", conclusion=None)]))
        self.assertEqual(self.ci([run(), run("review", app=9, conclusion="failure")]).kind, "refused")
        self.assertEqual(self.ci([run("review", app=APP)]).kind, "wait")

    def test_rows_unlike_the_total_or_of_another_shape_are_unread(self):
        self.assertEqual(self.ci([run()], total=2).kind, "unread")
        self.assertEqual(self.ci(["x"]).kind, "unread")
        self.assertEqual(self.ci([{"status": "completed"}]).kind, "unread")
        self.assertEqual(ci_row([run()], "1", APP).kind, "unread")

    def test_green_is_here_alone(self):
        from gates import delivery
        self.assertEqual(GREEN, ("success", "skipped", "neutral"))
        self.assertFalse(hasattr(delivery, "GREEN") or hasattr(delivery, "_GREEN"))


class ReviewTests(unittest.TestCase):
    def check(self, verdict="pass", diff=D, evidence=E, manifest=M, **kw):
        conclusion = {"pass": "success", "fail": "failure", "error": "failure"}[verdict]
        summary = dump(Verdict(verdict, "claude-fable-5-2", diff, evidence, manifest, ("diff",) if verdict == "fail" else ()))
        return run("review", app=kw.pop("app", APP), conclusion=kw.pop("conclusion", conclusion), summary=kw.pop("summary", summary),
                   **kw)

    def test_the_review_app_is_the_one_app_of_the_required_check_named_review(self):
        self.assertEqual(review_app([("test", None), ("review", APP)]), APP)
        self.assertIsNone(review_app([]))
        self.assertIsNone(review_app([("test", 3)]))
        self.assertIsNone(review_app([("review", None)]))
        self.assertIsNone(review_app([("review", APP), ("review", 9)]))
        self.assertIsNone(review_app([("review", APP), ("review", None)]))

    def test_no_review_app_is_the_owners(self):
        self.assertEqual(review([self.check()], None, HEAD, D, E),
                         Finding("review", "owner", "the rules name no review app"))

    def test_a_pass_on_this_head_with_both_digests_passes(self):
        self.assertIsNone(review([self.check()], APP, HEAD, D, E))
        self.assertIsNone(review([self.check(manifest="4" * 64)], APP, HEAD, D, E))

    def test_missing_running_error_or_another_digest_waits(self):
        for runs in ([], [self.check(app=9)], [self.check(head=OTHER)], [run("review", app=APP, status="in_progress", conclusion=None)],
                     [self.check("error")], [self.check(diff="5" * 64)], [self.check(evidence="6" * 64)]):
            with self.subTest(runs=runs):
                self.assertEqual(review(runs, APP, HEAD, D, E).kind, "wait")

    def test_a_fail_is_refused(self):
        self.assertEqual(review([self.check("fail")], APP, HEAD, D, E), Finding("review", "refused", "the review failed"))

    def test_a_summary_that_does_not_read_or_a_conclusion_unlike_its_verdict_is_unread(self):
        good = dump(Verdict("pass", "claude-fable-5-2", D, E, M))
        for summary in (good[:-1] + ',"x":1}', good.replace('"model":"claude-fable-5-2",', ""), good + " more", None):
            with self.subTest(summary=summary):
                self.assertEqual(review([self.check(summary=summary)], APP, HEAD, D, E).kind, "unread")
        self.assertEqual(review([self.check(conclusion="failure")], APP, HEAD, D, E).kind, "unread")
        self.assertEqual(review([self.check("fail", conclusion="success")], APP, HEAD, D, E).kind, "unread")

    def test_of_two_checks_the_newest_decides(self):
        old, new = self.check("fail", at="2026-12-08T01:00:00Z", id_=1), self.check(at="2026-12-08T02:00:00Z", id_=2)
        self.assertIsNone(review([new, old], APP, HEAD, D, E))
        self.assertEqual(review([old, self.check("fail", at="2026-12-08T03:00:00Z", id_=3), new], APP, HEAD, D, E).kind, "refused")
        same = self.check("fail", at="2026-12-08T02:00:00Z", id_=3)
        self.assertEqual(review([new, same], APP, HEAD, D, E).kind, "refused")
        early = self.check("fail", at="2026-12-08T01:00:00Z", id_=9)
        self.assertIsNone(review([early, new], APP, HEAD, D, E))
        running = run("review", app=APP, status="in_progress", conclusion=None, id_=4)
        self.assertEqual(review([new, running], APP, HEAD, D, E).kind, "wait")


class DigestTests(unittest.TestCase):
    BASE = {"a.py": f(b"1"), "b.py": f(b"2"), "run.sh": f(b"x", "100755"), "e2e_evidence/v-0.1.0/r.txt": f(b"e")}

    def test_the_rows_that_differ(self):
        head = {**self.BASE, "a.py": f(b"changed"), "c.py": f(b"new"), "run.sh": f(b"x", "100644")}
        del head["b.py"]
        want = [["a.py", "100644", blob(b"changed")], ["b.py", None, None], ["c.py", "100644", blob(b"new")],
                ["run.sh", "100644", blob(b"x")]]
        self.assertEqual(diff_digest(self.BASE, head), canon(want))

    def test_a_submodule_and_an_unread_file_are_rows_by_their_ids(self):
        head = {**self.BASE, "sub": File("160000", None, OTHER), "a.py": File("100644", None, "d" * 40)}
        self.assertEqual(diff_digest(self.BASE, head), canon([["a.py", "100644", "d" * 40], ["sub", "160000", OTHER]]))

    def test_evidence_paths_are_left_out_and_equal_trees_give_the_empty_list(self):
        head = {**self.BASE, "e2e_evidence/v-0.1.0/r.txt": f(b"other"), "e2e_evidence/new.txt": f(b"n")}
        self.assertEqual(diff_digest(self.BASE, head), canon([]))
        self.assertEqual(diff_digest(self.BASE, dict(self.BASE)), canon([]))
        self.assertEqual(diff_digest({}, {}), canon([]))

    def test_the_rows_are_sorted_by_the_bytes_of_the_path(self):
        head = {**self.BASE, "a/x": f(b"1"), "a.b": f(b"2"), "a-c": f(b"3")}
        self.assertEqual(diff_digest(self.BASE, head),
                         canon([["a-c", "100644", blob(b"3")], ["a.b", "100644", blob(b"2")], ["a/x", "100644", blob(b"1")]]))

    def test_the_evidence_digest_is_the_folders_rows(self):
        folder = "e2e_evidence/vadgr-0.7.0/"
        files = {f"{folder}.gitattributes": f(ATTRIBUTES), f"{folder}w/r.txt": f(b"r"), "e2e_evidence/other-0.1.0/x": f(b"x"),
                 "src/a.py": f(b"a")}
        want = [[f"{folder}.gitattributes", "100644", blob(ATTRIBUTES)], [f"{folder}w/r.txt", "100644", blob(b"r")]]
        self.assertEqual(evidence_digest(files, folder), canon(want))
        moved = {k: v for k, v in files.items() if k != "src/a.py"}
        self.assertEqual(evidence_digest(moved, folder), evidence_digest(files, folder))
        self.assertEqual(evidence_digest(files, "e2e_evidence/none-0.1.0/"), canon([]))


def item(state="ready", head=HEAD, repo=PRODUCT, phase=4, iteration_=2, minor="0.7.0", epoch=3, name="x"):
    body = {"item": name, "epoch": epoch, "state": state, "head": head, "from": "proving", "why": "", "phase": phase,
            "iteration": iteration_, "repo": repo, "minor": minor}
    return Record(id=f"r{epoch}", host="vadgr-win-01", kind="item", at="2026-12-08T00:00:00Z", body=body)


FOLDER = "e2e_evidence/vadgr-0.7.0/"
ROWS = ["100644 blob " + "e" * 40 + "\tsrc/a.py"]


class ItemTests(unittest.TestCase):
    def setUp(self):
        from tests.test_verify_parts import BOOK as TEXT
        self.files = {"E2E/0.7.0/e2e.md": f(TEXT.encode("utf-8")), "src/a.py": f(b"a")}
        self.committed = {f"{FOLDER}.gitattributes": f(ATTRIBUTES), f"{FOLDER}w/r.txt": f(b"r")}
        self.spies = {}
        for name in ("every", "closing", "evidence"):
            patcher = mock.patch.object(cells, name, return_value="")
            self.spies[name] = patcher.start()
            self.addCleanup(patcher.stop)

    def gates(self, records, p=None, role="product", files=None, committed=None, products=PRODUCTS):
        p = p or pull()
        return item_gates(p, kind(p, role), records, self.files if files is None else files, ROWS, {"hosts": []},
                          self.committed if committed is None else committed, products)

    def test_a_ready_item_on_this_head_with_every_rule_passing_has_no_finding(self):
        self.assertEqual(self.gates([item()]), [])
        q = cells.qualified(ROWS)
        self.assertEqual(self.spies["every"].call_args.args[1:], ([item()], "x", q))
        self.assertEqual(self.spies["closing"].call_args.args[1:], ([item()], "x", q, {"hosts": []}))
        self.assertEqual(self.spies["evidence"].call_args.args, ([item()], "x", q, {blob(ATTRIBUTES), blob(b"r")}))

    def test_no_record_waits(self):
        self.assertEqual(self.gates([]), [Finding("item", "wait", "no record of item x")])

    def test_a_record_that_cannot_be_read_is_unread(self):
        bad = item()
        bad.body["epoch"] = "3"
        self.assertEqual(self.gates([bad]), [Finding("item", "unread", "the record of item x cannot be read")])

    def test_another_repository_or_iteration_is_refused(self):
        self.assertEqual([g.kind for g in self.gates([item(repo="ORG/other")]) if g.gate == "item"], ["refused"])
        self.assertEqual([g.kind for g in self.gates([item(iteration_=3)]) if g.gate == "item"], ["refused"])
        self.assertEqual([g.kind for g in self.gates([item(phase=5)]) if g.gate == "item"], ["refused"])

    def test_another_state_or_head_waits(self):
        self.assertEqual(self.gates([item(state="implementing")]), [Finding("item", "wait", "the item is implementing")])
        self.assertEqual(self.gates([item(head=OTHER)]), [Finding("item", "wait", "the item is ready on another head")])
        self.assertEqual(self.gates([item(state="implementing", epoch=3), item(epoch=4)]), [])

    def test_no_runbook_or_an_unreadable_one_is_refused(self):
        got = self.gates([item()], files={"src/a.py": f(b"a")})
        self.assertEqual(got, [Finding("cells", "refused", "no runbook at E2E/0.7.0/e2e.md")])
        for data in (b"\xff\xfe", b"# Runbook\n\n## Part A\n\n| id | action |\n|---|---|\n| A1 |\n"):
            with self.subTest(data=data):
                got = self.gates([item()], files={"E2E/0.7.0/e2e.md": f(data)})
                self.assertEqual([(g.gate, g.kind) for g in got], [("cells", "refused")])

    def test_a_runbook_the_fetch_job_did_not_read_raises_not_fetched(self):
        """Its bytes go through bytes_of: a runbook not read is no runbook that does not read."""
        from verify.record import NotFetched
        unread = File("100644", None, blob(b"# Runbook\n"))
        with self.assertRaises(NotFetched):
            self.gates([item()], files={"E2E/0.7.0/e2e.md": unread})

    def test_each_rule_reason_is_a_wait(self):
        for name, gate in (("every", "cells"), ("closing", "closing"), ("evidence", "evidence")):
            with self.subTest(name=name):
                self.spies[name].return_value = "why"
                self.assertEqual(self.gates([item()]), [Finding(gate, "wait", "why")])
                self.spies[name].return_value = ""

    def test_the_attributes_file_below_the_folders_top_is_converted(self):
        below = {f"{FOLDER}w/.gitattributes": f(ATTRIBUTES), f"{FOLDER}w/r.txt": f(b"r")}
        self.assertEqual(self.gates([item()], committed=below), [Finding("evidence", "wait", CONVERTED)])
        wrong = {f"{FOLDER}.gitattributes": f(b"* text\n"), f"{FOLDER}w/.gitattributes": f(ATTRIBUTES)}
        self.assertEqual(self.gates([item()], committed=wrong), [Finding("evidence", "wait", CONVERTED)])

    def test_the_evidence_rule_sees_the_blobs_of_the_items_folder_only(self):
        whole = {**self.committed, "e2e_evidence/other-0.1.0/x.txt": f(b"x"), "PLANS.md": f(b"p")}
        self.assertEqual(self.gates([item()], committed=whole), [])
        self.assertEqual(self.spies["evidence"].call_args.args[3], {blob(ATTRIBUTES), blob(b"r")})

    LOG = "| Patch | Repo | Phase | Found by | What it fixed |\n|---|---|---|---|---|\n| `0.7.1` | `vadgr` | 4 | `A1` | x |\n"
    PATCH = "patch-vadgr-0.7.1"

    def patch(self, log=None, role="product", minor="0.7.1"):
        """The gates of that patch, its folders and its runbook of its own version, with that text as the patch log."""
        committed = {path.replace("0.7.0", "0.7.1"): file for path, file in self.committed.items()}
        if log is not None:
            committed["general/PATCHES.md"] = f(log)
        records = [item(name=self.PATCH, minor=minor), cell_record(Q1, name=self.PATCH)]
        p = pull(f"vadgr/4.2/{self.PATCH}") if role == "product" else pull(f"vadgr/4.2/{self.PATCH}", repo=DOCS, head=OTHER)
        files = {path.replace("0.7.0", "0.7.1"): file for path, file in self.files.items()}
        return self.gates(records, p=p, role=role, files=files, committed=committed)

    def test_a_patch_is_an_item_named_by_its_branch(self):
        for role in ("product", "docs"):
            self.assertEqual(self.patch(self.LOG.encode(), role), [], role)

    def test_the_evidence_of_a_patch_holds_its_row_of_the_log(self):
        want = [Finding("evidence", "wait", "general/PATCHES.md has no row of vadgr 0.7.1")]
        for text in (None, "", self.LOG.replace("0.7.1", "0.7.2"), self.LOG.replace("`vadgr`", "`vadgr-mobile`"), self.LOG.replace("`A1`", "")):
            for role in ("product", "docs"):
                with self.subTest(text=text, role=role):
                    self.assertEqual(self.patch(None if text is None else text.encode(), role), want)
        self.assertEqual(self.patch(b"\xff"), want)

    def test_a_patch_with_no_evidence_and_no_row_is_told_the_first_reason(self):
        self.spies["evidence"].return_value = "no evidence of A1"
        for role in ("product", "docs"):
            self.assertEqual([f.text for f in self.patch(None, role)], ["no evidence of A1"], role)

    def test_a_patch_whose_record_has_another_version_is_refused(self):
        for role in ("product", "docs"):
            self.assertEqual(self.patch(self.LOG.encode(), role, minor="0.7.0"),
                             [Finding("item", "refused", "the item is of version 0.7.0")], role)

    def test_an_evidence_pull_request_needs_a_record_of_a_product_and_no_state(self):
        p = pull(repo=DOCS, head=OTHER)
        records = [item(state="proving"), cell_record(Q1)]
        self.assertEqual(self.gates(records, p=p, role="docs"), [])
        self.spies["every"].assert_not_called()
        self.spies["closing"].assert_not_called()
        self.assertEqual([(g.gate, g.kind) for g in self.gates([item(repo=DOCS)], p=p, role="docs")], [("item", "refused")])

    def test_an_evidence_pull_requests_item_must_be_of_a_product_repository(self):
        p = pull(repo=DOCS, head=OTHER)
        for repo in (SKILL_REPO, "ORG/elsewhere"):
            with self.subTest(repo=repo):
                got = self.gates([item(repo=repo), cell_record(Q1)], p=p, role="docs")
                self.assertEqual([(g.gate, g.kind) for g in got], [("item", "refused")])
        mobile = {"e2e_evidence/vadgr-mobile-0.7.0/.gitattributes": f(ATTRIBUTES)}
        self.assertEqual(self.gates([item(repo="ORG/vadgr-mobile"), cell_record(Q1)], p=p, role="docs", committed=mobile), [])

    def test_the_item_path_takes_the_qualified_hash_from_the_heads_rows(self):
        """The cell records' hashes do not count for an item: its head's rows give it."""
        self.assertEqual(self.gates([item(), cell_record(Q1), cell_record(Q2, head=OTHER)]), [])
        self.assertEqual(self.spies["every"].call_args.args[3], cells.qualified(ROWS))
        self.assertEqual(self.spies["evidence"].call_args.args[2], cells.qualified(ROWS))

    def test_the_evidence_path_takes_the_hash_the_cell_records_name_on_the_items_head(self):
        p = pull(repo=DOCS, head=OTHER)
        records = [item(), cell_record(Q1), cell_record(Q1, platform="linux"), cell_record(Q2, head=OTHER)]
        self.assertEqual(self.gates(records, p=p, role="docs"), [])
        self.assertEqual(self.spies["evidence"].call_args.args[2], Q1)
        self.assertNotEqual(Q1, cells.qualified(ROWS))

    def test_a_head_that_no_cell_was_run_on_takes_the_hash_that_its_gates_name(self):
        """A commit that changes only runbooks or evidence has the same qualified tree, so no cell runs again."""
        p = pull(repo=DOCS, head=OTHER)
        older = cell_record(Q1, head=OTHER)
        self.assertEqual(self.gates([item(), older, gate_record(Q1)], p=p, role="docs"), [])
        self.assertEqual(self.spies["evidence"].call_args.args[2], Q1)
        for more in (gate_record(Q2, head=OTHER), gate_record(Q2, name="y"), gate_record(None), replace(gate_record(Q2), opaque=True)):
            self.assertEqual(self.gates([item(), older, gate_record(Q1), more], p=p, role="docs"), [], more.body)
        for records in ([gate_record(Q1), gate_record(Q2)], [cell_record(Q1), gate_record(Q2)], [gate_record(None)], [gate_record(5)], [gate_record([Q1])],
                        [cell_record([Q1])]):
            got = self.gates([item(), *records], p=p, role="docs")
            self.assertEqual([(g.gate, g.kind) for g in got], [("evidence", "unread")], [r.body for r in records])

    def test_no_hash_or_two_on_the_items_head_is_unread(self):
        p = pull(repo=DOCS, head=OTHER)
        for records in ([item()], [item(), cell_record(Q1, head=OTHER)], [item(), cell_record(Q1), cell_record(Q2)]):
            with self.subTest(records=len(records)):
                self.spies["evidence"].reset_mock()
                got = self.gates(records, p=p, role="docs")
                self.assertEqual([(g.gate, g.kind) for g in got], [("evidence", "unread")])
                self.spies["evidence"].assert_not_called()

    def test_a_cell_record_that_cannot_be_read_is_unread_on_the_evidence_path(self):
        p = pull(repo=DOCS, head=OTHER)
        bad = Record(id=None, host=None, kind="cell", at=None, body={}, opaque=True, raw="x")
        got = self.gates([item(), cell_record(Q1), bad], p=p, role="docs")
        self.assertEqual([(g.gate, g.kind) for g in got], [("evidence", "unread")])


Q1, Q2 = "4" * 64, "5" * 64


def cell_record(q, head=HEAD, platform="windows", name="x"):
    body = {"item": name, "platform": platform, "head": head, "qualified": q, "part": "A", "result": "pass", "cells": {},
            "definitions": {}}
    return Record(id=f"c{q[:4]}{platform}", host="vadgr-win-01", kind="cell", at="2026-12-08T00:00:00Z", body=body)


def gate_record(q, head=HEAD, name="x"):
    body = {"item": name, "epoch": 1, "gate": "evidence", "head": head, "result": "pass", "why": "", **({} if q is None else {"qualified": q})}
    return Record(id=f"g{str(q)[:4]}", host="vadgr-win-01", kind="gate", at="2026-12-08T00:00:00Z", body=body)


def merged_row(ref="vadgr/4.2/x", sha=HEAD, merged="2026-12-08T03:00:00Z", login="vadgr-bot", state="closed", number=5):
    return {"number": number, "state": state, "merged_at": merged, "user": {"login": login},
            "head": {"ref": ref, "sha": sha}, "created_at": "2026-12-08T00:00:00Z"}


class ProductTests(unittest.TestCase):
    """The product gate of an evidence pull request: its product pull request is open, or merged once."""
    MACHINE = "vadgr-bot"

    def gate(self, records, rows=None, open_pulls=(), p=None, products=PRODUCTS):
        p = p or pull(repo=DOCS, head=OTHER)
        return product(p, kind(p, "docs"), records, products, self.MACHINE, list(open_pulls), rows or {})

    def test_an_open_considered_product_pull_request_passes(self):
        self.assertIsNone(self.gate([item()], open_pulls=[pull()]))

    def test_exactly_one_merged_row_on_its_branch_passes(self):
        self.assertIsNone(self.gate([item()], {PRODUCT: [merged_row()]}))
        self.assertIsNone(self.gate([item()], {PRODUCT: [merged_row(login="VADGR-Bot")]}))

    def test_no_product_pull_request_yet_waits(self):
        self.assertEqual(self.gate([item()]).kind, "wait")
        for row in (merged_row(ref="vadgr/4.2/y"), merged_row(login="someone"), merged_row(state="open", merged=None)):
            with self.subTest(row=row):
                self.assertEqual(self.gate([item()], {PRODUCT: [row]}).kind, "wait")
        self.assertEqual(self.gate([item()], open_pulls=[pull("vadgr/4.2/y")]).kind, "wait")

    def test_closed_without_a_merge_is_refused(self):
        self.assertEqual(self.gate([item()], {PRODUCT: [merged_row(merged=None)]}),
                         Finding("product", "refused", "its product pull request was closed without a merge"))

    def test_two_merged_rows_on_its_branch_are_unread(self):
        rows = {PRODUCT: [merged_row(number=5), merged_row(number=6, sha=OTHER)]}
        self.assertEqual(self.gate([item()], rows).kind, "unread")

    def test_the_merged_rows_head_unlike_the_item_records_is_unread(self):
        self.assertEqual(self.gate([item()], {PRODUCT: [merged_row(sha=OTHER)]}).kind, "unread")

    def test_only_the_item_records_repository_is_searched(self):
        mobile = "ORG/vadgr-mobile"
        self.assertEqual(self.gate([item()], {mobile: [merged_row()]}).kind, "wait")
        self.assertEqual(self.gate([item()], open_pulls=[pull(repo=mobile)]).kind, "wait")
        self.assertIsNone(self.gate([item(repo=mobile)], {mobile: [merged_row()]}))

    def test_a_skill_repository_item_fails_the_product_gate(self):
        got = self.gate([item(repo=SKILL_REPO)], {SKILL_REPO: [merged_row()]}, open_pulls=[pull(repo=SKILL_REPO)])
        self.assertEqual((got.gate, got.kind), ("product", "refused"))

    def test_no_item_record_searches_every_product(self):
        self.assertIsNone(self.gate([], open_pulls=[pull(repo="ORG/vadgr-mobile")]))
        self.assertEqual(self.gate([]).kind, "wait")

    def test_a_record_or_a_row_that_cannot_be_read_is_unread_or_raises(self):
        bad = item()
        bad.body["epoch"] = "3"
        self.assertEqual(self.gate([bad]).kind, "unread")
        with self.assertRaises(ValueError):
            self.gate([item()], {PRODUCT: [{"number": 5, "head": "x"}]})


def iteration_of(phase, number, **versions):
    return Iteration(phase, number, {k: tuple(v) for k, v in versions.items()})


ORDER = [iteration_of(4, 1, vadgr=["0.6.0"]), iteration_of(4, 2, vadgr=["0.7.0", "0.7.1"], **{"vadgr-mobile": ["0.5.2"]})]


class IterationTests(unittest.TestCase):
    def it(self, ref, role="product", tags=(), open_name="4.2", repo=PRODUCT, waiting=(), order=ORDER):
        p = pull(ref, repo=repo)
        return iteration(p, kind(p, role), order, list(tags), open_name, list(waiting))

    def test_an_item_of_the_open_iteration_passes_and_of_another_is_refused(self):
        self.assertIsNone(self.it("vadgr/4.2/x"))
        self.assertEqual(self.it("vadgr/4.1/x").kind, "refused")
        self.assertEqual(self.it("vadgr/4.2/x", open_name=None).kind, "refused")

    def test_an_item_named_design_in_a_product_is_refused(self):
        self.assertEqual(self.it("vadgr/4.2/design"),
                         Finding("iteration", "refused", "an item named design: a design pull request is in the documents only"))

    def test_a_patch_is_the_next_one_of_its_repository_on_the_iteration_that_it_patches(self):
        ref, tags = "vadgr/4.2/patch-vadgr-0.7.2", ["v0.7.1", "v0.6.0"]
        for open_name in ("4.2", "4.3", None):
            self.assertIsNone(self.it(ref, tags=tags, open_name=open_name))
        cases = {"another repository": ("vadgr/4.2/patch-vadgr-mobile-0.7.2", tags), "a version with a tag": (ref, [*tags, "v0.7.2"]),
                 "one too high": ("vadgr/4.2/patch-vadgr-0.7.3", tags), "no tag": (ref, []), "a tag of another form": (ref, ["v0.7.1-rc1"]),
                 "another iteration": ("vadgr/4.1/patch-vadgr-0.7.2", tags), "an iteration that is none": ("vadgr/4.9/patch-vadgr-0.7.2", tags),
                 "a version of the plan": ("vadgr/4.2/patch-vadgr-0.7.1", ["v0.7.0"]), "a line of no row": ("vadgr/4.2/patch-vadgr-0.8.1", ["v0.8.0"])}
        for name, (branch, given) in cases.items():
            with self.subTest(case=name):
                got = self.it(branch, tags=given)
                self.assertEqual((got.gate, got.kind), ("iteration", "refused"))

    def test_a_patch_carries_no_merge_that_is_not_released(self):
        ref, tags = "vadgr/4.2/patch-vadgr-0.7.2", ["v0.7.1"]
        self.assertEqual(self.it(ref, tags=tags, waiting=[41, 44]), Finding("iteration", "wait", "#41, #44 merged and not released"))
        self.assertIsNone(self.it("vadgr/4.2/x", tags=tags, waiting=[41]))

    def test_a_design_needs_a_row_of_the_plan(self):
        self.assertIsNone(self.it("vadgr/4.1/design", role="docs", repo=DOCS))
        self.assertEqual(self.it("vadgr/4.9/design", role="docs", repo=DOCS).kind, "refused")

    def test_when_the_modes_cannot_be_computed_the_iteration_is_unread(self):
        for ref, role, repo in (("vadgr/4.2/x", "product", PRODUCT), ("vadgr/4.2/design", "docs", DOCS)):
            p = pull(ref, repo=repo)
            got = iteration(p, kind(p, role), [], [], None, [], unknown="no mode can be computed")
            self.assertEqual((got.gate, got.kind), ("iteration", "unread"), ref)
        self.assertEqual(self.it("vadgr/4.2/x", open_name=None).kind, "refused")

    def test_other_kinds_have_no_iteration_gate(self):
        self.assertIsNone(self.it("vadgr/4.9/x", role="docs", repo=DOCS))
        self.assertIsNone(self.it("host-01/x"))


def review_row(state, head=HEAD, at="2026-12-08T01:00:00Z", login=OWNER):
    return {"user": {"login": login}, "state": state, "commit_id": head, "submitted_at": at}


class ApprovalTests(unittest.TestCase):
    def test_his_latest_deciding_review_must_approve_this_head(self):
        self.assertIsNone(approval([review_row("APPROVED")], OWNER, HEAD))
        self.assertEqual(approval([review_row("APPROVED", head=OTHER)], OWNER, HEAD),
                         Finding("approval", "wait", f"the owner has not approved {HEAD[:12]}"))
        self.assertIsNone(approval([review_row("APPROVED"), review_row("COMMENTED", at="2026-12-08T02:00:00Z")], OWNER, HEAD))
        self.assertEqual(approval([review_row("APPROVED"), review_row("CHANGES_REQUESTED", at="2026-12-08T02:00:00Z")],
                                  OWNER, HEAD).kind, "wait")
        self.assertEqual(approval([review_row("APPROVED", login="someone")], OWNER, HEAD).kind, "wait")
        self.assertEqual(approval([], OWNER, HEAD).kind, "wait")

    def test_the_mode_of_each_kind(self):
        modes = {"4.1": "B", "4.2": "A", "4.3": "B"}
        cases = [("vadgr/4.1/x", "product", "4.2", "B"), ("vadgr/4.2/x", "product", "4.3", "A"),
                 ("vadgr/4.1/design", "docs", "4.2", "B"), ("vadgr/4.2/design", "docs", "4.3", "A"),
                 ("vadgr/4.1/patch-vadgr-0.6.1", "product", "4.2", "A"), ("vadgr/4.1/patch-vadgr-0.6.1", "product", "4.3", "B"),
                 ("vadgr/4.2/x", "docs", "4.3", "B"), ("host-01/x", "docs", "4.3", "B"), ("anything", "skill", "4.2", "A"),
                 ("anything", "skill", "4.3", "B"), ("vadgr/4.9/x", "product", "4.3", "A")]
        for ref, role, open_name, want in cases:
            with self.subTest(ref=ref, role=role, open_name=open_name):
                self.assertEqual(mode(kind(pull(ref), role), modes, open_name), want)

    def test_a_mode_that_cannot_be_read_or_no_open_iteration_is_a(self):
        for ref, role in (("vadgr/4.1/x", "product"), ("vadgr/4.1/design", "docs"), ("anything", "skill")):
            with self.subTest(ref=ref, role=role):
                self.assertEqual(mode(kind(pull(ref), role), None, "4.3"), "A")
        self.assertEqual(mode(kind(pull("anything"), "skill"), {"4.3": "B"}, None), "A")


def design_pull(merged, approved, created="2026-12-08T00:00:00Z", number=2):
    return ModePull("docs", number, 4, 2, True, created, merged, approved)


class DesignTests(unittest.TestCase):
    IT = ORDER[1]

    def held(self, *pulls, record=Mode("A", None, ""), schedule=None):
        return design_held(self.IT, Facts(tuple(pulls), {}), record, schedule or {"4.2": "A"})

    def test_an_approved_design_passes(self):
        self.assertIsNone(self.held(design_pull("2026-12-08T02:00:00Z", "2026-12-08T01:00:00Z")))
        self.assertIsNone(self.held(design_pull("2026-12-08T02:00:00Z", "2026-12-08T02:00:00Z")))
        self.assertIsNone(self.held())

    def test_one_merged_before_his_approval_or_with_none_is_the_owners(self):
        for approved in ("2026-12-08T03:00:00Z", None):
            with self.subTest(approved=approved):
                got = self.held(design_pull("2026-12-08T02:00:00Z", approved))
                self.assertEqual((got.gate, got.kind), ("design", "owner"))

    def test_one_merged_before_his_mode_a_in_a_scheduled_b_iteration_is_exempt(self):
        late = Mode("A", "2026-12-08T05:00:00Z", "")
        early = design_pull("2026-12-08T02:00:00Z", None)
        self.assertIsNone(self.held(early, record=late, schedule={"4.2": "B"}))
        self.assertEqual(self.held(early, record=late, schedule={"4.2": "A"}).kind, "owner")
        self.assertEqual(self.held(design_pull("2026-12-08T06:00:00Z", None), record=late, schedule={"4.2": "B"}).kind, "owner")

    def test_an_unmerged_design_or_an_implementation_is_not_judged(self):
        self.assertIsNone(self.held(design_pull(None, None)))
        impl = ModePull("vadgr", 3, 4, 2, False, "2026-12-08T00:00:00Z", "2026-12-08T02:00:00Z", None)
        self.assertIsNone(self.held(impl))
        other = ModePull("docs", 4, 4, 1, True, "2026-12-08T00:00:00Z", "2026-12-08T02:00:00Z", None)
        self.assertIsNone(self.held(other))


class PureTests(unittest.TestCase):
    def test_the_modules_import_only_the_standard_library_verify_and_oracle(self):
        for name in ("checks.py", "verdict.py"):
            tree = ast.parse((SKILL / "verify" / name).read_text(encoding="utf-8"))
            names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            names |= {m.split(".")[0] for m in modules}
            with self.subTest(name=name):
                self.assertLessEqual(names, {"__future__", "dataclasses", "hashlib", "json", "re", "typing", "verify", "oracle"})
                self.assertNotIn("verify.api", modules)
                self.assertNotIn("subprocess", names)
        self.assertTrue(callable(checks.tip_held))


if __name__ == "__main__":
    unittest.main()
