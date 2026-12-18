import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import ControlCase, VERSION_ONE, host
from tests.fake_github import FakeGitHub
from tests.support import git

from commands import resume
from commands.machine_lock import host_platform
from effects import run as run_
from effects.authority import Authority, work_claim, request_claim, ESCALATION
from effects.branches import archive_ref
from effects.kinds import Found, Kind, key
from ledger import lease as L
from ledger.records import Lease
from ledger.store import Ledger
from supervisor import machine as M
from supervisor import tokens
from supervisor.loop import Supervisor
from supervisor.process import Clone, Config, write_config
from supervisor.sessions import Entry, Sessions
from supervisor.state import State
from verify.control import RECORDED
from verify.records import Item

HOST, OTHER, PLATFORM = "vadgr-win-01", "vadgr-linux-01", host_platform()
REPO, DOCS = "ORG/vadgr", "ORG/docs"


class HostCase(ControlCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        self.mine = Ledger(self.home / "ledger", HOST, self.remote_url, lock_path=self.home / "ledger.lock")
        self.mine.create_or_join(Lease(HOST, 1, 0, 900))
        write_config(self.home, Config(self.remote_url, "control", [
            Clone("repos/vadgr", "https://x.invalid/bot/vadgr.git", "https://x.invalid/ORG/vadgr.git"),
            Clone("repos/docs", "https://x.invalid/ORG/docs.git", None)], DOCS))

    PLANNED = {"phase": 1, "iteration": 14, "repo": REPO, "minor": "0.4.9"}

    def assign(self, item="item-1", host=HOST, epoch=3, repos=(REPO, DOCS), by=None, planned=PLANNED):
        L.conductor_record(by or self.mine, "assignment", {"item": item, "host": host, "epoch": epoch, "repos": list(repos), **planned})

    def view(self):
        from commands.view import LedgerView
        return LedgerView(self.home / "ledger")


class AuthorityTests(HostCase):
    def setUp(self):
        super().setUp()
        self.mine.append("item", Item("item-1", 3, "implementing", "", "", "", 1, 14, REPO, "0.4.9").body())
        self.mine.push()

    def why(self, kind="push-branch", fields=None, claim=None):
        fields = {"repo": REPO, "branch": f"{HOST}/item-1", "commit": "c"} if fields is None else fields
        authority = Authority(self.view(), HOST, DOCS)
        self.assertIsNone(authority.halted())
        return authority.why_not(kind, fields, work_claim("item-1", 3) if claim is None else claim)

    def test_this_hosts_own_unchanged_epoch(self):
        self.assign()
        self.assertIsNone(self.why())
        self.assertIsNotNone(self.why(claim=work_claim("item-1", 2)))
        self.assertIsNotNone(self.why(claim=work_claim("item-1", 4)))
        self.assertIsNotNone(self.why(claim=work_claim("item-2", 3)))

    def test_a_later_assignment_to_another_host_ends_it(self):
        self.assign()
        self.assign(host=OTHER, epoch=4)
        self.assertIn("epoch", self.why())

    def test_an_assignment_by_another_conductor_counts_and_an_older_one_does_not(self):
        self.assign(epoch=3)
        other = self.joined(OTHER)
        self.assertTrue(L.claim(other, 1))
        self.assign(host=OTHER, epoch=4, by=other)
        self.assertIsNotNone(self.why())

    def test_one_epoch_for_two_hosts_is_nobodys(self):
        self.assign()
        self.assign(host=OTHER)
        self.assertIsNotNone(self.why())

    def test_only_a_repository_of_the_item(self):
        self.assign(repos=(DOCS,))
        self.assertIn(REPO, self.why())
        self.assertIsNone(self.why("edit-pull-request", {"repo": DOCS, "number": "5", "title": "t", "body": "b"}))

    def test_only_a_branch_of_this_host(self):
        self.assign()
        for kind, more in (("push-branch", {"commit": "c"}), ("delete-branch", {}),
                           ("open-pull-request", {"owner": "bot", "base": "master", "title": "t", "body": "b"})):
            for branch, ok in ((f"{HOST}/x", True), (f"{OTHER}/x", False), ("x", False), (f"{HOST}x", False)):
                self.assertEqual(self.why(kind, {"repo": REPO, "branch": branch, **more}) is None, ok, (kind, branch))

    def test_a_review_names_this_host(self):
        self.assign()
        self.reviewed()
        for host, ok in ((HOST, True), (OTHER, False)):
            self.assertEqual(self.why("submit-review", {**self.REVIEW, "host": host}) is None, ok)

    REVIEW = {"repo": REPO, "number": "5", "head": "h", "host": HOST, "gate": "design-review", "findings": "2", "model": "claude-fable-5-2"}

    def test_the_conductor_answers_the_owner_where_he_asked_and_nowhere_else(self):
        L.conductor_record(self.mine, "owner-request", {"request": "owner-docs-comment-51", "where": f"{DOCS}#40",
                                                        "detail": "Why is the phone idle?", "from": "github"})
        L.conductor_record(self.mine, "owner-request", {"request": "owner-session-1", "where": "session",
                                                        "detail": "x", "from": "session"})
        there = {"repo": DOCS, "number": "40", "body": "The phone waits for a build."}
        L.conductor_record(self.mine, "owner-finding", {"request": "owner-docs-comment-77", "where": f"{DOCS}#40",
                                                        "detail": "x", "from": "github"})
        self.assertIsNotNone(self.why("comment", there, request_claim("owner-docs-comment-77")))
        self.assertIsNone(self.why("comment", there, request_claim("owner-docs-comment-51")))
        for fields, name in (({**there, "number": "41"}, "owner-docs-comment-51"), ({**there, "repo": REPO}, "owner-docs-comment-51"),
                             (there, "owner-session-1"), (there, "owner-docs-comment-99")):
            self.assertIsNotNone(self.why("comment", fields, request_claim(name)), (fields, name))
        self.assertIsNotNone(self.why("close-issue", {"repo": DOCS, "number": "40"}, request_claim("owner-docs-comment-51")))
        L.conductor_record(self.mine, "owner-answer", {"request": "owner-docs-comment-51", "reply": "told"})
        self.assertIn("answered", self.why("comment", there, request_claim("owner-docs-comment-51")))
        L.conductor_record(self.mine, "owner-request", {"request": "owner-docs-comment-52", "where": f"{DOCS}#40",
                                                        "detail": "And the tablet?", "from": "github"})
        self.assertIsNone(self.why("comment", there, request_claim("owner-docs-comment-52")))
        other = self.joined(OTHER)
        self.assertTrue(L.claim(other, 1))
        self.assertIn("conductor", self.why("comment", there, request_claim("owner-docs-comment-52")))

    def reviewed(self, by=None, **more):
        ledger = by or self.mine
        ledger.append("gate", {"item": "item-1", "epoch": 3, "gate": "design-review", "head": "h", "result": "pass",
                               "why": "2 findings", "model": "claude-fable-5-2", **more})
        ledger.push()

    def test_a_review_says_what_this_hosts_record_of_it_says(self):
        self.assign()
        self.assertIn("record", self.why("submit-review", self.REVIEW))
        self.reviewed(by=self.joined(OTHER))
        self.assertIsNotNone(self.why("submit-review", self.REVIEW))
        self.reviewed()
        self.assertIsNone(self.why("submit-review", self.REVIEW))
        for field, value in (("head", "g"), ("gate", "code-review"), ("findings", "0"), ("model", "claude-fable-5-1")):
            self.assertIsNotNone(self.why("submit-review", {**self.REVIEW, field: value}), field)
        self.reviewed(item="item-2", why="0 findings")
        self.assertIsNotNone(self.why("submit-review", {**self.REVIEW, "findings": "0"}))       # of another item
        self.reviewed(why="0 findings")
        self.assertIsNone(self.why("submit-review", {**self.REVIEW, "findings": "0"}))          # the newest one counts
        self.assertIsNotNone(self.why("submit-review", self.REVIEW))
        self.reviewed(why="0 findings", result="fail")
        self.assertIsNotNone(self.why("submit-review", {**self.REVIEW, "findings": "0"}))       # it was no pass

    def test_an_escalation_is_an_issue_in_the_home_repository_and_nothing_else(self):
        good = {"repo": DOCS, "label": "vadgr-escalation", "title": "t", "of": "d", "assignee": "-", "body": "b"}
        self.assertIsNone(self.why("issue", good, ESCALATION))
        self.assertIsNotNone(self.why("issue", {**good, "repo": REPO}, ESCALATION))
        self.assertIsNotNone(self.why("issue", {**good, "label": "bug"}, ESCALATION))
        self.assertIsNotNone(self.why("close-issue", {"repo": DOCS, "number": "5"}, ESCALATION))

    def test_an_issue_is_only_an_escalation(self):
        # In a product repository the label is dropped, so its lookup never finds it and it is opened again.
        self.assign()
        good = {"repo": DOCS, "label": "vadgr-escalation", "title": "t", "of": "d", "assignee": "-", "body": "b"}
        for repo in (REPO, DOCS):
            self.assertIn("escalation", self.why("issue", {**good, "repo": repo}))

    def test_no_other_claim(self):
        self.assign()
        for claim in ({}, {"by": "lease"}, {"by": "assignment"}, {"by": "assignment", "item": "item-1", "epoch": "3"},
                      {"by": "assignment", "item": "item-1", "epoch": True}, {"by": ["assignment"]}):
            self.assertIsNotNone(self.why(claim=claim), claim)

    def test_a_record_that_cannot_be_read_gives_nothing(self):
        for body in ({"item": "item-1", "host": HOST, "epoch": "3", "repos": [REPO]},
                     {"item": "item-1", "host": HOST, "epoch": 3, "repos": REPO}, {"item": "item-1"}):
            L.conductor_record(self.mine, "assignment", body)
        self.assertIsNotNone(self.why())

    def test_a_later_record_that_cannot_be_read_ends_an_earlier_one(self):
        for change in ({"epoch": "4"}, {"epoch": 4, "repos": f"x{REPO}x"}, {"epoch": None}):
            with self.subTest(change=change):
                self.tearDown()
                self.setUp()
                self.assign()
                self.assertIsNone(self.why())
                L.conductor_record(self.mine, "assignment", {"item": "item-1", "host": HOST, "epoch": 3, "repos": [REPO], **change})
                self.assertIn("cannot be read", self.why())

    def test_an_assignment_that_names_no_item_is_of_none(self):
        # It would else be an assignment of every item.
        self.assign()
        for item in ({}, {"item": 5}):
            L.conductor_record(self.mine, "assignment", {"host": HOST, "epoch": 7, "repos": [REPO], **item})
            self.assertIn("an assignment of item-1 cannot be read", self.why(claim=work_claim("item-1", 7)) or "")

    def test_halt_and_an_unreachable_ledger(self):
        self.owner_writes("HALT", "", "stop all")
        self.assertIn("stop all", Authority(self.view(), HOST, DOCS).halted())
        self.remote.rename(self.tmp / "away.git")
        self.assertIsNotNone(Authority(self.view(), HOST, DOCS).halted())


SETTINGS = {"schema": 1, "owner": "TheOwner", "docs": DOCS, "store": "ORG/store", "skill": "ORG/skill", "products": [REPO],
            "recorded": {k: "2026-12-01" for k in RECORDED}}
ITEM_BRANCH, DESIGN_BRANCH = "vadgr/1.14/item-1", "vadgr/1.14/design"
WITH = {"push-branch": {"commit": "c"}, "delete-branch": {},
        "open-pull-request": {"owner": "bot", "base": "master", "title": "t", "body": "b"}}


class IterationCase(HostCase):
    def setUp(self):
        super().setUp()
        self.ledgers = {}
        self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")

    def plan(self, item="item-1", epoch=3, phase=1, iteration=14, state="implementing", from_=""):
        self.mine.append("item", Item(item, epoch, state, "", from_, "", phase, iteration, REPO, "0.4.9").body())
        self.mine.push()

    def why(self, kind, branch, repo=REPO, item="item-1", epoch=3, host=HOST, home=DOCS):
        authority = Authority(self.view(), host, home)
        self.assertIsNone(authority.halted())
        return authority.why_not(kind, {"repo": repo, "branch": branch, **WITH[kind]}, work_claim(item, epoch))

    def pushed(self, host, epoch, branch=ITEM_BRANCH, repo=REPO, item="item-1", kind="push-branch"):
        if host not in self.ledgers:
            self.ledgers[host] = self.mine if host == HOST else self.joined(host)
        ledger = self.ledgers[host]
        ledger.append("intent", {"key": f"k-{kind}-{epoch}-{repo}-{branch}", "kind": kind,
                                 "fields": {"repo": repo, "branch": branch, **WITH[kind]}, "reason": "r",
                                 "claim": work_claim(item, epoch)})
        ledger.push()

    def archived(self, host, epoch, branch=ITEM_BRANCH, repo=REPO, commit=""):
        ref = archive_ref(repo.rpartition("/")[2], "item-1", branch, epoch, "pushed", host)
        L.conductor_record(self.mine, "judgement", {"what": "archived", "item": "item-1", "host": host, "ref": ref,
                                                    "commit": commit})


class IterationBranchTests(IterationCase):
    """The branch of a pull request that the gates and the verifying job read, pushed only by the
    holder of the item's epoch, and only under the name the item's record gives."""

    def test_the_holder_may_use_the_derived_branch_in_each_repository_of_its_assignment(self):
        self.assign()
        self.plan()
        for kind in WITH:
            for repo in (REPO, DOCS):
                self.assertIsNone(self.why(kind, ITEM_BRANCH, repo), (kind, repo))

    def test_the_code_of_a_product_waits_for_the_reviewed_design(self):
        self.assign()
        for state, from_, ok in (("planned", "", False), ("designed", "", False), ("blocked", "designed", False), ("blocked", "gated", True),
                                 ("implementing", "", True), ("released", "", True)):
            self.plan(state=state, from_=from_)
            for branch in (ITEM_BRANCH, f"{HOST}/x"):
                why = self.why("push-branch", branch)
                self.assertEqual(why is None, ok, (state, from_, branch))
                self.assertTrue(ok or "design" in why, why)
                for kind, repo in (("push-branch", DOCS), ("delete-branch", REPO)):
                    self.assertIsNone(self.why(kind, branch, repo), (state, kind))

    def test_the_design_first_rule_reads_the_documents_of_the_settings_and_not_the_home(self):
        self.assign()
        self.plan(state="designed")
        for home in ("", REPO, "ORG/elsewhere"):
            self.assertIsNone(self.why("push-branch", ITEM_BRANCH, DOCS, home=home), home)
            self.assertIn("design", self.why("push-branch", ITEM_BRANCH, REPO, home=home), home)

    def test_another_host_and_a_stale_epoch_are_refused(self):
        self.assign()
        self.plan()
        for kind in WITH:
            self.assertIn("does not hold", self.why(kind, ITEM_BRANCH, host=OTHER))
        self.assign(epoch=4)
        for kind in WITH:
            self.assertIn("does not hold", self.why(kind, ITEM_BRANCH, epoch=3))

    def test_the_branch_of_another_item_or_another_iteration_is_refused(self):
        self.assign()
        self.assign(item="item-2")
        self.plan()
        self.plan(item="item-2")
        for kind in WITH:
            for branch in ("vadgr/1.14/item-2", "vadgr/1.15/item-1", "vadgr/2.14/item-1", "vadgr/01.14/item-1",
                           "vadgr/1.014/item-1", "vadgr/1.14/item-1/x", "vadgr/1.14/patch-vadgr-1.2.3"):
                self.assertIn("not the iteration branch", self.why(kind, branch), (kind, branch))

    def test_an_item_with_no_record_has_no_iteration_branch(self):
        self.assign()
        for kind in WITH:
            self.assertIn("no record", self.why(kind, ITEM_BRANCH))
            self.assertIn("no record", self.why(kind, DESIGN_BRANCH, DOCS))

    def test_a_record_that_cannot_be_read_is_a_refusal(self):
        self.assign()
        self.mine.append("item", {"item": "item-1", "epoch": 3, "state": "planned"})
        self.mine.push()
        for kind in WITH:
            self.assertIn("cannot be read", self.why(kind, ITEM_BRANCH))

    def test_a_repository_outside_the_assignment_is_refused(self):
        self.assign(repos=(REPO,))
        self.plan()
        for kind in WITH:
            self.assertIn("is not a repository", self.why(kind, ITEM_BRANCH, DOCS))
            self.assertIn("is not a repository", self.why(kind, ITEM_BRANCH, "ORG/other"))

    def test_the_design_branch_is_the_iterations_in_the_documents_of_the_settings(self):
        self.assign()
        self.plan()
        for home in (DOCS, REPO, "", "ORG/elsewhere"):
            for kind in WITH:
                self.assertIsNone(self.why(kind, DESIGN_BRANCH, DOCS, home=home), (kind, home))
                self.assertIn("documents", self.why(kind, DESIGN_BRANCH, REPO, home=home), (kind, home))
                self.assertIn("not the iteration branch", self.why(kind, "vadgr/1.15/design", DOCS, home=home))

    def test_settings_that_do_not_read_refuse_the_design_branch(self):
        self.assign()
        self.plan()
        for text in (None, "{", json.dumps({**SETTINGS, "docs": REPO}), json.dumps({**SETTINGS, "products": []})):
            with self.subTest(text=text):
                self.owner_writes("authority/settings.json", text, "settings")
                for kind in WITH:
                    self.assertIsNotNone(self.why(kind, DESIGN_BRANCH, DOCS))
                    self.assertIsNone(self.why(kind, ITEM_BRANCH, REPO))
                self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")

    def test_a_host_named_vadgr_reaches_no_other_branch_of_an_iteration(self):
        named = {**VERSION_ONE, "hosts": [*VERSION_ONE["hosts"], host("vadgr", "m3", "linux", (20000, 20099))]}
        self.owner_writes("hosts.json", json.dumps(named), "a host with the name of the prefix")
        self.assign(host="vadgr")
        self.plan()
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, host="vadgr"))
            self.assertIsNone(self.why(kind, "vadgr/fix", host="vadgr"))
            for branch in ("vadgr/1.14/item-2", "vadgr/1.14/item-1/x", "vadgr/1.15/item-1"):
                self.assertIn("not the iteration branch", self.why(kind, branch, host="vadgr"), (kind, branch))

    def test_a_working_branch_keeps_the_prefix_rule(self):
        self.assign()
        self.plan()
        for kind in WITH:
            self.assertIsNone(self.why(kind, f"{HOST}/x"))
            for branch in (f"{OTHER}/x", "x", f"{HOST}x", "vadgr/1.14", "vadgr/x.14/item-1"):
                self.assertIn("not a branch of this host", self.why(kind, branch), (kind, branch))


class ArchiveFirstTests(IterationCase):
    """At a hand-over the new holder deletes and pushes an iteration branch only once every earlier
    epoch's push of it is kept."""

    def setUp(self):
        super().setUp()
        self.assign(host=OTHER, epoch=1)
        self.plan(epoch=1)

    def hand(self):
        self.assign(epoch=2)

    def test_a_push_and_a_deletion_wait_for_the_archive_and_the_pull_request_does_not(self):
        self.pushed(OTHER, 1)
        self.hand()
        for kind in ("push-branch", "delete-branch"):
            self.assertIn("archive", self.why(kind, ITEM_BRANCH, epoch=2), kind)
        self.assertIsNone(self.why("open-pull-request", ITEM_BRANCH, epoch=2))
        self.archived(OTHER, 1, commit="1" * 40)
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, epoch=2), kind)

    def test_an_archive_of_a_branch_that_was_gone_counts(self):
        self.pushed(OTHER, 1)
        self.hand()
        self.archived(OTHER, 1, commit="")
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, epoch=2), kind)

    def test_a_branch_that_no_earlier_epoch_pushed_needs_no_archive(self):
        self.pushed(OTHER, 1, branch=f"{OTHER}/fix")
        self.pushed(OTHER, 1, kind="delete-branch")
        self.pushed(OTHER, 1, kind="open-pull-request")
        self.hand()
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, epoch=2), kind)

    def test_each_repository_and_each_epoch_waits_for_its_own_archive(self):
        self.pushed(OTHER, 1)
        self.pushed(OTHER, 1, repo=DOCS)
        self.hand()
        self.archived(OTHER, 1)
        self.assertIsNone(self.why("push-branch", ITEM_BRANCH, REPO, epoch=2))
        self.assertIn("archive", self.why("push-branch", ITEM_BRANCH, DOCS, epoch=2))
        self.archived(OTHER, 1, repo=DOCS)
        self.pushed(HOST, 2)
        self.assign(host=OTHER, epoch=3)
        self.assertIn("archive", self.why("push-branch", ITEM_BRANCH, epoch=3, host=OTHER))
        self.archived(HOST, 2)
        self.assertIsNone(self.why("push-branch", ITEM_BRANCH, epoch=3, host=OTHER))

    def test_a_push_in_another_repository_does_not_hold_this_one(self):
        self.pushed(OTHER, 1, repo=DOCS)
        self.hand()
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, REPO, epoch=2), kind)
        self.assertIn("archive", self.why("push-branch", ITEM_BRANCH, DOCS, epoch=2))

    def test_a_push_by_a_host_that_did_not_hold_the_epoch_does_not_block(self):
        self.pushed("vadgr-macos-01", 1)
        self.hand()
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, epoch=2), kind)

    def test_a_push_of_this_epoch_does_not_block(self):
        self.hand()
        self.pushed(HOST, 2)
        for kind in WITH:
            self.assertIsNone(self.why(kind, ITEM_BRANCH, epoch=2), kind)

    def test_the_design_branch_waits_for_its_archive_too(self):
        self.pushed(OTHER, 1, branch=DESIGN_BRANCH, repo=DOCS)
        self.hand()
        self.assertIn("archive", self.why("delete-branch", DESIGN_BRANCH, DOCS, epoch=2))
        self.archived(OTHER, 1, branch=DESIGN_BRANCH, repo=DOCS)
        self.assertIsNone(self.why("delete-branch", DESIGN_BRANCH, DOCS, epoch=2))

    def test_a_working_branch_needs_no_archive(self):
        self.pushed(OTHER, 1, branch=f"{HOST}/fix")
        self.hand()
        self.assertIsNone(self.why("push-branch", f"{HOST}/fix", epoch=2))


class TokenCase(HostCase):
    def setUp(self):
        super().setUp()
        self.supervisor = Supervisor(self.home, PLATFORM)
        self.assertTrue(self.supervisor.start())
        self.addCleanup(self.supervisor.close)
        self.nonce = self.supervisor.nonce
        self.sessions = Sessions(self.home, PLATFORM, self.nonce, None)

    def entry(self, role="main", process=True, nonce=None, **more):
        e = Entry(role, ("a" if role == "main" else "b") * 32, M.boot_id(PLATFORM), nonce or self.nonce, "t", id="1",
                  process=M.Process.me(PLATFORM) if process else None, **more)
        self.sessions._add(e)
        if role == "main":
            State(self.home).write_text("main-token", e.token)
        return e


class TokenTests(TokenCase):
    def main(self, nonce=None, token=None):
        return tokens.main_problem(self.home, PLATFORM, nonce or self.nonce, token or "a" * 32)

    def test_the_main_session(self):
        self.entry()
        self.assertIsNone(self.main())
        self.assertIsNone(tokens.effect_problem(self.home, PLATFORM, self.nonce, "a" * 32))

    def test_another_nonce_or_token(self):
        self.entry()
        self.assertIsNotNone(self.main(nonce="f" * 32))
        self.assertIsNotNone(self.main(token="f" * 32))
        for empty in ("", None):
            self.assertIsNotNone(tokens.main_problem(self.home, PLATFORM, empty, "a" * 32))
            self.assertIsNotNone(tokens.main_problem(self.home, PLATFORM, self.nonce, empty))

    def test_a_supervisor_that_does_not_live(self):
        self.entry()
        with mock.patch.object(tokens, "holder_alive", lambda home, platform: False):
            self.assertIsNotNone(self.main())

    def test_a_session_whose_process_is_not_recorded_reads_and_does_not_act(self):
        self.entry(process=False)
        self.assertIsNone(self.main())
        self.assertIsNotNone(tokens.effect_problem(self.home, PLATFORM, self.nonce, "a" * 32))

    def test_a_child(self):
        self.entry("child", kind="review", duration_s=60, item="item-1")
        child = tokens.child(self.home, PLATFORM, "b" * 32)
        self.assertEqual((child.kind, child.item), ("review", "item-1"))
        self.assertIsNone(tokens.child(self.home, PLATFORM, "c" * 32))
        self.assertIsNone(tokens.child(self.home, PLATFORM, ""))

    def test_a_child_of_an_earlier_supervisor_or_one_that_ended(self):
        self.entry("child", kind="review", nonce="f" * 32)
        self.assertIsNone(tokens.child(self.home, PLATFORM, "b" * 32))

    def test_an_ended_child(self):
        self.entry("child", kind="review", over=True)
        self.assertIsNone(tokens.child(self.home, PLATFORM, "b" * 32))

    def test_the_main_token_is_no_child_and_a_childs_is_no_main(self):
        self.entry()
        self.entry("child", kind="review")
        self.assertIsNone(tokens.child(self.home, PLATFORM, "a" * 32))
        self.assertIsNotNone(self.main(token="b" * 32))


class ResumeTokenTests(TokenCase):
    def run_it(self, *argv) -> tuple[int, list[str]]:
        out, self.started = io.StringIO(), []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(resume, "supervise", lambda home: self.started.append(home) or "supervisor started"), \
                mock.patch.object(resume, "state_of", lambda home, host: (0, "")):
            code = resume.main([*argv, "--home", str(self.home)])
        return code, out.getvalue().splitlines()

    def test_the_main_session_runs_the_loop(self):
        self.entry()
        code, out = self.run_it("--supervised", self.nonce, "a" * 32)
        self.assertEqual((code, out, self.started), (0, ["main session"], []))

    def test_a_current_nonce_with_another_token_refuses_and_starts_nothing(self):
        self.entry()
        code, _ = self.run_it("--supervised", self.nonce, "f" * 32)
        self.assertEqual((code, self.started), (1, []))

    def test_a_dead_supervisor_starts_nothing(self):
        self.entry()
        with mock.patch.object(tokens, "holder_alive", lambda home, platform: False):
            code, _ = self.run_it("--supervised", self.nonce, "a" * 32)
        self.assertEqual((code, self.started), (1, []))

    def test_a_stale_nonce_starts_a_supervisor(self):
        self.entry()
        code, _ = self.run_it("--supervised", "f" * 32, "a" * 32)
        self.assertEqual((code, self.started), (0, [self.home]))

    def test_a_child(self):
        self.entry("child", kind="review", item="item-1", duration_s=60, brief="why")
        code, out = self.run_it("--child", "b" * 32)
        self.assertEqual((code, json.loads(out[0])), (0, {"kind": "review", "item": "item-1", "duration_s": 60, "brief": "why", "nonce": self.nonce}))
        self.assertEqual((self.run_it("--child", "c" * 32)[0], self.started), (1, []))

    def test_not_both(self):
        with self.assertRaises(SystemExit):
            self.run_it("--child", "b" * 32, "--supervised", self.nonce, "a" * 32)


class RunCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.entry()
        self.assign()
        self.did = []
        kinds = {"comment": Kind("comment", ("repo", "number", "body"), False,
                                 lambda t, f: Found("done" if self.did else "absent", ""),
                                 lambda t, f: ["git", "--version"])}
        for name, value in (("KINDS", kinds), ("run_tool", FakeGitHub())):
            patch = mock.patch.object(run_, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.kinds = kinds

    def look_after(self):
        """The lookup sees it once its command has run. Somebody asked there, so a comment may go there."""
        L.conductor_record(self.mine, "owner-request", {"where": f"{REPO}#5"})
        real = self.kinds["comment"].look
        seen = []

        def look(t, f):
            seen.append(1)
            return Found("done" if len(seen) > 1 else "absent", "")
        self.kinds["comment"] = Kind("comment", ("repo", "number", "body"), False, look, self.kinds["comment"].command)
        return real

    def run_it(self, *argv, nonce=None, token="a" * 32) -> tuple[int, dict | list]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run_.main([*argv, "--nonce", nonce or self.nonce, "--token", token, "--home", str(self.home)])
        text = out.getvalue()
        return code, json.loads(text) if text else None

    def do(self, *more, **kw):
        return self.run_it("do", "comment", "--field", f"repo={REPO}", "--field", "number=5", "--field", "body=a=b", "--reason",
                           "why", *(more or ("--item", "item-1", "--epoch", "3")), **kw)

    def intents(self):
        return [r.body for r in self.mine.records(HOST) if r.kind in ("intent", "completion")]


class RunTests(RunCase):
    def test_a_text_that_may_not_leave_is_refused_before_the_intent(self):
        # In parts, so that no check of this repository reads one here.
        code, got = self.run_it("do", "comment", "--field", f"repo={REPO}", "--field", "number=5", "--field", "body=at 100." + "101.102.103",
                                "--reason", "why", "--item", "item-1", "--epoch", "3")
        self.assertNotEqual(code, 0)
        self.assertIn("names a machine of a tailnet", json.dumps(got))
        self.assertEqual(self.intents(), [])

    def test_do(self):
        self.look_after()
        code, got = self.do()
        self.assertEqual((code, got["state"]), (0, "done"), got)
        self.assertEqual(got["key"], key("comment", {"repo": REPO, "number": "5", "body": "a=b"}))
        self.assertEqual(self.intents()[0]["claim"], work_claim("item-1", 3))

    def test_a_field_from_a_file(self):
        self.look_after()
        body = self.tmp / "body.md"
        body.write_bytes("línea\r\ntwo\n".encode("utf-8"))
        code, got = self.run_it("do", "comment", "--field", f"repo={REPO}", "--field", "number=5", "--field-file",
                                f"body={body}", "--reason", "r", "--item", "item-1", "--epoch", "3")
        self.assertEqual(code, 0, got)
        self.assertEqual(self.intents()[0]["fields"]["body"], "línea\r\ntwo\n")

    def test_each_refusal_is_not_0_and_writes_no_intent(self):
        self.assertEqual(self.do("--item", "item-1", "--epoch", "2")[1]["state"], "refused")
        self.assertEqual(self.do("--escalation")[1]["state"], "refused")
        self.assertEqual(self.do(token="f" * 32)[1]["state"], "refused")
        self.assertEqual(self.do(nonce="f" * 32)[1]["state"], "refused")
        code, got = self.run_it("do", "nothing", "--reason", "r", "--item", "item-1", "--epoch", "3")
        self.assertEqual((code, got["state"]), (1, "refused"))
        self.owner_writes("HALT", "", "stop all")
        code, got = self.do()
        self.assertEqual((code, got["state"]), (1, "refused"))
        self.assertIn("stop all", got["why"])
        self.assertEqual(self.intents(), [])

    def test_bad_arguments(self):
        for argv in (("--item", "item-1"), ("--epoch", "3"), ("--item", "i", "--epoch", "x"), ()):
            with self.assertRaises(SystemExit):
                self.run_it("do", "comment", "--field", "repo=x", "--reason", "r", *argv)
        for field in ("repo", "=x"):
            with self.assertRaises(SystemExit):
                self.run_it("do", "comment", "--field", field, "--reason", "r", "--escalation")
        with self.assertRaises(SystemExit):
            self.run_it("do", "comment", "--field", "repo=a", "--field", "repo=b", "--reason", "r", "--escalation")

    def test_reconcile_uses_the_claim_of_the_intent(self):
        fields = {"repo": REPO, "number": "5", "body": "b"}
        self.mine.append("intent", {"key": key("comment", fields), "kind": "comment", "fields": fields, "reason": "",
                                    "claim": work_claim("item-1", 3)})
        self.look_after()
        code, got = self.run_it("reconcile")
        self.assertEqual((code, [g["state"] for g in got]), (0, ["done"]))
        self.assertEqual(self.run_it("reconcile"), (0, []))

    def test_reconcile_of_a_moved_epoch_is_void_and_settled(self):
        fields = {"repo": REPO, "number": "5", "body": "b"}
        self.mine.append("intent", {"key": key("comment", fields), "kind": "comment", "fields": fields, "reason": "",
                                    "claim": work_claim("item-1", 3)})
        self.assign(host=OTHER, epoch=4)
        code, got = self.run_it("reconcile")
        self.assertEqual((code, [g["state"] for g in got]), (0, ["void"]))

    def test_an_open_intent_that_cannot_be_settled_is_not_0(self):
        fields = {"repo": REPO, "number": "5", "body": "b"}
        self.mine.append("intent", {"key": "wrong", "kind": "comment", "fields": fields, "reason": "", "claim": {}})
        code, got = self.run_it("reconcile")
        self.assertEqual((code, got[0]["state"]), (1, "blocked"))

    def test_a_child_makes_no_effect(self):
        self.entry("child", kind="closing")
        self.assertEqual(self.do(token="b" * 32)[1]["state"], "refused")


class ToolsTests(HostCase):
    def test_a_branch_goes_to_the_machine_accounts_fork_or_to_this_repository(self):
        tools = run_.tools(self.home, FakeGitHub())
        self.assertEqual(Path(tools.worktree(REPO)), self.home / "repos" / "vadgr")
        self.assertEqual(tools.push_url(REPO), "https://x.invalid/bot/vadgr.git")
        self.assertEqual(tools.push_url(DOCS), "https://x.invalid/ORG/docs.git")
        with self.assertRaises(ValueError):
            tools.push_url("ORG/other")
        with self.assertRaises(ValueError):
            tools.worktree("EVIL/vadgr")


if __name__ == "__main__":
    unittest.main()
