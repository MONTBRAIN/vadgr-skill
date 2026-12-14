import json
import os
import unittest
from unittest import mock
from datetime import datetime, timezone

from tests.control_support import VERSION_ONE, ControlCase
from tests.support import full_constants, git

from ledger import gitcmd
from ledger.control import DEFAULT_CONSTANTS
from commands.view import LedgerView
from ledger.store import LedgerUnreachable, PushOutcome

SETTINGS = json.dumps({"schema": 1, "owner": "owner-1", "docs": "ORG/docs", "store": "ORG/store", "skill": "ORG/skill",
                       "products": ["ORG/one"], "recorded": {}})
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


class ViewCase(ControlCase):
    def view(self, clone=None, **kwargs) -> LedgerView:
        if clone is None:
            clone = self.tmp / "phone"
            if not clone.exists():
                self.any_clone()
        return LedgerView(clone, now=lambda: NOW, **kwargs)

    def refreshed(self, **kwargs) -> LedgerView:
        v = self.view(**kwargs)
        v.refresh()
        return v


class HaltTests(ViewCase):
    def test_no_halt_is_none(self):
        self.joined("vadgr-win-01")
        self.assertIsNone(self.refreshed().halted())

    def test_halt_names_who_and_why_from_the_commit(self):
        self.joined("vadgr-win-01")
        self.owner_writes("HALT", "x", "halt: a bad release")
        self.owner_writes("note", "y", "a later commit")
        halt = self.refreshed().halted()
        self.assertEqual((halt.who, halt.why), ("The Owner", "halt: a bad release"))

    def test_halt_is_its_presence_alone(self):
        self.joined("vadgr-win-01")
        for text in ("", "false", "{", "cleared"):
            self.owner_writes("HALT", text, f"halt with {text!r}")
            self.assertIsNotNone(self.refreshed().halted(), repr(text))
            self.owner_writes("HALT", None, "clear")
            self.assertIsNone(self.refreshed().halted())
        self.owner_writes("HALT", "again", "the newer halt")
        self.assertEqual(self.refreshed().halted().why, "the newer halt")

    def test_a_halt_directory_is_halt_too(self):
        self.joined("vadgr-win-01")
        self.owner_writes("HALT/reason.txt", "x", "halt as a folder")
        self.assertEqual(self.refreshed().halted().why, "halt as a folder")

    def test_an_edited_halt_names_the_commit_that_added_it(self):
        self.joined("vadgr-win-01")
        self.owner_writes("HALT", "a", "the halt")
        self.owner_writes("HALT", "b", "an edit of it")
        self.assertEqual(self.refreshed().halted().why, "the halt")

    def test_another_file_named_like_halt_is_not_halt(self):
        self.joined("vadgr-win-01")
        self.owner_writes("HALTED", "x", "not a halt")
        self.owner_writes("notes/HALT", "x", "not a halt")
        self.assertIsNone(self.refreshed().halted())


class LedgerReadTests(ViewCase):
    def test_lease_and_records_come_from_the_remote(self):
        a = self.joined("vadgr-win-01")
        rec = a.append("event", {"n": 1})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        v = self.refreshed()
        self.assertEqual(v.lease().holder, "vadgr-win-01")
        self.assertEqual([r.id for r in v.records("vadgr-win-01")], [rec.id])
        self.assertEqual(v.records("vadgr-macos-01"), [])

    def test_a_record_with_a_line_separator_is_one_record(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"t": "a b"})
        a.push()
        self.assertEqual([r.body for r in self.refreshed().records("vadgr-win-01")], [{"t": "a b"}])

    def test_the_view_never_touches_the_clone(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"unpushed": True})
        b = self.joined("vadgr-macos-01")
        pushed = b.append("event", {"remote": True})
        b.push()
        refs = git(a.clone, "for-each-ref", "refs/heads", "refs/remotes").stdout
        status = git(a.clone, "status", "--porcelain=v2", "--branch").stdout
        v = self.view(a.clone)
        v.refresh()
        self.assertEqual(v.records("vadgr-win-01"), [])
        self.assertEqual([r.id for r in v.records("vadgr-macos-01")], [pushed.id])
        self.assertEqual(git(a.clone, "for-each-ref", "refs/heads", "refs/remotes").stdout, refs)
        self.assertEqual(git(a.clone, "status", "--porcelain=v2", "--branch").stdout, status)
        self.assertFalse((a.clone / ".git" / "FETCH_HEAD").exists() and
                         "control" in (a.clone / ".git" / "FETCH_HEAD").read_text())
        self.assertEqual(a.pending(), 1)

    def test_a_bad_lease_is_none_not_an_error(self):
        a = self.joined("vadgr-win-01")
        (a.clone / "lease.json").write_text("{", encoding="utf-8")
        a.commit(["lease.json"], "break it")
        a.push()
        self.assertIsNone(self.refreshed().lease())

    def test_a_rewound_remote_is_still_read(self):
        a = self.joined("vadgr-win-01")
        first = git(a.clone, "rev-parse", "HEAD").stdout.strip()
        a.append("event", {})
        a.push()
        self.assertEqual(len(self.refreshed().records("vadgr-win-01")), 1)
        git(self.remote, "update-ref", "refs/heads/ledger", first)
        self.assertEqual(self.refreshed().records("vadgr-win-01"), [])


class HostMapTests(ViewCase):
    def test_a_valid_host_map_is_read(self):
        self.joined("vadgr-win-01")
        self.assertEqual(self.refreshed().host_map(), VERSION_ONE)

    def test_a_bad_host_map_keeps_the_last_valid_one(self):
        self.joined("vadgr-win-01")
        self.refreshed().host_map()
        for text in ("{", json.dumps({"schema": 1}), None):
            self.owner_writes("hosts.json", text, "a bad commit")
            self.assertEqual(self.refreshed().host_map(), VERSION_ONE)

    def test_refresh_alone_keeps_a_copy_of_the_map(self):
        self.joined("vadgr-win-01")
        self.refreshed()
        self.owner_writes("hosts.json", "{", "a bad commit")
        self.assertEqual(self.refreshed().host_map(), VERSION_ONE)

    def test_no_valid_copy_at_all_is_none(self):
        self.joined("vadgr-win-01")
        self.owner_writes("hosts.json", "{", "bad from the start")
        self.assertIsNone(self.refreshed().host_map())


class ControlProblemTests(ViewCase):
    GOOD = {"hosts.json": json.dumps(VERSION_ONE, indent=1), "constants.json": json.dumps(full_constants())}

    def setUp(self):
        super().setUp()
        self.joined("vadgr-win-01")
        self.seen = self.view()

    def problems(self, files: dict[str, str | None]) -> list[str]:
        for name, text in files.items():
            self.owner_writes(name, text, name)
        self.seen.refresh()
        return self.seen.control_problems()

    def test_files_that_are_whole_have_none(self):
        self.assertEqual(self.problems(self.GOOD), [])

    def test_what_is_wrong_with_a_file_is_one_line_of_it(self):
        self.problems(self.GOOD)
        bad = full_constants(surprise=1)
        bad.pop("daily_spend_usd_per_host")
        (line,) = self.problems({"constants.json": json.dumps(bad)})
        self.assertEqual(line.count("constants.json"), 1, line)
        self.assertTrue(line.startswith("constants.json: "), line)
        self.assertIn("surprise", line)
        self.assertIn("daily_spend_usd_per_host", line)
        self.assertEqual(self.seen.constants(), full_constants())
        hosts, constants = self.problems({"hosts.json": "{"})
        self.assertTrue(hosts.startswith("hosts.json: not valid JSON") and constants.startswith("constants.json: "), hosts)

    def test_one_that_was_never_there_is_no_fault_and_one_that_is_gone_is(self):
        self.assertEqual(self.problems({}), [])
        self.problems({**self.GOOD, "authority/settings.json": SETTINGS, "authority/ceiling.json": "{", "authority/mode.json": "{"})
        names = ("hosts.json", "constants.json", "authority/settings.json")
        self.assertEqual(self.problems(dict.fromkeys((*names, "authority/ceiling.json", "authority/mode.json"))),
                         [f"{name}: it is gone" for name in names])       # no ceiling and no mode have a rule
        new = LedgerView(self.any_clone("new"), now=lambda: NOW)
        new.refresh()
        self.assertEqual(len(new.control_problems()), 3)                  # a clone that never saw them says the same

    def test_a_look_that_fails_is_no_answer(self):
        self.problems({**self.GOOD, "authority/ceiling.json": "{"})
        real = gitcmd.run
        for word in ("show", "ls-tree", "log"):
            if word == "log":
                self.problems({"constants.json": None})

            def run(clone, *args, check=True, **kw):
                if args[0] == word:
                    return real(clone, "no-such-command", check=check, **kw)
                return real(clone, *args, check=check, **kw)
            with mock.patch("commands.view.gitcmd.run", run), self.assertRaises(gitcmd.GitError, msg=word):
                self.seen.control_problems()

    def test_the_records_of_the_owner(self):
        got = self.problems({**self.GOOD, "authority/settings.json": "{", "authority/ceiling.json": "[]", "authority/mode.json": "{}"})
        self.assertEqual([line.partition(":")[0] for line in got],
                         ["authority/settings.json", "authority/ceiling.json", "authority/mode.json"])

    def test_a_setting_that_nobody_checked_yet_is_not_ignored(self):
        self.assertEqual(self.problems({**self.GOOD, "authority/settings.json": SETTINGS}), [])


class ExpiryLeadTests(ViewCase):
    def test_the_lead_comes_from_the_constants_then_the_copy_then_the_default(self):
        from ledger.control import DEFAULT_CONSTANTS
        self.joined("vadgr-win-01")
        default = DEFAULT_CONSTANTS["expiry_watch_lead_s"]
        self.assertEqual(self.refreshed().expiry_lead_s(), default)
        mine = full_constants(expiry_watch_lead_s=5 * 86400)
        self.owner_writes("constants.json", json.dumps(mine), "constants")
        self.assertEqual(self.refreshed().expiry_lead_s(), 5 * 86400)
        self.owner_writes("constants.json", "{", "bad")
        self.assertEqual(self.refreshed().expiry_lead_s(), 5 * 86400)

    def test_a_git_call_that_fails_keeps_the_last_valid_constants(self):
        # The defaults would set a $50 ceiling and rebuild the cycle for one look.
        from ledger import gitcmd
        self.joined("vadgr-win-01")
        mine = full_constants(daily_spend_usd_per_host=500)
        self.owner_writes("constants.json", json.dumps(mine), "constants")
        view = self.refreshed()
        self.assertEqual(view.constants()["daily_spend_usd_per_host"], 500)
        with mock.patch.object(view, "_show", side_effect=gitcmd.GitTimeout(("show",), None, "timed out")):
            self.assertEqual(view.constants()["daily_spend_usd_per_host"], 500)

    def test_a_refresh_alone_keeps_a_copy_of_the_constants(self):
        self.joined("vadgr-win-01")
        mine = full_constants(expiry_watch_lead_s=5 * 86400)
        self.owner_writes("constants.json", json.dumps(mine), "constants")
        self.refreshed()
        self.owner_writes("constants.json", "{", "bad")
        self.assertEqual(self.refreshed().expiry_lead_s(), 5 * 86400)


class RefreshTests(ViewCase):
    def test_before_the_first_refresh_there_is_no_state(self):
        v = self.view()
        self.assertIsNone(v.fetched_at())

    def test_refresh_records_when_it_worked(self):
        self.joined("vadgr-win-01")
        self.refreshed()
        self.assertEqual(self.view().fetched_at(), NOW)

    def test_unreachable_keeps_the_last_state_and_its_time(self):
        self.joined("vadgr-win-01")
        v = self.refreshed()
        self.remote.rename(self.tmp / "away.git")
        with self.assertRaises(LedgerUnreachable):
            v.refresh()
        self.assertEqual(v.fetched_at(), NOW)
        self.assertEqual(v.lease().holder, "vadgr-win-01")

    def test_a_missing_control_branch_is_unreadable_and_moves_neither_ref(self):
        a = self.joined("vadgr-win-01")
        v = self.refreshed()
        a.append("event", {})
        a.push()
        git(self.remote, "update-ref", "-d", "refs/heads/control")
        with self.assertRaises(LedgerUnreachable):
            v.refresh()
        self.assertEqual(v.records("vadgr-win-01"), [])
        self.assertIsNotNone(v.host_map())

    def test_a_fetch_that_can_move_one_ref_only_moves_neither(self):
        a = self.joined("vadgr-win-01")
        v = self.refreshed()
        a.append("event", {})
        a.push()
        self.owner_writes("HALT", "", "stop all")
        lock = self.tmp / "phone" / ".git" / "refs" / "vadgr-view" / "control.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("", encoding="utf-8")
        with self.assertRaises(LedgerUnreachable):
            v.refresh()
        self.assertEqual(v.records("vadgr-win-01"), [])
        lock.unlink()
        v.refresh()
        self.assertEqual(len(v.records("vadgr-win-01")), 1)
        self.assertIsNotNone(v.halted())

    def losing(self, why: str, times: int):
        """Git, whose first fetches fail with that text, and the number of fetches."""
        real, calls = gitcmd.run, []

        def run(cwd, *args, **kwargs):
            if args[0] == "fetch":
                calls.append(args)
                if len(calls) <= times:
                    raise gitcmd.GitError(args, None, why)
            return real(cwd, *args, **kwargs)
        return mock.patch.object(gitcmd, "run", run), calls

    def test_a_fetch_that_another_process_overtook_is_made_again(self):
        a = self.joined("vadgr-win-01")
        v = self.refreshed()
        a.append("event", {})
        a.push()
        for n, why in enumerate(("error: cannot lock ref 'refs/vadgr-view/control': is at 1 but expected 2",
                                 "error: couldn't set 'refs/vadgr-view/ledger'"), 1):       # a writer of the ledger cleared its lock
            with self.subTest(why=why):
                git_as, calls = self.losing(why, 2)
                with git_as:
                    v.refresh()
                self.assertEqual((len(calls), len(v.records("vadgr-win-01"))), (3, n))
                a.append("event", {})
                a.push()

    def test_a_fetch_is_not_made_again_for_ever_nor_for_another_reason(self):
        self.joined("vadgr-win-01")
        v = self.refreshed()
        for why, made in (("error: cannot lock ref 'refs/vadgr-view/control': is at 1 but expected 2", 3), ("fatal: no such host", 1)):
            with self.subTest(why=why):
                git_as, calls = self.losing(why, 9)
                with git_as, self.assertRaisesRegex(LedgerUnreachable, why[-10:]):
                    v.refresh()
                self.assertEqual(len(calls), made)

    def test_a_refresh_starts_no_maintenance_beside_the_writer_of_the_clone(self):
        # The ledger packs its clone itself, under its lock, and its heal clears the lock files of any other git.
        self.joined("vadgr-win-01")
        v, trace = self.view(), self.tmp / "trace.txt"
        with mock.patch.dict(os.environ, {"GIT_TRACE": str(trace)}):
            v.refresh()
        ran = trace.read_text(encoding="utf-8")
        self.assertIn("fetch", ran)
        self.assertNotRegex(ran, r"maintenance run|gc --auto")

    def test_a_folder_that_is_not_a_clone_is_unreadable(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(LedgerUnreachable):
            self.view(plain).refresh()
        with self.assertRaises(LedgerUnreachable):
            self.view(self.tmp / "absent").refresh()
        self.assertIsNone(self.view(plain).fetched_at())

    def test_it_works_from_a_linked_worktree(self):
        self.joined("vadgr-win-01")
        main = self.any_clone("main")
        git(main, "fetch", "-q", "origin", "control")
        git(main, "worktree", "add", "-q", "--detach", str(self.tmp / "linked"), "FETCH_HEAD")
        v = self.view(self.tmp / "linked")
        v.refresh()
        self.assertEqual(v.host_map(), VERSION_ONE)


class ConstantsTests(ControlCase):
    def test_before_there_is_any_clone_they_are_the_defaults_of_the_design(self):
        self.assertEqual(LedgerView(self.tmp / "nowhere").constants(), DEFAULT_CONSTANTS)


class AllRecordsTests(ControlCase):
    def test_the_records_of_every_host_in_the_fetched_ledger(self):
        for host in ("vadgr-win-01", "vadgr-linux-01"):
            ledger = self.joined(host)
            ledger.append("event", {"by": host})
            ledger.push()
        view = LedgerView(self.tmp / "vadgr-win-01")
        view.refresh()
        self.assertEqual({r.body["by"] for r in view.all_records() if r.kind == "event"}, {"vadgr-win-01", "vadgr-linux-01"})


if __name__ == "__main__":
    unittest.main()
