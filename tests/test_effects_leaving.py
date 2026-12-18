"""What a session sends out is read before it goes: its texts, its commits and the branches it deletes."""

import json
import os
import unittest
from unittest import mock

from commands.protections import Answer
from effects.authority import ESCALATION, work_claim
from effects.leaving import GATES, Leaving
from effects.tools import Tools
from ledger import lease as L
from ledger.store import PushOutcome
from supervisor.scan import Scanner
from tests.support import git
from tests.test_effects_run import DESIGN_BRANCH, DOCS, HOST, ITEM_BRANCH, OTHER, REPO, IterationCase

ADDRESS = "100." + "101.102.103"
TOKEN = "ghp_" + "A1" * 18
CREDIT = "Generated " + "with Claude"
DASH = chr(0x2014)


class GitHub:
    """Each path and its answer; what was asked of a path that has none is a 404."""

    def __init__(self):
        self.answers, self.asked, self.down = {}, [], False

    def get(self, path):
        self.asked.append(path)
        if self.down:
            return Answer(None, None, {})
        body = self.answers.get(path)
        return Answer(404, {}, {}) if body is None else Answer(200, body, {})


class LeavingCase(IterationCase):
    def setUp(self):
        super().setUp()
        self.repo, self.github = self.tmp / "clone", GitHub()
        git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        for a in (("config", "user.name", "w"), ("config", "user.email", "w@vadgr.invalid"), ("config", "commit.gpgsign", "false")):
            git(self.repo, *a)
        self.base = self.commit("a.txt", "fine")
        git(self.repo, "update-ref", "refs/remotes/origin/main", self.base)
        self.tools = Tools(api=self.github, worktree=lambda repo: str(self.repo),
                           push_url=lambda repo: f"https://x.invalid/bot/{repo.partition('/')[2]}.git")

    def commit(self, name, text) -> str:
        (self.repo / name).write_text(text, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", name)
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def ask(self, kind, fields, claim=None):
        view = self.view()
        view.refresh()
        return Leaving(view, HOST, self.tools, Scanner(self.home)).why_not(kind, fields, claim or work_claim("item-1", 3))


class TextTests(LeavingCase):
    KINDS = {"open-pull-request": {"owner": "bot", "branch": ITEM_BRANCH, "base": "main", "title": "fix: a", "body": "what"},
             "edit-pull-request": {"number": "5", "title": "fix: a", "body": "what"},
             "comment": {"number": "5", "body": "what"},
             "issue": {"label": "vadgr-escalation", "title": "a", "of": "d", "assignee": "-", "body": "what"}}

    def setUp(self):
        super().setUp()
        self.assign()
        self.plan()
        for repo in (REPO, DOCS):
            self.github.answers[f"repos/{repo}/pulls/5"] = {"head": {"ref": ITEM_BRANCH}}

    def test_each_text_of_each_kind(self):
        for kind, fields in self.KINDS.items():
            for repo in (REPO, DOCS):
                self.assertIsNone(self.ask(kind, {"repo": repo, **fields}), kind)
                for name in ("title", "body"):
                    if name not in fields:
                        continue
                    for bad in (TOKEN, ADDRESS, CREDIT, DASH, "&" + "mdash;"):
                        why = self.ask(kind, {"repo": repo, **fields, name: f"one\n{bad} two"})
                        self.assertIn(name, why or "", (kind, bad))
                        self.assertNotIn(TOKEN, why)
                        self.assertNotIn(ADDRESS, why)

    def test_a_private_name_is_refused_where_the_public_reads(self):
        fields = self.KINDS["comment"]
        for bad in ("see D-" + "117", "in vadgr-" + "docs", "PLANS" + ".md says"):
            self.assertIn("private", self.ask("comment", {"repo": REPO, **fields, "body": bad}) or "", bad)
            self.assertIsNone(self.ask("comment", {"repo": DOCS, **fields, "body": bad}), bad)

    def test_a_credential_of_this_host(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "token-of-no-known-shape-7"}):
            self.assertIn("body", self.ask("comment", {"repo": DOCS, "number": "5", "body": "x token-of-no-known-shape-7"}) or "")

    def test_an_escalation_of_a_session_is_read_too(self):
        self.assertIsNotNone(self.ask("issue", {"repo": DOCS, **self.KINDS["issue"], "body": ADDRESS}, ESCALATION))

    def test_a_review_has_fixed_words(self):
        self.assertIsNone(self.ask("submit-review", {"repo": REPO, "number": "5", "head": "a" * 40, "host": HOST,
                                                     "gate": "code-review", "findings": "0", "model": "claude-fable-5-2"}))


class PushTests(LeavingCase):
    def gate(self, gate, head, result="pass", item="item-1", by=None):
        ledger = by or self.mine
        ledger.append("gate", {"item": item, "epoch": 3, "gate": gate, "head": head, "result": result, "why": ""})
        ledger.push()

    def passed(self, head, but=None, **kw):
        for gate in GATES:
            if gate != but:
                self.gate(gate, head, **kw)

    def push(self, commit, repo=REPO):
        return self.ask("push-branch", {"repo": repo, "branch": f"{HOST}/x", "commit": commit})

    def test_a_branch_named_after_a_machine(self):
        self.passed(self.base)
        fields = {"repo": REPO, "branch": f"{HOST}/at-{ADDRESS}", "commit": self.base}
        self.assertIn("the branch names a machine", self.ask("push-branch", fields) or "")

    def test_a_commit_of_another_form_reaches_no_command(self):
        for commit in ("--help", "main", self.base[:12]):
            self.assertIn("is not a full commit id", self.push(commit) or "", commit)

    def test_the_four_gates_of_that_commit(self):
        self.assertEqual(set(GATES), {"secrets", "attribution", "style", "public-text"})
        one = self.commit("b.txt", "two")
        why = self.push(one)
        self.assertTrue(all(gate in why for gate in GATES), why)
        for gate in GATES:
            one = self.commit("b.txt", f"without {gate}")
            self.passed(one, but=gate)
            why = self.push(one)
            self.assertEqual([g for g in GATES if g in why], [gate])
            self.gate(gate, one)
            for repo in (REPO, DOCS):
                self.assertIsNone(self.push(one, repo))

    def test_a_gate_that_refused_after_it_passed(self):
        one = self.commit("b.txt", "two")
        self.passed(one)
        self.gate("style", one, "refused")
        self.assertIn("style", self.push(one))
        self.gate("style", one)
        self.assertIsNone(self.push(one))

    def test_a_pass_of_another_commit_item_or_host_is_none(self):
        one = self.commit("b.txt", "two")
        self.passed(self.base)
        self.passed(one, item="item-2")
        self.passed(one, by=self.joined(OTHER))
        self.assertIsNotNone(self.push(one))

    def test_a_credential_in_a_commit_between(self):
        self.commit("b.txt", f"key {TOKEN}")
        one = self.commit("b.txt", "gone again")
        self.passed(one)
        self.assertIn("b.txt", self.push(one))

    def test_a_commit_that_is_gone_is_a_reason_and_no_error(self):
        self.assertIn("not in the clone", self.push("a" * 40))

    def test_a_field_that_is_no_commit_reaches_no_command(self):
        for commit in ("--all", "main", "a" * 39):
            self.assertIsNotNone(self.push(commit), commit)


class WhoseTests(LeavingCase):
    """A wrong number must not close, edit or comment on what is not the item's."""
    KINDS = {"edit-pull-request": {"title": "fix: a", "body": "what"}, "close-pull-request": {}, "comment": {"body": "what"}, "close-issue": {}}

    def setUp(self):
        super().setUp()
        self.assign()
        self.plan()

    def on(self, kind, repo=REPO):
        return self.ask(kind, {"repo": repo, "number": "5", **self.KINDS[kind]})

    def test_a_pull_request_of_the_item_or_of_the_design_of_its_iteration(self):
        for branch, ok in ((ITEM_BRANCH, True), (DESIGN_BRANCH, True), ("vadgr/1.14/item-2", False), ("fix/mine", False), (f"{HOST}/x", False)):
            self.github.answers[f"repos/{REPO}/pulls/5"] = {"head": {"ref": branch}}
            for kind in self.KINDS:
                why = self.on(kind)
                shared = branch == DESIGN_BRANCH and kind in ("close-pull-request", "close-issue")    # GitHub closes it by either
                self.assertEqual(why is None, ok and not shared, (branch, kind))
                self.assertTrue(ok and not shared or "#5" in why, why)

    def test_the_design_pull_request_is_of_every_item_of_the_iteration_and_closed_by_none(self):
        self.github.answers[f"repos/{REPO}/pulls/5"] = {"head": {"ref": DESIGN_BRANCH}}
        self.assertIn("design", self.on("close-pull-request"))
        self.assertIn("design", self.on("close-issue"))

    def test_a_place_where_somebody_asked_may_have_an_answer_and_nothing_more(self):
        def may(repo):
            return [kind for kind in self.KINDS if self.on(kind, repo) is None]
        for item, want in (("item-2", []), ("item-1", ["comment"])):
            self.mine.append("finding", {"item": item, "where": f"{DOCS}#5"})
            self.mine.push()
            self.assertEqual((may(DOCS), may(REPO)), (want, []), item)
        asked = {"request": "r1", "where": f"{REPO}#5", "detail": "x", "from": "github"}
        self.assertIs(L.conductor_record(self.mine, "owner-request", asked), PushOutcome.PUSHED)
        self.assertEqual(may(REPO), ["comment"])

    def test_no_answer_is_no_reason(self):
        self.github.down = True
        for kind in self.KINDS:
            with self.assertRaises(Exception):
                self.on(kind)

    def test_an_item_with_no_record(self):
        self.assertIn("no record", self.ask("close-pull-request", {"repo": REPO, "number": "5"}, work_claim("item-9", 3)))


class DeleteTests(LeavingCase):
    TIP, LATER, AWAY = "1" * 40, "2" * 40, "3" * 40

    def setUp(self):
        super().setUp()
        self.assign()
        self.plan()
        self.branch = f"{HOST}/x"
        self.at(self.TIP)

    def at(self, tip, repo="vadgr"):
        self.github.answers[f"repos/bot/{repo}/git/ref/heads/{self.branch}"] = {"object": {"sha": tip}}

    def pulls(self, branch, *rows, repo=REPO):
        self.github.answers[f"repos/{repo}/pulls?head=bot:{branch}&state=closed&per_page=100&page=1"] = [
            {"merged_at": at, "head": {"ref": branch, "sha": sha}} for at, sha in rows]

    def compared(self, sha, status, repo="vadgr"):
        self.github.answers[f"repos/bot/{repo}/compare/{self.TIP}...{sha}"] = {"status": status}

    def delete(self, repo=REPO):
        return self.ask("delete-branch", {"repo": repo, "branch": self.branch})

    def refused(self):
        self.assertIn(self.TIP[:12], self.delete() or "")

    def test_a_tip_that_nobody_kept(self):
        self.pulls(ITEM_BRANCH)
        self.pulls(DESIGN_BRANCH)
        self.refused()

    def test_the_head_of_a_merged_pull_request(self):
        for branch in (ITEM_BRANCH, DESIGN_BRANCH):
            for repo, name in ((REPO, "vadgr"), (DOCS, "docs")):
                self.github.answers.clear()
                self.at(self.TIP, name)
                self.pulls(ITEM_BRANCH, repo=repo)
                self.pulls(DESIGN_BRANCH, repo=repo)
                self.pulls(branch, (None, self.AWAY), ("2026-12-13T00:00:00Z", self.TIP), repo=repo)
                self.compared(self.AWAY, "diverged", name)
                self.assertIsNone(self.delete(repo), (branch, repo))

    def test_one_that_was_closed_and_not_merged(self):
        self.pulls(ITEM_BRANCH, (None, self.TIP))
        self.pulls(DESIGN_BRANCH)
        self.refused()

    def test_a_tip_behind_the_merged_head_and_one_past_it(self):
        self.pulls(ITEM_BRANCH)
        self.pulls(DESIGN_BRANCH, ("2026-12-13T00:00:00Z", self.LATER))
        for status, ok in (("ahead", True), ("behind", False), ("diverged", False)):
            self.compared(self.LATER, status)
            self.assertEqual(self.delete() is None, ok, status)

    def test_a_merged_head_that_is_gone(self):
        self.pulls(ITEM_BRANCH, ("2026-12-13T00:00:00Z", self.LATER))
        self.pulls(DESIGN_BRANCH)
        self.refused()

    def test_one_that_is_kept(self):
        self.pulls(ITEM_BRANCH)
        self.pulls(DESIGN_BRANCH)
        self.archived(OTHER, 1, branch=self.branch, commit=self.LATER)
        self.refused()
        self.archived(OTHER, 2, branch=self.branch, commit=self.TIP)
        self.assertIsNone(self.delete())
        self.assertIsNone(self.ask("delete-branch", {"repo": REPO, "branch": self.branch}, work_claim("item-2", 1)))

    def test_one_that_is_named_after_a_machine_can_go(self):
        self.branch = f"{HOST}/at-{ADDRESS}"
        self.at(self.TIP)
        self.archived(OTHER, 2, branch=self.branch, commit=self.TIP)
        self.assertIsNone(self.delete())

    def test_one_that_is_gone_needs_nothing(self):
        self.github.answers.clear()
        self.assertIsNone(self.delete())

    def test_no_answer_is_no_reason(self):
        self.github.down = True
        with self.assertRaises(Exception):
            self.delete()

    def test_an_item_with_no_record(self):
        self.assertIsNotNone(self.ask("delete-branch", {"repo": REPO, "branch": self.branch}, work_claim("item-9", 3)))


class EarlierHostTests(IterationCase):
    """The branches of an item's earlier hosts are its holder's to delete, once they are kept."""

    def setUp(self):
        super().setUp()
        self.assign(host=OTHER, epoch=1)
        self.plan(epoch=1)
        self.branch = f"{OTHER}/fix"
        self.pushed(OTHER, 1, branch=self.branch)
        self.assign(epoch=2)

    def test_after_the_archive_the_holder_deletes_it_and_does_nothing_else_with_it(self):
        self.assertIn("archive", self.why("delete-branch", self.branch, epoch=2))
        self.archived(OTHER, 1, branch=self.branch, commit="1" * 40)
        self.assertIsNone(self.why("delete-branch", self.branch, epoch=2))
        for kind in ("push-branch", "open-pull-request"):
            self.assertIn("not a branch of this host", self.why(kind, self.branch, epoch=2), kind)

    def test_another_branch_or_repository_of_that_host_is_not_the_items(self):
        self.archived(OTHER, 1, branch=self.branch, commit="1" * 40)
        self.assertIn("not a branch of this host", self.why("delete-branch", f"{OTHER}/other", epoch=2))
        self.assertIn("not a branch of this host", self.why("delete-branch", self.branch, DOCS, epoch=2))

    def test_a_push_of_a_host_that_did_not_hold_the_item(self):
        third = "vadgr-macos-01"
        self.pushed(third, 1, branch=f"{third}/fix")
        self.assertIn("not a branch of this host", self.why("delete-branch", f"{third}/fix", epoch=2))


if __name__ == "__main__":
    unittest.main()
