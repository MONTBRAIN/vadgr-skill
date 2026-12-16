import contextlib
import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.control_support import ControlCase
from tests.set_one import full_constants
from tests.support import git

from commands import halt, host, retry, stop
from commands.view import LedgerView
from ledger.lease import conductor_record as lease_record
from ledger.records import Lease
from ledger.store import Ledger
from owner import control as owner_control
from owner import halt as owner_halt
from supervisor.blocked import Blocked

HOST = "vadgr-win-01"
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


class HostCase(ControlCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "host.json").write_text(json.dumps(
            {"schema": 1, "host_id": HOST, "machine_id": "m1", "platform": "windows"}), encoding="utf-8")
        self.mine = Ledger(self.home / "ledger", HOST, self.remote_url, lock_path=self.home / "ledger.lock")
        self.mine.create_or_join(Lease(HOST, 1, 0, 900))
        for module in (stop, retry, halt):
            patch = mock.patch.object(module, "now", lambda: NOW)
            patch.start()
            self.addCleanup(patch.stop)

    def run_it(self, module, *argv) -> tuple[int, list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(host, "push_retry_s", lambda clone, control: 0.1):
            code = module.main([*argv, "--home", str(self.home)])
        return code, out.getvalue().splitlines()

    def recorded(self, kind: str) -> list[dict]:
        return [r.body for r in self.mine.records(HOST) if r.kind == kind]

    def on_remote(self, kind: str) -> list[dict]:
        return [r.body for r in self.remote_records(HOST) if r.kind == kind]


class LoadTests(HostCase):
    def test_a_command_tries_a_push_for_as_long_as_the_owner_says(self):
        self.assertEqual(host.load(self.home).ledger.retry_window_s, 120)
        self.owner_writes("constants.json", json.dumps({**full_constants(), "ledger_push_retry_s": 7}), "seven")
        LedgerView(self.home / "ledger").refresh_control()
        self.assertEqual(host.load(self.home).ledger.retry_window_s, 7)


class HomeTests(unittest.TestCase):
    def test_a_session_is_told_its_home_and_a_person_has_the_default(self):
        with mock.patch.dict("os.environ", {"VADGR_HOME": "/v home"}):
            self.assertEqual(host.default_home(), Path("/v home"))
        with mock.patch.dict("os.environ", {"VADGR_HOME": ""}):
            self.assertIn(host.default_home(), (Path("C:/vadgr"), Path.home() / "vadgr"))


class StopTests(HostCase):
    def test_stop_writes_one_record(self):
        code, out = self.run_it(stop)
        self.assertEqual(code, 0)
        self.assertEqual(self.on_remote("stop"), [{"stop": "owner", "state": "set", "until": None, "reason": "stopped by the owner"}])

    def test_already_stopped_is_0_and_writes_nothing(self):
        self.run_it(stop)
        self.assertEqual(self.run_it(stop)[0], 0)
        self.assertEqual(len(self.recorded("stop")), 1)

    def test_until(self):
        for text, seconds in (("30m", 1800), ("2h", 7200), ("3d", 259200)):
            self.run_it(stop, "--until", text)
            want = (NOW + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.assertEqual(self.recorded("stop")[-1]["until"], want)
        self.assertEqual(len(self.recorded("stop")), 3)

    def test_the_same_end_again_writes_nothing_and_another_does(self):
        self.run_it(stop, "--until", "2h")
        self.run_it(stop, "--until", "2h")
        self.assertEqual(len(self.recorded("stop")), 1)
        self.run_it(stop)                      # from now on, with no end
        self.assertEqual(self.recorded("stop")[-1]["until"], None)

    def test_a_stop_that_has_ended_or_was_cleared_is_written_again(self):
        self.mine.append("stop", {"stop": "owner", "state": "set", "until": "2026-11-30T11:00:00Z", "reason": ""})
        self.run_it(stop)
        self.mine.append("stop", {"stop": "owner", "state": "cleared", "until": None, "reason": ""})
        self.run_it(stop)
        self.assertEqual([r["state"] for r in self.recorded("stop")], ["set", "set", "cleared", "set"])

    def test_a_budget_stop_is_another_stop(self):
        self.mine.append("stop", {"stop": "budget", "state": "set", "until": None, "reason": ""})
        self.run_it(stop)
        self.assertEqual([r["stop"] for r in self.recorded("stop")], ["budget", "owner"])

    def test_a_bad_duration_is_refused(self):
        for text in ("", "0m", "-1h", "2", "h", "2w", "1.5h", "99999d"):
            with self.assertRaises(SystemExit):
                self.run_it(stop, "--until", text)
        self.assertEqual(self.recorded("stop"), [])

    def test_an_unreachable_ledger_still_stops_this_host(self):
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_it(stop)
        self.assertEqual(code, 7)
        # The supervisor of this host reads its own records.
        self.assertEqual(len(self.recorded("stop")), 1)

    def test_a_machine_that_is_no_host_exits_5(self):
        (self.home / "host.json").unlink()
        for module, args in ((stop, ()), (retry, ("item-1",)), (halt, ("why",))):
            self.assertEqual(self.run_it(module, *args)[0], 5)
        self.assertEqual(self.mine.records(HOST), [])

    def test_an_unreadable_identity_exits_5(self):
        for text in ("", "{", "{}", '{"schema": 1, "host_id": 5}'):
            (self.home / "host.json").write_text(text)
            self.assertEqual(self.run_it(stop)[0], 5, text)

    def test_no_ledger_clone_exits_7(self):
        (self.home / "ledger").rename(self.tmp / "gone")
        self.assertEqual(self.run_it(stop)[0], 7)
        self.assertFalse((self.home / "ledger").exists())


class RetryTests(HostCase):
    def blocked(self, item="item-1", age_s=1200, host_id=HOST, **look):
        """An item that is blocked for a day, and the last look at it."""
        def at(seconds):
            return mock.patch("verify.records._utc_now", lambda: (NOW - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        with at(86400):
            lease_record(self.mine, "assignment", {"item": item, "epoch": 1, "host": host_id, "repos": []})
            self.mine.append("item", {"item": item, "epoch": 1, "state": "blocked", "head": "", "from": "planned", "why": "no screen", "phase": 0,
                                      "iteration": 14, "repo": "ORG/vadgr", "minor": "0.9.9"})
        if look:
            with at(age_s):
                self.mine.append("look", {"item": item, "epoch": 1, "cell": "", "found": "", "owner": "", **look})

    def test_one_that_waits_for_the_owner_says_so(self):
        self.blocked(found="no phone is connected", owner="phone")
        code, out = self.run_it(retry, "item-1")
        self.assertEqual((code, out), (6, ["asked", "item-1 waits for you, phone: no phone is connected", "looked 20m ago, next look in 40m"]))
        self.assertEqual(self.on_remote("retry-requested"), [{"target": "item-1"}])

    def test_one_that_waits_for_nobody_is_asked(self):
        self.blocked(found="the build is red")
        self.assertEqual(self.run_it(retry, "item-1"), (0, ["asked", "item-1 is blocked: the build is red", "looked 20m ago, next look in 40m"]))

    def test_one_that_is_due_says_now(self):
        self.blocked()
        self.assertEqual(self.run_it(retry, "item-1"), (0, ["asked", "item-1 is blocked: no screen", "looked 1d ago, next look now"]))

    def test_one_that_is_not_blocked(self):
        self.blocked()
        self.assertEqual(self.run_it(retry, "item-2"), (0, ["asked", "item-2 is not blocked"]))

    def test_a_cell_in_two_items_waits_when_one_of_them_does(self):
        rows = [Blocked(name, "A1", HOST, why, owner, "2026-11-30T11:00:00Z") for name, why, owner in (("i1", "red", ""), ("i2", "no phone", "phone"))]
        with mock.patch.object(retry, "blocked", lambda records: rows):
            code, out = self.run_it(retry, "A1")
            self.assertEqual((code, out[1::2]), (6, ["i1 A1 is blocked: red", "i2 A1 waits for you, phone: no phone"]))
            code, out = self.run_it(retry, "i1")
            self.assertEqual((code, out[1::2]), (0, ["i1 A1 is blocked: red"]))

    def test_one_of_a_retired_host_waits_for_nobody(self):
        self.blocked(found="no phone", owner="phone")
        with mock.patch.object(retry, "retired", lambda records: {HOST}):
            self.assertEqual(self.run_it(retry, "item-1"), (0, ["asked", "item-1 is not blocked"]))

    def test_the_text_of_a_record_is_printed_as_ascii(self):
        self.blocked(found="no \x1b[31mphone", owner="phone")
        self.assertIn("no ?[31mphone", self.run_it(retry, "item-1")[1][1])

    def test_each_call_is_one_event(self):
        for _ in range(2):
            self.assertEqual(self.run_it(retry, "item-1")[0], 0)
        self.assertEqual(self.on_remote("retry-requested"), [{"target": "item-1"}] * 2)

    def test_a_target_that_is_no_name_is_refused(self):
        for bad in ("", " ", "a b", "x" * 201, "-x", "a\nb"):
            with self.assertRaises(SystemExit):
                self.run_it(retry, bad) if not bad.startswith("-") else self.run_it(retry, "--", bad)
        self.assertEqual(self.recorded("retry-requested"), [])

    def test_unreachable_exits_7_and_keeps_the_event(self):
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.run_it(retry, "item-1")[0], 7)
        self.assertEqual(len(self.recorded("retry-requested")), 1)


class HaltTests(HostCase):
    def test_a_host_records_the_request_and_names_the_owners_command(self):
        code, out = self.run_it(halt, 'a "bad" release')
        self.assertEqual(code, 0)
        self.assertEqual(self.on_remote("halt-requested"), [{"set": True, "reason": 'a "bad" release'}])
        text = "\n".join(out)
        self.assertIn('  python owner/halt.py --clone DOCUMENTS_CLONE "a  bad  release"', text)
        self.assertNotIn("HALT", git(self.remote, "ls-tree", "--name-only", "control").stdout)

    def test_the_printed_command_runs_nothing_of_the_reason_in_any_shell(self):
        # The reason comes from a host; the owner pastes the line into a shell.
        code, out = self.run_it(halt, "x $(rm -rf ~) `id` \"q\" %PATH% ; & | > " + chr(92) + " '")
        line = [l for l in out if "owner/halt.py" in l][0]
        quoted = line.split("owner/halt.py --clone DOCUMENTS_CLONE ", 1)[1]
        self.assertTrue(quoted.startswith('"') and quoted.endswith('"'), quoted)
        for c in "$`%;&|><'" + chr(92):
            self.assertNotIn(c, quoted[1:-1], (c, quoted))
        self.assertNotIn('"', quoted[1:-1])

    def test_a_reason_that_looks_like_an_option_is_printed_as_none(self):
        # A pasted "--clear" would lift a halt instead of setting it.
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()),                 mock.patch.object(host, "push_retry_s", lambda clone, control: 0.1):
            halt.main(["--home", str(self.home), "--", "--clear"])
        line = [l for l in out.getvalue().splitlines() if "owner/halt.py" in l][0]
        self.assertNotIn('"--clear"', line)
        self.assertNotIn('"-', line)

    def test_a_reason_with_nothing_printable_still_gives_a_command_that_runs(self):
        code, out = self.run_it(halt, "$$$")
        line = [l for l in out if "owner/halt.py" in l][0]
        self.assertNotIn('""', line)

    def test_already_halted_is_0_and_writes_nothing(self):
        self.owner_writes("HALT", "", "stop all")
        code, out = self.run_it(halt, "again")
        self.assertEqual((code, self.recorded("halt-requested")), (0, []))
        self.assertIn("already", out[0])

    def test_clear(self):
        self.assertEqual(self.run_it(halt, "--clear"), (0, ["not halted"]))
        self.owner_writes("HALT", "", "stop all")
        code, out = self.run_it(halt, "--clear")
        self.assertEqual(self.on_remote("halt-requested"), [{"set": False, "reason": ""}])
        self.assertIn("  python owner/halt.py --clone DOCUMENTS_CLONE --clear", "\n".join(out))

    def test_a_reason_or_clear_and_not_both_or_none(self):
        for args in ((), ("why", "--clear"), ("",), ("  ",)):
            with self.assertRaises(SystemExit):
                self.run_it(halt, *args)

    def test_an_unreadable_control_branch_still_records_and_exits_7(self):
        git(self.remote, "update-ref", "-d", "refs/heads/control")
        self.assertEqual(self.run_it(halt, "why")[0], 7)
        self.assertEqual(len(self.recorded("halt-requested")), 1)

    def test_a_terminal_escape_in_the_reason_is_not_printed(self):
        _, out = self.run_it(halt, "x" + chr(27) + "[2J")
        self.assertTrue(all(32 <= ord(c) < 127 for line in out for c in line))


class WhoseHostTests(ControlCase):
    """The owner's commands run beside a host of another account, and never from the account of a host."""
    ME, HOST = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"

    def test_the_account_that_wrote_the_file_of_the_host_is_refused(self):
        path = self.tmp / "host.json"
        path.write_text("{}")
        self.assertFalse(owner_control.of_another(path))

    @unittest.skipUnless(os.name == "nt", "the accounts of Windows")
    def test_on_windows_both_must_be_people_and_not_the_same(self):
        for sids, other in (((self.HOST, self.ME), True), ((self.ME, self.ME), False), (("S-1-5-32-544", self.ME), False),
                            (("S-1-5-18", self.ME), False), ((self.HOST, "S-1-5-18"), False), (("", ""), False), ((self.HOST,), False)):
            with mock.patch.object(owner_control, "_sids", lambda path: list(sids)):
                self.assertIs(owner_control.of_another(self.tmp), other, sids)

    @unittest.skipUnless(os.name == "nt", "the accounts of Windows")
    def test_the_system_says_who_owns_a_file_and_who_asks(self):
        owner, me = owner_control._sids(Path(os.environ["SystemRoot"]) / "win.ini")
        self.assertTrue(owner.startswith("S-1-5-") and owner != me, (owner, me))
        self.assertRegex(me, r"\AS-1-5-21-")

    @unittest.skipUnless(os.name == "nt", "the accounts of Windows")
    def test_it_asks_with_no_module_to_load(self):
        # A module that does not load on a busy machine would refuse the owner's own stop.
        with mock.patch.object(owner_control, "_ASK_SIDS", "$PSModuleAutoLoadingPreference='None';" + owner_control._ASK_SIDS):
            self.assertEqual(len(owner_control._sids(Path(os.environ["SystemRoot"]) / "win.ini")), 2)

    @unittest.skipUnless(os.name == "nt", "the accounts of Windows")
    def test_what_cannot_be_read_is_refused(self):
        self.assertFalse(owner_control.of_another(self.tmp / "none"))

    @unittest.skipIf(os.name == "nt", "the accounts of POSIX")
    def test_on_posix_by_the_user_id(self):
        path = self.tmp / "host.json"
        path.write_text("{}")
        with mock.patch("os.getuid", lambda: path.stat().st_uid + 1):
            self.assertTrue(owner_control.of_another(path))
        with mock.patch.object(Path, "stat", lambda path: mock.Mock(st_uid=0)):
            self.assertFalse(owner_control.of_another(path))        # root is no person, as of an elevated setup
        self.assertFalse(owner_control.of_another(self.tmp / "none"))

    def test_the_commands_ask_it_for_each_home_that_has_a_host(self):
        homes = [self.tmp / name for name in ("a", "b", "c")]
        for home in homes[:2]:
            (home / "supervisor").mkdir(parents=True)
            (home / "host.json").write_text("{}")
        # Setup can run elevated, and then the host file is of no person. What its supervisor writes is.
        # Until its supervisor has run there is no such file, and then the host file says it.
        alive, file = homes[1] / "supervisor" / "alive", homes[1] / "host.json"
        for home in homes[:2]:
            (home / "supervisor" / "alive").write_text("x")
        for ran, mine, code in ((True, None, 0), (True, alive, 1), (True, file, 0), (False, None, 0), (False, file, 1)):
            if not ran:
                alive.unlink(missing_ok=True)
            with mock.patch.object(owner_control, "host_homes", lambda: homes), contextlib.redirect_stderr(io.StringIO()) as said, \
                    mock.patch.object(owner_control, "of_another", lambda path: path != mine):
                self.assertEqual(owner_control.Control(self.control, "control").open(), code, (ran, mine))
            self.assertEqual("account of a host" in said.getvalue(), code == 1)


class OwnerHaltTests(ControlCase):
    def run_it(self, *argv, home=None) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("owner.control.host_homes", lambda: [home] if home else []):
            code = owner_halt.main([*argv, "--clone", str(self.control)])
        return code, out.getvalue()

    def tip(self) -> list[str]:
        return git(self.remote, "ls-tree", "--name-only", "control").stdout.split()

    def test_halt_and_clear(self):
        before = git(self.control, "status", "--porcelain").stdout, git(self.control, "rev-parse", "HEAD").stdout
        self.assertEqual(self.run_it("a bad release")[0], 0)
        self.assertIn("HALT", self.tip())
        shown = git(self.remote, "log", "-1", "--format=%an%x00%s", "control").stdout.strip()
        self.assertEqual(shown, "The Owner\0a bad release")
        self.assertIn("hosts.json", self.tip())
        # His own checkout is not touched.
        self.assertEqual((git(self.control, "status", "--porcelain").stdout, git(self.control, "rev-parse", "HEAD").stdout),
                         before)
        self.assertEqual(self.run_it("--clear")[0], 0)
        self.assertNotIn("HALT", self.tip())
        self.assertIn("hosts.json", self.tip())

    def test_the_clone_has_no_default(self):
        # The skill repository holds no control branch, so his clone of the documents is named.
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch("owner.control.host_homes", lambda: []):
            owner_halt.main(["a bad release"])

    def test_twice_is_0_and_changes_nothing(self):
        self.run_it("one")
        head = git(self.remote, "rev-parse", "control").stdout
        code, out = self.run_it("two")
        self.assertEqual((code, git(self.remote, "rev-parse", "control").stdout), (0, head))
        self.assertIn("already", out)
        self.run_it("--clear")
        head = git(self.remote, "rev-parse", "control").stdout
        self.assertEqual((self.run_it("--clear")[0], git(self.remote, "rev-parse", "control").stdout), (0, head))

    def test_it_starts_from_the_remote_tip_and_never_forces(self):
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", "-b", "control", self.remote_url, str(other))
        for a in (("config", "user.name", "x"), ("config", "user.email", "x@y.invalid")):
            git(other, *a)
        (other / "newer").write_text("x")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "newer")
        git(other, "push", "-q", "origin", "control")
        self.assertEqual(self.run_it("why")[0], 0)
        self.assertIn("newer", self.tip())

    def test_a_commit_that_lands_meanwhile_is_kept(self):
        real = owner_control.gitcmd.run

        def meanwhile(cwd, *a, **kw):
            if a[0] == "push":
                self.owner_writes("newer", "x", "newer")
            return real(cwd, *a, **kw)

        with mock.patch.object(owner_control.gitcmd, "run", meanwhile):
            self.assertEqual(self.run_it("why")[0], 1)
        self.assertEqual(self.tip(), ["hosts.json", "newer"])

    def test_a_refused_push_is_1_and_a_missing_branch_is_7(self):
        hook = self.remote / "hooks" / "update"
        hook.write_text("#!/bin/sh\nexit 1\n", newline="\n")
        hook.chmod(0o755)
        self.assertEqual(self.run_it("why")[0], 1)
        hook.unlink()
        git(self.remote, "update-ref", "-d", "refs/heads/control")
        self.assertEqual(self.run_it("why")[0], 7)

    def test_it_never_runs_on_a_host(self):
        home = self.tmp / "vadgr"
        home.mkdir()
        (home / "host.json").write_text("{}")
        code, out = self.run_it("why", home=home)
        self.assertEqual(code, 1)
        self.assertIn("host", out)
        self.assertNotIn("HALT", self.tip())

    def test_a_reason_is_one_line(self):
        self.run_it("one\ntwo")
        self.assertEqual(git(self.remote, "log", "-1", "--format=%B", "control").stdout.strip(), "one two")


if __name__ == "__main__":
    unittest.main()
