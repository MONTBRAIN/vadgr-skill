import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path
from tests.fake_agent import FakeAgent, Session

from commands.machine_lock import host_platform
from commands.probes import Call
from supervisor import machine as M
from supervisor import sessions as SS
from supervisor.agent_cli import AgentCli, Listed
from supervisor.machine import Process
from supervisor.sessions import Entry, Sessions
from supervisor.state import State

PLATFORM = host_platform()
NONCE = "n" * 32


class CliTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeAgent()
        self.cli = AgentCli(self.fake)

    def test_listing(self):
        self.fake.sessions = [Session("aa", "/x", "p", pid=7), Session("bb", "/y", "q", running=False, state="done"),
                              Session("", "/z", "", kind="interactive", pid=9)]
        self.assertEqual(self.cli.listing(), [
            Listed("aa", "uuid-aa", "/x", "background", 7, "working", True),
            Listed("bb", "uuid-bb", "/y", "background", None, "done", False),
            Listed(None, "uuid-", "/z", "interactive", 9, None, True)])

    def test_an_unreadable_listing_is_none_and_not_empty(self):
        for call in (Call(None, "", "late"), Call(1, "[]", "x"), Call(0, "", ""), Call(0, "{}", ""), Call(0, "[1]", ""),
                     Call(0, '[{"cwd": 3}]', ""), Call(0, '[{"cwd": "/x", "sessionId": "s", "kind": "background", "pid": "7"}]', ""),
                     Call(0, '[{"cwd": "/x", "sessionId": "s", "kind": "background", "pid": true}]', ""),
                     Call(0, '[{"cwd": "/x", "sessionId": "s", "kind": "background", "id": 7}]', ""),
                     Call(0, '[{"sessionId": "s"}]', "")):
            self.fake.listing_answer = call
            self.assertIsNone(self.cli.listing(), call)
        self.fake.listing_answer = Call(0, "[]", "")
        self.assertEqual(self.cli.listing(), [])

    def test_a_row_without_a_session_id_is_kept_by_its_id_and_one_with_neither_goes(self):
        rows = [{"id": "cc", "cwd": "/x", "kind": "background", "startedAt": 1, "state": "working"},
                {"cwd": "/y", "kind": "interactive", "startedAt": 1}]
        self.fake.listing_answer = Call(0, json.dumps(rows), "")
        self.assertEqual(self.cli.listing(), [Listed("cc", None, "/x", "background", None, "working", True)])
        rows.append({"id": "dd", "cwd": "/x", "kind": "background", "startedAt": 1, "state": "working"})
        self.fake.listing_answer = Call(0, json.dumps(rows), "")
        self.assertEqual([r.id for r in self.cli.listing()], ["cc", "dd"])
        self.fake.listing_answer = Call(0, json.dumps([{"cwd": "/x", "kind": "background", "sessionId": 7}]), "")
        self.assertIsNone(self.cli.listing())
        # A row with no name but a process is still something the sweep can end.
        self.fake.listing_answer = Call(0, json.dumps([{"cwd": "/x", "kind": "background", "pid": 9}]), "")
        self.assertEqual(self.cli.listing(), [Listed(None, None, "/x", "background", 9, None, True)])

    def test_a_session_listed_with_its_session_id_by_one_call_only_is_one_row(self):
        bare = {"id": "cc", "cwd": "/x", "kind": "background", "startedAt": 1, "state": "working"}
        answers = iter([Call(0, json.dumps([bare]), ""), Call(0, json.dumps([dict(bare, sessionId="s", pid=9)]), "")])
        self.fake.listing_answer = None
        self.cli = AgentCli(lambda args, timeout_s, cwd=None, alone=False: next(answers))
        self.assertEqual(self.cli.listing(), [Listed("cc", "s", "/x", "background", 9, "working", True)])

    def test_every_call_is_made_without_the_job(self):
        # A background service that a call starts must outlive the call.
        self.cli.listing()
        self.cli.start("/vadgr x", "/agent")
        self.cli.stop(self.fake.sessions[0].id)
        self.assertEqual(len(self.fake.alone), 4)
        self.assertTrue(all(self.fake.alone))

    def test_start(self):
        sid, why, _ = self.cli.start("/vadgr x", "/agent")
        self.assertEqual((sid, why), (self.fake.sessions[0].id, ""))
        self.assertEqual(self.fake.calls[-1], ["claude", "--bg", "--permission-mode", "bypassPermissions", "/vadgr x"])
        self.assertEqual(self.fake.sessions[0].cwd, "/agent")

    def test_more_arguments_come_before_the_prompt(self):
        self.cli.start("/vadgr x", "/agent", ("--a", "b"))
        self.assertEqual(self.fake.calls[-1], ["claude", "--bg", "--permission-mode", "bypassPermissions", "--a", "b", "/vadgr x"])

    def test_a_start_that_gives_no_id(self):
        for call in (Call(None, "", "late"), Call(1, "", "refused"), Call(0, "", ""), Call(0, "started fine", "")):
            self.fake.start_answer = call
            sid, why, _ = self.cli.start("p", "/agent")
            self.assertIsNone(sid)
            self.assertTrue(why)

    def test_stop(self):
        sid, _, _ = self.cli.start("p", "/agent")
        self.assertTrue(self.cli.stop(sid))
        self.assertTrue(self.cli.stop(sid))
        self.assertFalse(self.cli.stop("ffffffff"))


class LogTests(unittest.TestCase):
    def test_log(self):
        asked = []

        def run(args, timeout_s, cwd=None, alone=False):
            asked.append(args)
            return answer
        for answer, want in ((Call(0, "usage limit", ""), "usage limit"), (Call(1, "x", "no"), ""), (Call(None, "", "late"), "")):
            self.assertEqual(AgentCli(run).log("aa"), want)
        self.assertEqual(asked[0], ["claude", "logs", "aa"])


class HoldersTests(unittest.TestCase):
    def test_this_machines_processes(self):
        token = "vtoken" + os.urandom(8).hex()
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", token])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertIn(p.pid, M.holders(token, PLATFORM))
        self.assertEqual(M.holders("no-such-" + os.urandom(8).hex(), PLATFORM), [])
        p.kill()
        p.wait()
        self.assertEqual(M.holders(token, PLATFORM), [])

    def test_it_does_not_find_itself(self):
        # The search's own command line must not hold the token.
        token = "vtoken" + os.urandom(8).hex()
        self.assertEqual(M.holders(token, PLATFORM), [])

    def test_an_unreadable_table_is_none(self):
        for platform in ("windows", "macos"):
            for call in (Call(None, "", "late"), Call(1, "", "x"), Call(0, "", "")):
                self.assertIsNone(M.holders("t", platform, run=lambda a, t, c=call: c), (platform, call))


class SessionsCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-sessions-"))
        self.agent_dir = self.home / "agent"
        self.fake = FakeAgent()
        self.boot = "boot-1"
        self.patches = [
            mock.patch.object(SS, "boot_id", lambda platform: self.boot),
            mock.patch.object(SS, "started", lambda pid, platform: f"s{pid}" if self.fake.alive(pid) else None),
            mock.patch.object(SS, "holders", lambda text, platform: self.fake.holders(text)),
            mock.patch.object(SS, "end_process", self.end_process),
            mock.patch.object(M.Process, "alive", lambda p, platform: p.boot == self.boot and self.fake.alive(p.pid)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.unkillable = False

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def end_process(self, process, platform):
        if not self.unkillable:
            self.fake.kill(process.pid)
        return not self.fake.alive(process.pid)

    def sessions(self, nonce=NONCE) -> Sessions:
        return Sessions(self.home, PLATFORM, nonce, AgentCli(self.fake))

    def token(self) -> str | None:
        return State(self.home).read_text("main-token")

    def book(self) -> dict:
        return json.loads((self.home / "session.json").read_text(encoding="utf-8"))

    def started_main(self, s=None) -> tuple[Sessions, Entry]:
        s = s or self.sessions()
        e = s.start_main()
        self.assertIsInstance(e, Entry, e)
        self.fake.appear(self.fake.sessions[-1])
        s.refresh()
        return s, s.live_main()


class StartTests(SessionsCase):
    def test_a_start_that_failed_with_no_process_leaves_the_book(self):
        s, _ = self.started_main()
        self.fake.start_answer = Call(1, "", "Workspace not trusted")
        self.assertEqual(s.start_child("review", 600, "item-1"), "Workspace not trusted")
        self.assertEqual(s.children(), [])

    def test_a_start_that_succeeded_with_no_id_stays_in_the_book(self):
        s, _ = self.started_main()
        self.fake.start_answer = Call(0, "started fine", "")
        self.assertEqual(s.start_child("review", 600, "item-1"), "the start gave no session id")
        self.assertEqual(len(s.children()), 1)

    def test_a_start_that_gave_no_answer_stays_in_the_book(self):
        # Ended at its time limit, it may still have started the session.
        s, _ = self.started_main()
        self.fake.start_answer = Call(None, "", "claude gave no answer in 120 s")
        self.assertEqual(s.start_child("review", 600, "item-1"), "claude gave no answer in 120 s")
        self.assertEqual(len(s.children()), 1)

    def test_the_sweep_tells_apart_sessions_listed_without_a_session_id(self):
        for prompt in ("other 1", "other 2"):
            self.fake.sessions.append(Session(f"{len(self.fake.sessions) + 0xc0:08x}", str(self.agent_dir), prompt))
        self.fake.session_ids = False
        self.assertEqual(self.sessions().sweep(spare_main=False), [])
        self.assertFalse(any(x.running for x in self.fake.sessions))

    def test_a_session_that_will_not_stop_is_told_when_its_session_id_appears_meanwhile(self):
        self.fake.sessions.append(Session("000000c0", str(self.agent_dir), "other"))
        self.fake.session_ids, self.fake.unstoppable = False, True
        listing = self.fake._listing

        def later(everything):
            # The second listing of the sweep names the session id that the first did not.
            self.fake.session_ids = len(self.fake.calls) > 3
            return listing(everything)

        self.fake._listing = later
        self.assertEqual(len(self.sessions().sweep(spare_main=False)), 1)

    def test_a_start_that_failed_but_runs_stays_in_the_book(self):
        s, _ = self.started_main()
        self.fake.start_answer, self.fake.started_without_answer = Call(1, "", "late"), True
        self.assertEqual(s.start_child("review", 600, "item-1"), "late")
        self.assertEqual(len(s.children()), 1)

    def test_a_child_whose_process_was_replaced_is_stopped_when_it_is_closed(self):
        s, _ = self.started_main()
        child = s.start_child("closing", 600, "item-1")
        self.fake.appear(self.fake.sessions[-1])
        s.refresh()
        child = s.child(child.token)
        self.fake.appear(self.fake.sessions[-1])       # the service started it again under another process
        self.assertTrue(s.ended(child))
        s.close(child)
        self.assertIn(["claude", "stop", child.id], self.fake.calls)
        self.assertFalse(self.fake.sessions[-1].running)

    def test_prune_stops_what_it_drops(self):
        s, _ = self.started_main()
        child = s.start_child("closing", 600, "item-1")
        self.fake.appear(self.fake.sessions[-1])
        s.refresh()
        child = s.child(child.token)
        self.fake.appear(self.fake.sessions[-1])
        s.prune()
        self.assertIn(["claude", "stop", child.id], self.fake.calls)
        self.assertEqual(s.children(), [])

    def test_start_main(self):
        seen = {}

        def at_start():
            seen["token"] = self.token()
            seen["entries"] = self.book()["entries"]

        self.fake.on_start = at_start
        s = self.sessions()
        e = s.start_main()
        self.assertRegex(e.token, r"^[0-9a-f]{32}$")
        self.assertEqual(self.token(), e.token)
        self.assertEqual(seen["token"], e.token)
        self.assertEqual([x["token"] for x in seen["entries"]], [e.token])
        self.assertIsNone(seen["entries"][0]["id"])
        self.assertEqual(self.fake.sessions[0].prompt, f"/vadgr resume --supervised {NONCE} {e.token}")
        self.assertEqual(Path(self.fake.sessions[0].cwd).resolve(), self.agent_dir.resolve())
        self.assertEqual(self.book()["entries"][0]["id"], self.fake.sessions[0].id)

    def test_refresh_records_the_process_once_it_appears(self):
        s = self.sessions()
        s.start_main()
        s.refresh()
        self.assertIsNone(s.live_main().process)
        self.fake.appear(self.fake.sessions[0])
        s.refresh()
        pid = self.fake.sessions[0].pid
        self.assertEqual(s.live_main().process, Process(pid, f"s{pid}", self.boot))
        self.assertEqual(s.live_main().session_id, "uuid-" + self.fake.sessions[0].id)

    def test_refresh_never_takes_another_sessions_process(self):
        s = self.sessions()
        s.start_main()
        self.fake.sessions.append(Session("other", str(self.agent_dir), "p", pid=77))
        s.refresh()
        self.assertIsNone(s.live_main().process)

    def test_a_recorded_process_is_not_replaced(self):
        s, e = self.started_main()
        self.fake.sessions[0].pid += 100
        s.refresh()
        self.assertEqual(s.live_main().process, e.process)

    def test_a_failed_start_is_a_reason_and_the_entry_stays_until_it_is_proved(self):
        self.fake.start_answer = Call(1, "", "refused by the service")
        s = self.sessions()
        self.assertIn("refused by the service", s.start_main())
        self.fake.start_answer = None
        self.assertIsInstance(s.start_main(), Entry)

    def test_a_start_that_worked_and_said_no_is_found_by_its_token(self):
        self.fake.start_answer, self.fake.started_without_answer = Call(None, "", "no answer"), True
        s = self.sessions()
        self.assertIsInstance(s.start_main(), str)
        first = self.fake.sessions[0]
        self.assertTrue(first.running)
        self.fake.start_answer = None
        self.fake.unstoppable = True
        why = s.start_main()
        self.assertIsInstance(why, str)
        self.assertEqual(len(self.fake.sessions), 1)
        self.fake.unstoppable = False
        self.assertIsInstance(s.start_main(), Entry)
        self.assertFalse(first.running)

    def test_each_start_has_its_own_token(self):
        s = self.sessions()
        tokens = set()
        for _ in range(3):
            tokens.add(s.start_main().token)
        self.assertEqual(len(tokens), 3)


class OneMainTests(SessionsCase):
    def test_an_earlier_main_is_ended_first(self):
        s, first = self.started_main()
        second = s.start_main()
        self.assertIsInstance(second, Entry)
        self.assertEqual([x.running for x in self.fake.sessions], [False, True])
        self.assertNotEqual(first.token, second.token)

    def test_no_second_main_while_one_may_live(self):
        s, first = self.started_main()
        self.fake.unstoppable = self.unkillable = True
        why = s.start_main()
        self.assertIsInstance(why, str)
        self.assertEqual(len(self.fake.sessions), 1)
        # The old one fails its next check although it still runs.
        self.assertNotEqual(self.token(), first.token)
        self.assertFalse(s.may_act(first.token))

    def test_a_session_that_will_not_stop_is_ended_by_its_process(self):
        s, _ = self.started_main()
        self.fake.unstoppable = True
        self.assertIsInstance(s.start_main(), Entry)
        self.assertEqual([x.running for x in self.fake.sessions], [False, True])

    def test_an_unreadable_listing_starts_nothing(self):
        s = self.sessions()
        s.start_main()
        self.fake.unstoppable = True
        self.fake.listing_answer = Call(1, "", "down")
        self.assertIsInstance(s.start_main(), str)
        self.assertEqual(len(self.fake.sessions), 1)

    def test_an_unreadable_listing_starts_nothing_even_with_no_entry(self):
        # A session of an earlier life could be there.
        self.fake.listing_answer = Call(None, "", "late")
        self.assertIsInstance(self.sessions().start_main(), str)
        self.assertEqual(self.fake.sessions, [])

    def test_an_unrecorded_process_and_an_unreadable_table_start_nothing(self):
        s = self.sessions()
        s.start_main()
        self.fake.sessions[0].running = False
        self.fake.sessions[0].id = "gone"     # the listing no longer knows it
        self.fake.table_unreadable = True
        self.assertIsInstance(s.start_main(), str)
        self.fake.table_unreadable = False
        self.assertIsInstance(s.start_main(), Entry)

    def test_a_new_supervisor_ends_the_session_of_the_old_one(self):
        s, _ = self.started_main()
        self.assertIsInstance(self.sessions("m" * 32).start_main(), Entry)
        self.assertEqual([x.running for x in self.fake.sessions], [False, True])

    def test_after_a_reboot_the_old_one_is_over_without_a_listing_of_it(self):
        s, _ = self.started_main()
        self.fake.sessions[0].running = False
        self.boot = "boot-2"
        self.assertIsInstance(self.sessions().start_main(), Entry)


class EndedTests(SessionsCase):
    def test_ended_only_by_proof(self):
        s, e = self.started_main()
        self.assertFalse(s.ended(e))
        self.fake.sessions[0].state = "done"          # finished its turn, process alive
        self.assertFalse(s.ended(e))
        self.fake.listing_answer = Call(0, "[]", "")  # omits it: proves nothing
        self.assertFalse(s.ended(e))
        self.fake.listing_answer = Call(1, "", "x")
        self.assertFalse(s.ended(e))
        self.fake.sessions[0].running = False         # the process is gone
        self.assertTrue(s.ended(e))

    def test_another_boot(self):
        s, e = self.started_main()
        self.boot = "boot-2"
        self.assertTrue(s.ended(e))

    def test_another_boot_is_proof_by_itself(self):
        s = self.sessions()
        s.start_main()
        e = s.live_main()                             # no process was recorded
        self.fake.listing_answer = Call(1, "", "x")   # and nothing can be listed
        self.assertFalse(s.ended(e))
        self.boot = "boot-2"
        self.assertTrue(s.ended(e))

    def test_an_unreadable_boot_id_is_no_proof_and_starts_nothing(self):
        s, e = self.started_main()
        self.boot = None
        with mock.patch.object(M.Process, "alive", lambda p, platform: True):
            self.assertFalse(s.ended(e))
        self.assertIsInstance(s.start_main(), str)
        self.assertEqual(len(self.fake.sessions), 1)

    def test_a_process_that_cannot_be_read_is_no_proof(self):
        s, e = self.started_main()
        with mock.patch.object(M.Process, "alive", side_effect=PermissionError("denied")):
            self.assertFalse(s.ended(e))

    def test_the_full_listing_shows_it_without_a_process(self):
        s = self.sessions()
        s.start_main()
        e = s.live_main()
        self.assertFalse(s.ended(e))                  # no process yet, but state working
        self.fake.sessions[0].running, self.fake.sessions[0].state = False, "done"
        self.assertTrue(s.ended(e))

    def test_no_process_ever_recorded(self):
        s = self.sessions()
        s.start_main()
        e = s.live_main()
        self.fake.sessions[0].id = "gone"
        self.assertFalse(s.ended(e))                  # it still runs and holds its token
        self.fake.sessions[0].running = False
        self.assertTrue(s.ended(e))
        # Another session of this host is listed, so it cannot be told.
        self.fake.sessions.append(Session("x", str(self.agent_dir), "q", pid=9))
        self.assertFalse(s.ended(e))

    def test_end_reports_what_it_proved(self):
        s, e = self.started_main()
        self.fake.unstoppable = self.unkillable = True
        self.assertFalse(s.end(e))
        self.unkillable = False
        self.assertTrue(s.end(e))

    def test_a_stop_that_says_yes_is_not_believed(self):
        s, e = self.started_main()
        self.unkillable = True
        with mock.patch.object(self.fake, "_stop", lambda sid: Call(0, "stopped", "")):
            self.assertFalse(s.end(e))


class SweepTests(SessionsCase):
    def test_the_sweep_touches_only_this_hosts_sessions(self):
        s, main = self.started_main()
        child = s.start_child("review", 600, "item-1")
        self.fake.appear(self.fake.sessions[-1])
        s.refresh()
        owners = [Session("own1", "C:/Users/owner/work", "p", pid=901),
                  Session("", "C:/Users/owner/work", "", kind="interactive", pid=903),
                  Session("own2", str(self.agent_dir / "inside"), "p", pid=905),
                  Session("own3", str(self.agent_dir) + "-2", "p", pid=907)]
        stranger = Session("stray", str(self.agent_dir), "p", pid=909)
        self.fake.sessions += [*owners, stranger]
        self.assertEqual(s.sweep(), [])
        self.assertFalse(stranger.running)
        self.assertTrue(all(o.running for o in owners))
        self.assertTrue(all(x.running for x in self.fake.sessions[:2]))

    def test_the_folder_is_compared_as_the_system_does(self):
        s = self.sessions()
        spelled = str(self.agent_dir).replace("\\", "/") + "/"
        if PLATFORM == "windows":
            spelled = spelled.upper()
        stray = Session("stray", spelled, "p", pid=909)
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.fake.sessions.append(stray)
        s.sweep()
        self.assertFalse(stray.running)

    def test_a_child_of_an_old_nonce_is_ended(self):
        old = self.sessions("o" * 32)
        old.start_child("review", 600, "item-1")
        self.fake.appear(self.fake.sessions[-1])
        old.refresh()
        s = self.sessions()
        s.sweep()
        self.assertFalse(self.fake.sessions[0].running)

    def test_an_interactive_session_in_the_agent_folder_is_ended_by_its_process(self):
        stray = Session("", str(self.agent_dir), "", kind="interactive", pid=909)
        self.fake.sessions.append(stray)
        self.assertEqual(self.sessions().sweep(), [])
        self.assertFalse(stray.running)

    def test_one_that_will_not_end_is_a_reason(self):
        self.fake.sessions.append(Session("stray", str(self.agent_dir), "p", pid=909))
        self.fake.unstoppable = self.unkillable = True
        self.assertEqual(len(self.sessions().sweep()), 1)

    def test_an_unreadable_listing_is_a_reason_and_ends_nothing(self):
        self.fake.sessions.append(Session("stray", str(self.agent_dir), "p", pid=909))
        self.fake.listing_answer = Call(1, "", "x")
        self.assertEqual(len(self.sessions().sweep()), 1)
        self.assertTrue(self.fake.sessions[0].running)

    def test_a_session_starting_now_is_not_swept(self):
        s = self.sessions()
        s.start_main()        # listed, with no process yet
        self.assertEqual(s.sweep(), [])
        self.assertTrue(self.fake.sessions[0].running)


class ChildTests(SessionsCase):
    def test_a_child_has_its_own_prompt_and_token(self):
        s, main = self.started_main()
        child = s.start_child("closing", 900, "item-2")
        self.assertEqual(self.fake.sessions[-1].prompt, f"/vadgr resume --child {child.token}")
        self.assertNotEqual(child.token, main.token)
        self.assertEqual((child.kind, child.duration_s, child.item, child.nonce), ("closing", 900, "item-2", NONCE))
        self.assertEqual(self.token(), main.token)

    def test_a_child_is_never_the_main_session(self):
        s, main = self.started_main()
        child = s.start_child("review", 600, "i")
        self.assertEqual(s.live_main().token, main.token)
        self.assertFalse(s.may_act(child.token))

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(ValueError):
            self.sessions().start_child("main", 1, "i")

    def test_a_main_restart_leaves_the_children(self):
        s, _ = self.started_main()
        s.start_child("review", 600, "i")
        self.fake.appear(self.fake.sessions[-1])
        s.refresh()
        s.start_main()
        self.assertEqual([x.running for x in self.fake.sessions], [False, True, True])


class MayActTests(SessionsCase):
    def test_may_act(self):
        s = self.sessions()
        e = s.start_main()
        self.assertFalse(s.may_act(e.token))           # its process is not recorded yet
        self.fake.appear(self.fake.sessions[0])
        s.refresh()
        self.assertTrue(s.may_act(e.token))
        self.assertFalse(s.may_act("x" * 32))
        self.assertFalse(s.may_act(""))
        s.start_main()
        self.assertFalse(s.may_act(e.token))


class BookTests(SessionsCase):
    def test_a_kill_between_the_entry_and_the_start(self):
        s = self.sessions()
        with mock.patch.object(s.cli, "start", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                s.start_main()
        again = self.sessions("m" * 32)
        self.assertIsInstance(again.start_main(), Entry)
        self.assertEqual(len(self.fake.sessions), 1)

    def test_entries_of_older_boots_are_dropped(self):
        for boot in ("boot-1", "boot-2", "boot-3"):
            self.boot = boot
            for x in self.fake.sessions:
                x.running = False
            self.sessions().start_main()
        self.assertEqual(sorted({x["boot"] for x in self.book()["entries"]}), ["boot-2", "boot-3"])

    def test_an_unreadable_book_starts_nothing_blindly(self):
        # With no book, a running session can only be told by the listing.
        (self.home / "session.json").write_text("{", encoding="utf-8")
        self.fake.sessions.append(Session("old", str(self.agent_dir), "p", pid=909))
        self.assertIsInstance(self.sessions().start_main(), Entry)
        self.assertFalse(self.fake.sessions[0].running)

    def test_a_read_that_meets_a_write_is_tried_again(self):
        # On Windows a read can meet the replace of a write: one sharing
        # violation must not lose the live main session.
        s, main = self.started_main()
        real, failed = Path.read_text, []

        def once(path, *args, **kwargs):
            if path.name == "session.json" and not failed:
                failed.append(path)
                raise PermissionError(13, "The process cannot access the file")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", once):
            self.assertEqual(self.sessions().live_main(), main)
        self.assertEqual(len(failed), 1)

    def test_what_counts_as_an_unreadable_book(self):
        s = self.sessions()
        self.assertFalse(s.unreadable())                       # none yet
        s, main = self.started_main()
        self.assertFalse(s.unreadable())
        good = self.book()
        for broken in ("{", json.dumps({"schema": 1}), json.dumps({"entries": [{"role": "main"}]}),
                       json.dumps({"entries": [5]})):
            (self.home / "session.json").write_text(broken, encoding="utf-8")
            self.assertTrue(s.unreadable(), broken)
        (self.home / "session.json").write_text(json.dumps(good), encoding="utf-8")
        self.assertFalse(s.unreadable())

    def test_a_field_this_copy_does_not_know_is_read_not_dropped(self):
        # A rollback to an older copy reads the book of a newer one.
        s, main = self.started_main()
        book = self.book()
        book["entries"][0]["later"] = "a field of a newer copy"
        (self.home / "session.json").write_text(json.dumps(book), encoding="utf-8")
        self.assertEqual([e.token for e in self.sessions().mains()], [main.token])

    def test_ended_children_leave_the_book(self):
        s, _ = self.started_main()
        s.start_child("review", 600, "i")
        self.fake.appear(self.fake.sessions[-1])
        s.refresh()
        self.fake.sessions[-1].running = False
        s.refresh()
        s.prune()
        self.assertEqual([x["role"] for x in self.book()["entries"]], ["main"])


class FakeTests(unittest.TestCase):
    def test_the_fake_is_the_measured_tool(self):
        fake = FakeAgent()
        out = fake(["claude", "--bg", "--permission-mode", "x", "prompt"], 1, "/agent")
        self.assertRegex(out.out, r"^backgrounded . [0-9a-f]{8}\n")
        row = json.loads(fake(["claude", "agents", "--json"], 1).out)[0]
        self.assertEqual(sorted(row), ["cwd", "id", "kind", "name", "sessionId", "startedAt", "state"])
        fake.appear(fake.sessions[0])
        row = json.loads(fake(["claude", "agents", "--json"], 1).out)[0]
        self.assertEqual(sorted(row), ["cwd", "id", "kind", "name", "pid", "sessionId", "startedAt", "state", "status"])
        self.assertEqual(fake(["claude", "stop", fake.sessions[0].id], 1).code, 0)
        self.assertEqual(json.loads(fake(["claude", "agents", "--json"], 1).out), [])
        self.assertNotIn("pid", json.loads(fake(["claude", "agents", "--json", "--all"], 1).out)[0])
        self.assertEqual(fake(["claude", "stop", fake.sessions[0].id], 1).code, 0)
        self.assertEqual(fake(["claude", "stop", "00000000"], 1).code, 1)


class AdoptTests(SessionsCase):
    def started_without_an_id(self, appears=True):
        self.fake.start_answer, self.fake.started_without_answer = Call(None, "", "timed out"), True
        real = self.fake._start

        def start(args, cwd):
            got = real(args, cwd)
            if appears:
                self.fake.appear(self.fake.sessions[-1])
            return got
        with mock.patch.object(self.fake, "_start", start):
            return self.sessions().start_main()

    def test_a_start_that_timed_out_keeps_its_session(self):
        e = self.started_without_an_id()
        first = self.fake.sessions[0]
        self.assertIsInstance(e, Entry, e)
        self.assertEqual(e.id, first.id)
        self.assertEqual(self.sessions().sweep(), [])
        self.assertTrue(first.running)

    def test_with_no_process_listed_it_is_as_before(self):
        self.assertIsInstance(self.started_without_an_id(appears=False), str)

    def test_a_process_listed_later_is_kept_by_the_next_sweep(self):
        self.fake.start_answer, self.fake.started_without_answer = Call(None, "", "timed out"), True
        self.assertIsInstance(self.sessions().start_child("review", 600, "item-1"), str)
        child = self.fake.sessions[0]
        self.fake.appear(child)
        self.fake.start_answer = None
        self.assertEqual(self.sessions().sweep(), [])
        self.assertTrue(child.running)

    def test_with_a_table_that_cannot_be_read_it_is_as_before(self):
        self.fake.table_unreadable = True
        self.assertIsInstance(self.started_without_an_id(), str)

    def test_a_stray_row_with_no_token_is_still_ended(self):
        e = self.started_without_an_id()
        self.assertIsInstance(e, Entry, e)
        stray = Session("stray", str(self.agent_dir), "another prompt", pid=91)
        self.fake.sessions.append(stray)
        self.sessions().sweep()
        self.assertFalse(stray.running)
        self.assertTrue(self.fake.sessions[0].running)


class TidyTests(SessionsCase):
    def left(self):
        """A main session and a review that both ended, and what they left in the home."""
        s, main = self.started_main()
        child = s.start_child("review", 600, "item-1")
        self.fake.appear(self.fake.sessions[-1])
        self.fake.kill(self.fake.sessions[-1].pid)
        s.close(child)
        state, stray = State(self.home), "c" * 32
        for folder in ("exits", "ticks", "child-outcomes", "child-findings"):
            for token in (main.token, child.token, stray):
                state.write(f"{folder}/{token}", {"schema": 1})
        state.write(f"child-answers/{'d' * 32}", {"schema": 1, "state": "started", "token": child.token})
        state.write_text("exits/not-a-token", "kept")
        return main, child, stray, state

    def there(self, state, folder):
        return sorted(p.name for p in state.path(folder).iterdir())

    def test_a_main_start_takes_away_what_ended_sessions_left(self):
        main, child, stray, state = self.left()
        self.assertIsInstance(self.sessions().start_main(), Entry)
        self.assertNotIn(child.token, [e.token for e in self.sessions()._entries()])
        self.assertEqual(self.there(state, "exits"), sorted([main.token, "not-a-token"]))
        for folder in ("ticks", "child-outcomes", "child-findings"):
            self.assertEqual(self.there(state, folder), [main.token], folder)
        self.assertEqual(self.there(state, "child-answers"), [])

    def test_a_start_the_earlier_main_refused_takes_nothing_away(self):
        main, child, stray, state = self.left()
        self.fake.unstoppable, self.unkillable = True, True
        self.assertIsInstance(self.sessions().start_main(), str)
        self.assertEqual(self.there(state, "exits"), sorted([main.token, child.token, stray, "not-a-token"]))
        self.assertEqual(self.there(state, "child-answers"), ["d" * 32])


if __name__ == "__main__":
    unittest.main()
