"""The conductor relays what the owner asks, from GitHub and from its own session, as records
on the ledger."""

import contextlib
import io
import json
import unittest
from unittest import mock

from tests.test_effects_kinds import FakeApi
from tests.test_effects_run import DOCS, HOST, REPO, TokenCase

from fleet import relay
from gates import items
from gates.findings import findings, still_open
from ledger import lease as L
from ledger.store import Ledger

OWNER = "TheOwner"
SETTINGS = {"schema": 1, "owner": OWNER, "docs": DOCS, "store": "ORG/store", "skill": "ORG/skill", "products": [REPO],
            "recorded": {k: "2026-12-01" for k in ("bypass_actors", "collaborators", "members_cannot_create",
                                                    "fork_workflows_read_only", "store_actions_off", "secretless_trusts",
                                                    "tailnet_copy_rule", "tailnet_host_policy", "agent_login_connectors_off")}}
OPEN = "pulls?state=open&sort=created&direction=desc&per_page=100&page=1"
ISSUES = "issues?labels=vadgr-escalation&state=open&per_page=100&page=1"


class PlatformTests(unittest.TestCase):
    def test_the_platforms_a_text_names(self):
        self.assertEqual(relay.platforms("fix it on Windows and macOS, and on mac os too"), ["macos", "windows"])
        self.assertEqual(relay.platforms("WSL is broken; Linux too"), ["linux", "wsl"])
        self.assertEqual(relay.platforms("the mac build"), ["macos"])
        self.assertEqual(relay.platforms("the windowsill and machine"), [])
        self.assertEqual(relay.platforms("not on WSL2"), ["wsl"])


class RelayCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")
        self.api, self.holds, self.t = FakeApi(), True, 0.0
        for repo in (DOCS, REPO):
            self.api.answers[f"repos/{repo}/{OPEN}"] = []
        self.api.answers[f"repos/{DOCS}/{ISSUES}"] = []
        self.plan("item-1", 1, 14)
        self.plan("item-2", 1, 14, repo=DOCS)
        self.plan("item-3", 1, 15)
        self.relay = relay.Relay(self.mine, self.view(), self.api, holds=lambda: self.holds, home_repo=DOCS,
                                 interval_s=60, monotonic=lambda: self.t)

    def plan(self, name, phase, iteration, repo=REPO, state="implementing"):
        self.mine.append("item", items.Item(name, 4, state, "", "", "", phase, iteration, repo, "0.9.9").body())
        self.mine.push()

    def pull(self, repo, number, ref, head="a" * 40):
        rows = self.api.answers[f"repos/{repo}/{OPEN}"]
        rows.append({"number": number, "head": {"ref": ref, "sha": head}, "created_at": "2027-01-01T00:00:00Z", "merged_at": None})
        for what in ("pulls/{n}/reviews", "pulls/{n}/comments", "issues/{n}/comments"):
            self.api.answers.setdefault(f"repos/{repo}/{what.format(n=number)}?per_page=100&page=1", [])

    def said(self, repo, number, what, *rows):
        self.api.answers[f"repos/{repo}/{what.format(n=number)}?per_page=100&page=1"] = list(rows)

    def step(self):
        self.t += 61
        return self.relay.step()

    def relayed(self, kind="owner-finding"):
        return [r.body for r in self.mine.records(HOST) if r.kind == kind]


class RelayTests(RelayCase):
    def test_his_review_on_an_implementation_is_a_finding_on_its_item(self):
        self.pull(REPO, 7, "vadgr/1.14/item-1", head="b" * 40)
        self.said(REPO, 7, "pulls/{n}/reviews", {"id": 11, "user": {"login": "theowner"}, "state": "CHANGES_REQUESTED",
                                                 "body": "Test it on macOS as well.", "commit_id": "b" * 40})
        self.said(REPO, 7, "pulls/{n}/comments", {"id": 21, "pull_request_review_id": 11, "user": {"login": OWNER},
                                                  "path": "src/a.rs", "line": 3, "body": "and here"})
        self.assertIsNone(self.step())
        [got] = self.relayed()
        self.assertEqual({k: got[k] for k in ("item", "epoch", "gate", "head", "where", "platforms", "from", "kind")},
                         {"item": "item-1", "epoch": 4, "gate": "owner-request", "head": "b" * 40, "where": f"{REPO}#7",
                          "platforms": ["macos"], "from": "github", "kind": "owner"})
        self.assertIn("Test it on macOS as well.", got["detail"])
        self.assertIn("src/a.rs:3: and here", got["detail"])
        self.assertEqual(still_open(self.view_records(), "item-1"), [got["finding"]])

    def view_records(self):
        view = self.view()
        view.refresh()
        return view.all_records()

    def test_a_comment_on_the_design_is_a_finding_on_each_open_item_of_its_iteration(self):
        self.plan("item-4", 1, 14, state="merged")
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "Split the second screen."})
        self.step()
        self.assertEqual(sorted(b["item"] for b in self.relayed()), ["item-1", "item-2"])

    def test_a_comment_on_an_items_evidence_is_a_finding_on_that_item(self):
        self.pull(DOCS, 5, "vadgr/1.14/item-1", head="d" * 40)
        self.said(DOCS, 5, "issues/{n}/comments", {"id": 35, "user": {"login": OWNER}, "body": "Run it on Linux too."})
        self.step()
        [got] = self.relayed()
        self.assertEqual({k: got[k] for k in ("item", "finding", "where", "head", "platforms")},
                         {"item": "item-1", "finding": f"owner-{DOCS.rpartition('/')[2]}-comment-35", "where": f"{DOCS}#5",
                          "head": "d" * 40, "platforms": ["linux"]})

    def test_evidence_of_no_open_item_of_its_iteration_is_nothing(self):
        for number, ref in ((5, "vadgr/1.14/item-9"), (6, "vadgr/1.15/item-1")):
            self.pull(DOCS, number, ref)
            self.said(DOCS, number, "issues/{n}/comments", {"id": number, "user": {"login": OWNER}, "body": "x"})
        self.step()
        self.assertEqual(self.relayed(), [])

    def test_once_only(self):
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "x"})
        self.step()
        self.step()
        self.assertEqual(len(self.relayed()), 2)

    def test_an_edited_comment_is_relayed_again(self):
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "x", "updated_at": "T1"})
        self.step()
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "y", "updated_at": "T2"})
        self.step()
        self.assertEqual(sorted(b["detail"] for b in self.relayed() if b["item"] == "item-1"), ["x", "y"])

    def test_what_others_say_and_an_empty_approval_are_nothing(self):
        self.pull(REPO, 7, "vadgr/1.14/item-1")
        self.said(REPO, 7, "pulls/{n}/reviews", {"id": 11, "user": {"login": "vadgr-bot"}, "state": "COMMENTED", "body": "x"},
                  {"id": 12, "user": {"login": OWNER}, "state": "APPROVED", "body": ""})
        self.said(REPO, 7, "issues/{n}/comments", {"id": 31, "user": {"login": "someone"}, "body": "do this"})
        self.step()
        self.assertEqual(self.relayed(), [])

    def test_a_pull_request_of_no_iteration_or_of_another_item_is_nothing(self):
        for number, ref in ((7, "feat/x"), (8, "vadgr/1.15/item-1"), (9, "vadgr/1.14/item-9"), (10, "vadgr/1.14/design")):
            self.pull(REPO, number, ref)
            self.said(REPO, number, "issues/{n}/comments", {"id": number, "user": {"login": OWNER}, "body": "x"})
        self.step()
        self.assertEqual(self.relayed(), [])

    def test_a_digit_outside_ascii_is_no_iteration(self):
        for number, ref in ((7, "vadgr/\u0661.14/item-1"), (8, "vadgr/1.\u0661\u0664/item-1"), (9, "vadgr/\uff11.14/item-1")):
            self.pull(REPO, number, ref)
            self.said(REPO, number, "issues/{n}/comments", {"id": number, "user": {"login": OWNER}, "body": "x"})
        self.step()
        self.assertEqual(self.relayed(), [])

    def test_a_report_issue_that_names_an_item_and_one_that_names_none(self):
        self.api.answers[f"repos/{DOCS}/{ISSUES}"] = [{"number": 40}, {"number": 41, "pull_request": {}}]
        self.said(DOCS, 40, "issues/{n}/comments", {"id": 51, "user": {"login": OWNER}, "body": "item-3: run it on WSL"},
                  {"id": 52, "user": {"login": OWNER}, "body": "Why is the phone idle?"})
        self.step()
        self.assertEqual([(b["item"], b["platforms"], b["where"]) for b in self.relayed()], [("item-3", ["wsl"], f"{DOCS}#40")])
        self.assertEqual([(b["where"], b["detail"], b["from"]) for b in self.relayed("owner-request")],
                         [(f"{DOCS}#40", "Why is the phone idle?", "github")])
        self.assertNotIn(f"repos/{DOCS}/issues/41/comments?per_page=100&page=1", self.api.asked)

    def test_only_the_conductor_relays(self):
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "x"})
        self.holds = False
        self.assertIsNone(self.step())
        self.assertEqual((self.relayed(), self.api.asked), ([], []))

    def test_a_deposed_conductor_writes_nothing(self):
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "x"})
        with mock.patch.object(L, "write_conductor_record", side_effect=L.NotHolder("the lease names another")):
            self.assertIsNone(self.step())
        self.assertEqual(self.relayed(), [])

    def test_nothing_under_halt(self):
        self.owner_writes("HALT", "", "stop")
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "x"})
        self.step()
        self.assertEqual(self.relayed(), [])

    def test_no_answer_writes_nothing_and_says_why(self):
        self.pull(DOCS, 3, "vadgr/1.14/design")
        self.said(DOCS, 3, "issues/{n}/comments", {"id": 31, "user": {"login": OWNER}, "body": "x"})
        self.api.answers[f"repos/{REPO}/{OPEN}"] = 502
        self.assertIn("not relayed", self.step())
        self.assertEqual(self.relayed(), [])

    def test_with_no_home_repository_no_issue_is_read(self):
        self.relay = relay.Relay(self.mine, self.view(), self.api, holds=lambda: True, home_repo="", interval_s=60,
                                 monotonic=lambda: self.t)
        self.assertIsNone(self.step())
        self.assertFalse(any("issues?labels" in a for a in self.api.asked))

    def test_once_an_interval(self):
        self.step()
        asked = len(self.api.asked)
        self.assertIsNone(self.relay.step())
        self.assertEqual(len(self.api.asked), asked)


class SessionTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.token = self.entry().token

    def run_it(self, *argv, token=None) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = relay.main([*argv, "--home", str(self.home), "--nonce", self.nonce, "--token", token or self.token])
        return code, json.loads(out.getvalue())

    def test_only_the_main_session(self):
        code, got = self.run_it("add", "--item", "item-1", "--text", "x", token="b" * 32)
        self.assertEqual((code, got["result"]), (1, "error"))
        self.assertEqual(self.relayed(), [])

    def test_what_he_typed_to_the_conductor_on_an_item(self):
        code, got = self.run_it("add", "--item", "item-1", "--text", "Also on Linux.")
        self.assertEqual((code, got["result"]), (0, "done"), got)
        [body] = self.relayed()
        self.assertEqual((body["item"], body["from"], body["platforms"], body["detail"]),
                         ("item-1", "the conductor's session", ["linux"], "Also on Linux."))
        self.assertEqual(self.run_it("add", "--item", "item-1", "--text", "Also on Linux.")[1]["result"], "done")
        self.assertEqual(len(self.relayed()), 1)

    def test_the_same_words_after_the_first_closed_are_a_new_request(self):
        first = self.run_it("add", "--item", "item-1", "--text", "Also on Linux.")[1]
        self.assertTrue(self.run_it("add", "--item", "item-1", "--text", "Also on Linux.")[1]["already"])
        L.conductor_record(self.mine, "assignment", {"item": "item-1", "host": HOST, "epoch": 4, "repos": [REPO]})
        self.mine.append("closure", {"item": "item-1", "epoch": 4, "finding": first["finding"], "fix": "", "reply": "done"})
        self.mine.push()
        again = self.run_it("add", "--item", "item-1", "--text", "Also on Linux.")[1]
        self.assertEqual((again["result"], again["already"]), ("done", False))
        self.assertNotEqual(again["finding"], first["finding"])
        self.assertEqual(len(self.relayed()), 2)

    def test_what_names_no_item_is_a_request(self):
        self.run_it("add", "--text", "Where is the phone?")
        self.assertEqual([b["detail"] for b in self.relayed("owner-request")], ["Where is the phone?"])

    def test_an_item_that_is_not_open_is_refused(self):
        for name in ("item-9",):
            code, got = self.run_it("add", "--item", name, "--text", "x")
            self.assertEqual((code, got["result"]), (1, "refused"), name)

    def test_a_host_that_is_not_the_conductor_is_refused(self):
        with mock.patch.object(L, "write_conductor_record", side_effect=L.NotHolder("the lease names another")):
            code, got = self.run_it("add", "--item", "item-1", "--text", "x")
        self.assertEqual((code, got["result"]), (1, "refused"))

    def test_the_requests_left_and_their_answers(self):
        self.run_it("add", "--text", "one")
        self.run_it("add", "--text", "two")
        left = self.run_it("requests")[1]["requests"]
        self.assertEqual([r["detail"] for r in left], ["one", "two"])
        self.assertEqual(self.run_it("answered", "--request", left[0]["request"], "--reply", "done on #12")[1]["result"], "done")
        self.assertEqual([r["detail"] for r in self.run_it("requests")[1]["requests"]], ["two"])
        self.assertEqual(self.run_it("answered", "--request", "nope", "--reply", "x")[1]["result"], "refused")


class FindingTests(RelayCase):
    def test_a_relayed_finding_is_a_finding_of_its_item_and_closes_as_one(self):
        relay.add(self.mine, self.view_records(), "item-1", "Also on Linux.")
        records = self.view_records()
        [found] = findings(records, "item-1")
        self.assertEqual(found.kind, "owner-finding")
        L.conductor_record(self.mine, "assignment", {"item": "item-1", "host": HOST, "epoch": 4, "repos": [REPO]})
        self.mine.append("closure", {"item": "item-1", "epoch": 4, "finding": found.body["finding"], "fix": "", "reply": "done"})
        self.mine.push()
        self.assertEqual(still_open(self.view_records(), "item-1"), [])

    def view_records(self):
        view = self.view()
        view.refresh()
        return view.all_records()

    def test_another_host_cannot_write_one(self):
        other = Ledger(self.tmp / "other", "vadgr-linux-01", self.remote_url)
        other.create_or_join(None)
        with self.assertRaises(ValueError):
            other.append("owner-finding", {"item": "item-1"})


if __name__ == "__main__":
    unittest.main()
