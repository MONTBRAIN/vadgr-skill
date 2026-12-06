import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import ControlCase
from tests.fake_github import FakeGitHub
from tests.support import git

from commands import resume
from commands.machine_lock import host_platform
from effects import run as run_
from effects.authority import Authority, work_claim, ESCALATION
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

    def assign(self, item="item-1", host=HOST, epoch=3, repos=(REPO, DOCS), by=None):
        L.conductor_record(by or self.mine, "assignment", {"item": item, "host": host, "epoch": epoch, "repos": list(repos)})

    def view(self):
        from commands.view import LedgerView
        return LedgerView(self.home / "ledger")


class AuthorityTests(HostCase):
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
        for host, ok in ((HOST, True), (OTHER, False)):
            fields = {"repo": REPO, "number": "5", "head": "h", "host": host, "body": "b"}
            self.assertEqual(self.why("submit-review", fields) is None, ok)

    def test_an_escalation_is_an_issue_in_the_home_repository_and_nothing_else(self):
        good = {"repo": DOCS, "label": "vadgr-escalation", "title": "t", "body": "b"}
        self.assertIsNone(self.why("issue", good, ESCALATION))
        self.assertIsNotNone(self.why("issue", {**good, "repo": REPO}, ESCALATION))
        self.assertIsNotNone(self.why("issue", {**good, "label": "bug"}, ESCALATION))
        self.assertIsNotNone(self.why("close-issue", {"repo": DOCS, "number": "5"}, ESCALATION))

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

    def test_halt_and_an_unreachable_ledger(self):
        self.owner_writes("HALT", "", "stop all")
        self.assertIn("stop all", Authority(self.view(), HOST, DOCS).halted())
        self.remote.rename(self.tmp / "away.git")
        self.assertIsNotNone(Authority(self.view(), HOST, DOCS).halted())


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
        self.assertEqual((code, json.loads(out[0])), (0, {"kind": "review", "item": "item-1", "duration_s": 60, "brief": "why"}))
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
        """The lookup sees it once its command has run."""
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
