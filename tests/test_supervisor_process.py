import contextlib
import io
import json
import shutil
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.control_support import ControlCase
from tests.fake_agent import FakeAgent
from tests.fake_github import SETTINGS as OWNERS
from tests.support import full_constants, git
from tests.test_supervisor_hosted import Api as HostedApi

from commands import auto_implement, host, launch, resume
from commands.machine_lock import host_platform
from commands.probes import Call, Probe
from commands.view import LedgerView
from effects.authority import ESCALATION
from effects.kinds import key
from effects.runner import Result
from ledger.clone import SETTINGS
from ledger.records import Lease
from ledger.store import Ledger
from supervisor import children, worktrees
from supervisor.recovery import FLAG
from supervisor import facts as F
from supervisor import machine as M
from supervisor import pairs
from supervisor import process as P
from supervisor import ticks
from supervisor.cycle import Cycle
from supervisor.hosted import FILES
from supervisor.loop import Supervisor, holder_alive
from supervisor.preflight import Inputs
from supervisor.exits import ExitRecord
from supervisor.starts import Ending, Starts
from supervisor.config import read_config
from supervisor.scan import Scanner
from supervisor.snapshot import Worktree
from supervisor.state import State

HOST = "vadgr-win-01"
PLATFORM = host_platform()


class HostCase(ControlCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        self.mine = Ledger(self.home / "ledger", HOST, self.remote_url, lock_path=self.home / "ledger.lock")
        self.mine.create_or_join(Lease(HOST, 1, 0, 900))
        self.enable()
        self.store = self.tmp / "store.git"
        git(self.tmp, "init", "--bare", "-q", str(self.store))
        P.write_config(self.home, P.Config(self.remote_url, "control", [], store_url=self.store.as_uri()))

    def enable(self, yes=True):
        path = self.home / "enabled"
        path.write_text("{}") if yes else path.unlink(missing_ok=True)

    def stops(self):
        return [(r.body["stop"], r.body["state"]) for r in self.mine.records(HOST) if r.kind == "stop"]


class ConfigTests(HostCase):
    def test_round_trip(self):
        config = P.Config("u", "control", [P.Clone("repos/x", "o", "up"), P.Clone("skill", "o", None)], "ORG/docs", "s")
        P.write_config(self.home, config)
        self.assertEqual(P.read_config(self.home), config)

    def test_an_unreadable_one_is_none(self):
        for text in ("", "{", "[]", "{}", '{"schema": 2, "ledger_url": "u", "control_branch": "c", "clones": []}',
                     '{"schema": 1, "ledger_url": 5, "control_branch": "c", "clones": []}',
                     '{"schema": 1, "ledger_url": "u", "control_branch": "c", "clones": [{"path": "x"}], "store_url": "", "home_repo": ""}',
                     '{"schema": 1, "ledger_url": "u", "control_branch": "c", "clones": {}, "store_url": "", "home_repo": ""}',
                     '{"schema": 1, "ledger_url": "u", "control_branch": "c", "clones": [], "store_url": "", "home_repo": 5}',
                     '{"schema": 1, "ledger_url": "u", "control_branch": "c", "clones": []}'):
            State(self.home).write_text("config", text)
            self.assertIsNone(P.read_config(self.home), text)

    def test_a_clone_stays_under_the_home(self):
        for path in ("../x", "/x", "C:x", "C:/x", "a/../../x", ""):
            State(self.home).write("config", {"schema": 1, "ledger_url": "u", "control_branch": "c",
                                              "store_url": "", "home_repo": "", "clones": [{"path": path, "origin": "o", "upstream": None}]})
            self.assertIsNone(P.read_config(self.home), path)


class RecloneTests(HostCase):
    def test_the_ledger(self):
        (self.home / "ledger").rename(self.tmp / "gone")
        self.assertIsNone(P.reclone(self.home, HOST, P.read_config(self.home))(self.home / "ledger"))
        self.assertEqual(self.mine.lease().holder, HOST)

    def test_a_listed_repository_with_its_settings(self):
        config = P.Config(self.remote_url, "control", [P.Clone("repos/x", self.remote_url, "https://up.invalid/x")])
        path = self.home / "repos" / "x"
        self.assertIsNone(P.reclone(self.home, HOST, config)(path))
        self.assertEqual(git(path, "remote", "get-url", "upstream").stdout.strip(), "https://up.invalid/x")
        for key, value in SETTINGS.items():
            self.assertEqual(git(path, "config", key).stdout.strip(), value)

    def test_the_salvage_reads_the_newest_copy_that_is_a_clone(self):
        from ledger.store import Ledger
        led = Ledger(self.home / "ledger", HOST, self.remote_url)
        waiting = led.append("event", {"n": 1})
        (self.home / "ledger").rename(self.home / "ledger.damaged-20261215T000000000000Z")
        (self.home / "ledger.damaged-20261215T000001000000Z" / "hosts").mkdir(parents=True)   # no .git
        self.assertIsNone(P.reclone(self.home, HOST, P.read_config(self.home))(self.home / "ledger"))
        self.assertIn(waiting.id, [r.id for r in Ledger(self.home / "ledger", HOST, self.remote_url).records(HOST)])

    def test_the_salvage_reads_the_newest_of_two_copies(self):
        from ledger.store import Ledger
        older = Ledger(self.home / "ledger", HOST, self.remote_url).append("event", {"n": 1})
        (self.home / "ledger").rename(self.home / "ledger.damaged-20261215T000000000000Z")
        newer = Ledger(self.home / "ledger", HOST, self.remote_url)
        newer.create_or_join(None)
        newer = newer.append("event", {"n": 2})
        (self.home / "ledger").rename(self.home / "ledger.damaged-20261215T000001000000Z")
        self.assertIsNone(P.reclone(self.home, HOST, P.read_config(self.home))(self.home / "ledger"))
        ids = [r.id for r in Ledger(self.home / "ledger", HOST, self.remote_url).records(HOST)]
        self.assertIn(newer.id, ids)
        self.assertNotIn(older.id, ids)

    def test_what_is_not_listed_is_refused(self):
        self.assertIsNotNone(P.reclone(self.home, HOST, P.read_config(self.home))(self.home / "other"))

    def test_an_unreachable_remote_is_a_reason_and_leaves_no_clone(self):
        # A `git init` that stayed would pass `git fsck`, and the next start would take it as sound.
        self.remote.rename(self.tmp / "away.git")
        (self.home / "ledger").rename(self.tmp / "gone")
        self.assertIsNotNone(P.reclone(self.home, HOST, P.read_config(self.home))(self.home / "ledger"))
        self.assertFalse((self.home / "ledger").exists())

    def test_a_new_clone_takes_back_what_the_newest_copy_did_not_push(self):
        from ledger.store import Ledger
        led = Ledger(self.home / "ledger", HOST, self.remote_url)
        waiting = led.append("event", {"n": 1})
        (self.home / "ledger").rename(self.home / "ledger.damaged-20261215T000000000000Z")
        self.assertIsNone(P.reclone(self.home, HOST, P.read_config(self.home))(self.home / "ledger"))
        self.assertIn(waiting.id, [r.id for r in Ledger(self.home / "ledger", HOST, self.remote_url).records(HOST)])


class FactsTests(HostCase):
    def inputs(self, run=None) -> Inputs:
        return F.inputs(self.home, HOST, "control", run=run or (lambda a, t: Call(None, "", "no")))

    def test_the_owners_stop_is_read_from_this_hosts_own_clone(self):
        self.remote.rename(self.tmp / "away.git")
        self.mine.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": ""})
        self.assertEqual([r.kind for r in self.inputs().records(HOST)], ["stop"])

    def test_enabled_and_halt(self):
        i = self.inputs()
        i.refresh()
        self.assertTrue(i.enabled())
        self.assertIsNone(i.halted())
        self.assertEqual(len(i.host_map()["hosts"]), 4)
        self.enable(False)
        self.owner_writes("HALT", "", "stop all")
        i.refresh()
        self.assertFalse(i.enabled())
        self.assertEqual(i.halted().why, "stop all")

    def test_the_quota(self):
        answer = json.dumps({"resources": {"core": {"remaining": 5, "reset": 9}}})
        self.assertEqual(self.inputs(lambda a, t: Call(0, answer, "")).quota(), (5, 9))

    def test_a_missing_clone_is_an_error_and_not_an_empty_answer(self):
        (self.home / "ledger").rename(self.tmp / "gone")
        i = self.inputs()
        for read in (i.refresh, i.host_map, i.halted, lambda: i.records(HOST)):
            with self.assertRaises(Exception):
                read()


class GitRunningTests(unittest.TestCase):
    def test_this_machine(self):
        p = subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             cwd=Path(__file__).parent)
        try:
            deadline = time.monotonic() + 10
            while M.git_running(PLATFORM) is not True and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(M.git_running(PLATFORM))
        finally:
            p.stdin.close()
            p.wait()
            p.stdout.close()

    def test_an_unreadable_table_is_none(self):
        bad = lambda a, t: Call(1, "", "no")
        for platform in ("windows", "macos"):
            self.assertIsNone(M.git_running(platform, run=bad))
            self.assertIsNone(M.git_running(platform, run=lambda a, t: Call(None, "", "late")))

    def test_the_answers(self):
        self.assertTrue(M.git_running("windows", run=lambda a, t: Call(0, '"git.exe","5","Console","1","9 K"\n', "")))
        self.assertFalse(M.git_running("windows", run=lambda a, t: Call(0, "INFORMACION: no hay tareas\n", "")))
        self.assertTrue(M.git_running("macos", run=lambda a, t: Call(0, "bash\ngit\n", "")))
        self.assertFalse(M.git_running("macos", run=lambda a, t: Call(0, "bash\ngitk\n", "")))


class RunTests(HostCase):
    """The process in this process, with the measured agent and one quick cycle."""

    handover = None

    def run_it(self, until, detail=lambda: "", **patches) -> int:
        """`detail` adds what the test knows to the message of a failure."""
        fake, stop = FakeAgent(), threading.Event()
        self.fake = fake

        def run(args, timeout_s, cwd=None, alone=False):
            if args[0] == "claude":
                return fake(args, timeout_s, cwd)
            return Call(0, json.dumps({"resources": {"core": {"remaining": 5, "reset": 9}}}), "")

        out = io.StringIO()
        code: list[int] = []
        raised: list[str] = []
        told: list[tuple[float, str, str]] = []
        tell_as_before = Cycle._tell

        def tell(cycle, condition, why, grace_s=None):
            said = (condition, str(why)[:200])
            if why and said not in {t[1:] for t in told}:      # a chore's failure, which the cycle keeps to itself
                told.append((round(time.monotonic() - started, 1), *said))
            return tell_as_before(cycle, condition, why, grace_s)

        def go():
            try:
                code.append(P.run(self.home, stop=stop, run=run, model=lambda: Probe("pass", ""),
                                  agent=lambda: Probe("pass", ""), handover=self.handover))
            except BaseException as exc:        # said in the failure, then raised as before
                raised.append(repr(exc)[:500])
                raise

        started = time.monotonic()
        with contextlib.redirect_stdout(out), mock.patch.object(M, "git_running", lambda platform: False), \
                mock.patch("supervisor.sessions.holders", lambda text, platform: fake.holders(text)), \
                mock.patch.object(Cycle, "_tell", tell):
            thread = threading.Thread(target=go)
            thread.start()
            deadline = started + 60
            phases: list[tuple[float, str | None, str]] = []
            try:
                # The condition is read once a round, and the reading that held is the one kept.
                seen = False
                while time.monotonic() < deadline and thread.is_alive():
                    seen = until()
                    if seen:
                        break
                    alive = State(self.home).read("alive") or {}
                    phase = (alive.get("phase"), str(alive.get("reason") or "")[:200])
                    if not phases or phases[-1][1:] != phase:
                        phases.append((round(time.monotonic() - started, 1), *phase))
                    time.sleep(0.1)
                if not seen:
                    seen = until()                  # what the process left when it ended
                waited, ended, code_then = time.monotonic() - started, not thread.is_alive(), list(code)
            finally:
                stop.set()
                thread.join(60)
        if thread.is_alive() or not seen:
            try:
                more = detail()
            except Exception as exc:           # what the test adds never hides the failure
                more = repr(exc)
            self.fail(f"after {waited:.1f} s, the process had ended: {ended}, with the code {code_then}; it raised "
                      f"{raised}; the phases {phases[-20:]}; the chores said {told[-20:]}; {more}; "
                      f"its output ends:\n{out.getvalue()[-2000:]}")
        self.out = out.getvalue()
        return code[0]

    def phase(self):
        return (State(self.home).read("alive") or {}).get("phase")

    def test_the_beats_go_to_the_snapshot_store_and_never_to_the_ledgers_repository(self):
        # A beat every 2 minutes per host would take most of the push rate of
        # the repository that holds the ledger.
        ref = f"refs/vadgr/heartbeat/{HOST}"

        def beaten():
            return bool(git(self.tmp, "ls-remote", self.store.as_uri(), ref).stdout)

        self.assertEqual(self.run_it(beaten), 0)
        self.assertEqual(git(self.tmp, "ls-remote", self.remote_url, "refs/vadgr/*").stdout, "")

    def test_it_holds_the_lock_recovers_beats_and_starts_one_session(self):
        seen = {}

        def up():
            if self.phase() != "running":
                return False
            seen["holder"] = holder_alive(self.home, PLATFORM)
            seen["second"] = Supervisor(self.home, PLATFORM).start()
            beat = git(self.tmp, "ls-remote", self.store.as_uri(), f"refs/vadgr/heartbeat/{HOST}").stdout
            return bool(beat)

        self.assertEqual(self.run_it(up), 0)
        self.assertEqual((seen, len(self.fake.sessions)), ({"holder": True, "second": False}, 1))
        self.assertIsNotNone(State(self.home).read_text("boot"))
        again = Supervisor(self.home, PLATFORM)
        self.assertTrue(again.start())          # the lock is free again
        again.close()

    def test_it_stays_up_under_halt_and_starts_nothing(self):
        self.owner_writes("HALT", "", "stop all")
        self.assertEqual(self.run_it(lambda: self.phase() == "waiting"), 0)
        self.assertEqual(self.fake.sessions, [])
        self.assertIn("HALT", State(self.home).read("alive")["reason"])

    def test_not_enabled_is_said_in_the_ledger(self):
        self.enable(False)
        self.assertEqual(self.run_it(lambda: self.stops() != []), 0)
        self.assertEqual(self.stops(), [("not-enabled", "set")])

    def test_a_damaged_ledger_is_cloned_again_before_anything_starts(self):
        for pack in (self.home / "ledger" / ".git").rglob("objects/*/*"):
            pack.chmod(0o644)
            pack.write_bytes(b"torn")
        self.assertEqual(self.run_it(lambda: self.phase() == "running"), 0)
        self.assertEqual(len(list(self.home.glob("ledger.damaged-*"))), 1)

    def test_a_child_that_the_main_session_asks_for_is_started(self):
        def asked_and_started():
            token = State(self.home).read_text("main-token")
            if self.phase() == "running" and not self.rid:
                self.rid = children.request(self.home, State(self.home).read_text("nonce"), token, "review", "i", 60, "b")
            return bool(self.rid) and children.answer(self.home, self.rid) is not None

        self.rid = ""
        defaults = {**full_constants(), "supervisor_cycle_s": 1}
        with mock.patch("commands.view.LedgerView.constants", lambda view: defaults):
            self.run_it(asked_and_started)
        self.assertEqual(children.answer(self.home, self.rid)["state"], "started")
    def test_new_constants_take_effect_in_the_one_cycle_while_it_runs(self):
        # A new cycle would forget its backoff and what it has told.
        built, backoffs, real = [], [], P.Cycle

        def cycle(parts):
            built.append(real(parts))
            backoffs.append(parts.backoff)
            return built[-1]

        answers = iter([{**full_constants(), "supervisor_cycle_s": 1}] * 2)      # for the ledger, and for the rest
        after = {**full_constants(), "supervisor_cycle_s": 1, "failed_start_limit": 9, "backoff_initial_s": 7, "backoff_max_s": 70}
        with mock.patch("commands.view.LedgerView.constants", lambda view: next(answers, after)), \
                mock.patch.object(P, "Cycle", cycle):
            self.run_it(lambda: any(c.parts.failed_limit == 9 for c in built) and self.phase() == "running")
        self.assertEqual(len(built), 1)
        self.assertEqual(built[0].parts.failed_limit, 9)
        self.assertIs(built[0].parts.backoff, backoffs[0])
        self.assertEqual((backoffs[0].first_s, backoffs[0].last_s), (7, 70))

    def test_what_the_owner_writes_is_read_at_every_cycle(self):
        constants = {**full_constants(), "supervisor_cycle_s": 1}
        self.owner_writes("constants.json", json.dumps(constants), "one second")
        built, real, written = [], P.Cycle, []

        def cycle(parts):
            built.append(real(parts))
            return built[-1]

        def seen():
            if self.phase() == "running" and not written:
                written.append(1)
                self.owner_writes("constants.json", json.dumps({**constants, "failed_start_limit": 9}), "nine")
            return any(c.parts.failed_limit == 9 for c in built)

        with mock.patch.object(P, "Cycle", cycle):
            self.run_it(seen)
        self.assertEqual(len(self.fake.sessions), 1)      # with the same session all the time

    def test_what_goes_wrong_is_told_and_ends_and_an_end_of_a_session_is_a_record(self):
        constants = {**full_constants(), "supervisor_cycle_s": 1, "heartbeat_period_s": 1, "stale_limit_s": 2}
        self.owner_writes("constants.json", json.dumps(constants), "one second")
        self.owner_writes("authority/ceiling.json", "{", "torn")
        self.mine.append("escalation", {"condition": "of-another-skill", "why": "w", "state": "set"})
        self.mine.push()
        done = []

        def rows(kind):
            return [r.body for r in self.remote_kinds() if r.kind == kind]

        def states(condition):
            return [b["state"] for b in rows("escalation") if b["condition"] == condition]

        def seen():
            if self.fake.sessions and not done:
                self.fake.sessions[0].running, self.fake.sessions[0].state = False, "failed"
                done.append(1)
            if states("control") == ["set"] and len(done) == 1:
                self.owner_writes("authority/ceiling.json", None, "gone")
                done.append(2)
            return bool(rows("session-end")) and states("control") == states("of-another-skill") == ["set", "cleared"]

        self.run_it(seen, lambda: f"{rows('escalation')} {rows('session-end')}")
        self.assertIn("authority/ceiling.json", next(b["why"] for b in rows("escalation") if b["condition"] == "control"))
        self.assertNotEqual(rows("session-end")[0]["kind"], "planned")

    def test_a_machine_that_waits_for_a_login_is_told_until_the_owner_accepts_it(self):
        constants = {**full_constants(), "supervisor_cycle_s": 1, "heartbeat_period_s": 1, "stale_limit_s": 2, "reprobe_interval_s": 1}
        self.owner_writes("constants.json", json.dumps(constants), "one second")
        self.owner_writes("authority/settings.json", json.dumps(OWNERS), "settings")
        looked, accepted = [], []

        def needs(run, platform, login_by_hand):
            looked.append(login_by_hand)
            return [] if login_by_hand else [mock.Mock(why="logon: it waits for a person")]

        def rows():
            return [(b["state"], b["why"]) for b in (r.body for r in self.remote_kinds() if r.kind == "escalation") if b["condition"] == "awake"]

        def seen():
            if len(rows()) == 1 and not accepted:
                accepted.append(1)
                self.owner_writes("authority/settings.json", json.dumps({**OWNERS, "login_by_hand": [HOST]}), "by hand")
            return len(rows()) == 2 if PLATFORM != "wsl" else self.phase() == "running"

        with mock.patch.object(P.awake, "needs", needs):
            self.run_it(seen, lambda: f"{rows()} {looked}")
        self.assertEqual(rows(), [("set", "logon: it waits for a person"), ("cleared", "")] if PLATFORM != "wsl" else [])

    def read_plan(self, conducts):
        asked = []
        # The records of the control branch have no settings here, and the other dates are read all the same.
        with mock.patch.object(P.expiry, "read", lambda api, run, *more: asked.append(more) or []), \
                mock.patch.object(P.Lead, "holds", lambda lead: conducts):
            self.run_it(lambda: bool(asked))
        return asked[0]

    def test_the_conductor_reads_the_renewal_of_the_plan(self):
        self.assertEqual(self.read_plan(True), (P.expiry.Expiry("plan period", "unknown", None),))

    def test_no_other_host_reads_it(self):
        self.assertEqual(self.read_plan(False), ())

    def test_new_constants_reach_everything_that_was_built_with_the_old_ones(self):
        made, views, names = {}, [], ("Snapshots", "Renewal", "HolderClock", "LeaseObserver", "Children", "Stuck", "Handover", "Heartbeat", "Watch", "Fleet", "Wake", "Relay", "Expiring", "Every", "ledger_of", "LedgerView", "Sweep", "Teller")
        swept = []

        def keep(name, real):
            def make(*a, **kw):
                made[name] = real(*a, **kw)
                if name == "LedgerView":
                    views.append(made[name])
                return made[name]
            return make

        want = {"wip_snapshot_interval_s": 11, "lease_renewal_interval_s": 12, "stuck_threshold_s": 13, "holder_safety_window_s": 14,
                "observer_takeover_window_s": 15, "stuck_grace_s": 16, "supervisor_hang_limit_s": 17, "heartbeat_period_s": 18,
                "longest_declared_duration_s": 19, "supervisor_restart_past_stuck_s": 20, "supervisor_restart_past_declared_s": 21,
                "stale_limit_s": 1190, "ledger_push_retry_s": 22, "supervisor_call_timeout_s": 23, "reprobe_interval_s": 24}
        answers = iter([{**full_constants(), "supervisor_cycle_s": 1}] * 2)      # for the ledger, and for the rest
        after = {**full_constants(), "supervisor_cycle_s": 1, **want}
        patches = [mock.patch.object(P, name, keep(name, getattr(P, name))) for name in names]
        patches.append(mock.patch("commands.view.LedgerView.constants", lambda view: next(answers, after)))
        patches.append(mock.patch("fleet.sweep.Sweep.step", lambda sweep: swept.append(sweep._store)))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            self.run_it(lambda: "Stuck" in made and made["Stuck"].stuck_s == 13)
        got = {"wip_snapshot_interval_s": made["Snapshots"].interval_s, "lease_renewal_interval_s": made["Renewal"].interval_s,
               "stuck_threshold_s": made["Renewal"].stuck_s, "holder_safety_window_s": made["HolderClock"].window,
               "observer_takeover_window_s": made["LeaseObserver"].window, "stuck_grace_s": made["Children"].grace_s,
               "supervisor_hang_limit_s": made["Handover"].hang_s, "heartbeat_period_s": made["Heartbeat"].period_s,
               "longest_declared_duration_s": made["Children"].longest_s,
               "supervisor_restart_past_stuck_s": made["Stuck"].past_stuck_s, "stale_limit_s": made["Watch"].stale_s,
               "supervisor_restart_past_declared_s": made["Stuck"].past_declared_s,
               "ledger_push_retry_s": made["ledger_of"].retry_window_s, "supervisor_call_timeout_s": made["ledger_of"].call_timeout_s,
               "reprobe_interval_s": made["Expiring"].interval_s}
        self.assertEqual(got, want)
        self.assertEqual(made["Every"].interval_s, 24)
        self.assertEqual((made["Sweep"].interval_s, set(swept)), (12, {read_config(self.home).store_url}))
        self.assertEqual(made["Teller"].hidden("ghp_" + "A1" * 18), "<credential>")
        self.assertEqual([made[name].interval_s for name in ("Fleet", "Wake", "Relay")], [12] * 3)
        # The one that reads the constants keeps its own, or a value that is too small would stay for ever.
        self.assertEqual([v.call_timeout_s for v in views], [120, 23])

    def test_a_shorter_period_is_not_waited_for(self):
        before = {**full_constants(), "supervisor_cycle_s": 1, "heartbeat_period_s": 3600}
        seen, calm = set(), []

        def constants(view):
            # The timer is already in its long wait when the owner's constants arrive.
            return {**before, "heartbeat_period_s": 1} if calm and time.monotonic() - calm[0] > 4 else before

        def beats():
            line = git(self.tmp, "ls-remote", self.store.as_uri(), f"refs/vadgr/heartbeat/{HOST}").stdout
            if self.phase() == "running":           # a change of the phase beats by itself
                calm.append(time.monotonic())
                if time.monotonic() - calm[0] > 3:
                    seen.update(line.split()[:1])
            return len(seen) >= 4
        with mock.patch("commands.view.LedgerView.constants", constants):
            self.run_it(beats)
        self.assertGreaterEqual(len(seen), 4)

    def test_a_stop_of_this_host_ends_its_session_and_its_role(self):
        stopped, leads, ends, real, children = [], [], [], P.Lead, P.Children

        def made(*a, **kw):
            leads.append(kw["out"])
            return real(*a, **kw)

        def kids(*a, **kw):
            ends.append(kw["stopped"])
            return children(*a, **kw)

        def ended():
            if not stopped:
                if self.phase() == "running":
                    stopped.append(leads[0]())
                    # Not a budget stop: nothing is spent here, so the chore of the spending clears one.
                    self.mine.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": "by the owner"})
                return False
            return self.phase() == "waiting" and not any(s.running for s in self.fake.sessions)
        with mock.patch("commands.view.LedgerView.constants", lambda view: {**full_constants(), "supervisor_cycle_s": 1}), \
                mock.patch.object(P, "Lead", made), mock.patch.object(P, "Children", kids):
            self.run_it(ended)
        self.assertEqual((stopped, leads[0](), ends[0]()), ([False], True, "by the owner"))
        self.assertEqual([r for r in self.mine.records(HOST) if r.kind == "session-end"], [])

    def test_halt_ends_the_session_and_keeps_the_role(self):
        halted, leads, real = [], [], P.Lead

        def made(*a, **kw):
            leads.append(kw["out"])
            return real(*a, **kw)

        def ended():
            if not halted:
                if self.phase() == "running":
                    self.owner_writes("HALT", "", "stop all")
                    halted.append(1)
                return False
            return self.phase() == "waiting" and not any(s.running for s in self.fake.sessions)
        with mock.patch("commands.view.LedgerView.constants", lambda view: {**full_constants(), "supervisor_cycle_s": 1}), \
                mock.patch.object(P, "Lead", made):
            self.run_it(ended)
        self.assertFalse(leads[0]())

    def test_what_it_began_and_cannot_finish_is_told(self):
        old = {"key": "k", "kind": "push-branch", "fields": {}, "reason": "", "claim": {}}
        with mock.patch("verify.records._utc_now", lambda: "2026-11-01T00:00:00Z"):
            self.mine.append("intent", old)
        self.mine.append("handover-failed", {"from": "a" * 40, "to": "b" * 40, "why": "no acknowledge"})
        worktrees.Registry(self.home).add(worktrees.Worktree(self.home / "worktrees" / "w", "ORG/x", "item-1", "fix", 1))
        State(self.home).write(FLAG, {"schema": 1, "worktrees": [w.key for w in worktrees.Registry(self.home).read()]})
        self.store.rename(self.tmp / "away.git")
        hands, real = [], P.Hand

        def made(*a, **kw):
            hands.append(real(*a, **kw))
            return hands[-1]

        def told():
            return {r.body.get("condition") for r in self.mine.records(HOST) if r.kind == "escalation"}
        wanted = {"effects", "handover-failed", "resumes", "heartbeat"}
        with mock.patch("commands.view.LedgerView.constants", lambda view: {**full_constants(), "supervisor_cycle_s": 1, "stale_limit_s": 1}), \
                mock.patch.object(P, "Hand", made):
            self.run_it(lambda: wanted <= told(), lambda: str(told()))
        self.assertLessEqual(wanted, told())
        hands[0].raise_it("machine m2 is gone", "machine m2 is gone")
        self.assertIn("machine m2 is gone", told())

    def test_the_beat_says_the_ticks_the_copy_and_what_is_declared(self):
        import json
        from supervisor import ticks

        def said():
            token = State(self.home).read_text("main-token")
            if not token:
                return False
            if ticks.read(State(self.home), token).completed != 7:
                from supervisor.machine import boot_id
                import time
                ticks.write(State(self.home), ticks.Ticks(token, 7, boot_id(P.host_platform()) or "", time.monotonic(),
                                                          doing=ticks.Doing("own-build", "item-1", 5.0, time.monotonic() + 3600)))
            text = git(self.tmp, "--git-dir", str(self.store), "show", f"refs/vadgr/heartbeat/{HOST}:heartbeat.json").stdout
            got.update(json.loads(text) if text else {})
            return got.get("ticks") == 7
        got = {}
        with mock.patch("commands.view.LedgerView.constants", lambda view: {**full_constants(), "supervisor_cycle_s": 1, "heartbeat_period_s": 1}):
            self.run_it(said)
        self.assertEqual((got["doing"]["item"], got["outside"], bool(got["copy"])), ("item-1", False, True))
        self.assertTrue(3000 < got["doing"]["left_s"] <= 3600)

    def test_an_unreachable_remote_does_not_end_it(self):
        first = []

        def still_cycling():
            if self.phase() != "running":
                return False
            if not first:
                alive = State(self.home).read("alive")
                if alive is None:
                    return False                # being written now; the next round reads it
                try:
                    self.remote.rename(self.tmp / "away.git")
                except PermissionError:
                    return False                # git reads it now
                first.append(alive["mono"])
            alive = State(self.home).read("alive")
            return alive is not None and alive["mono"] > first[0] + 3

        defaults = {**full_constants(), "supervisor_cycle_s": 1}
        with mock.patch("commands.view.LedgerView.constants", lambda view: defaults):
            self.assertEqual(self.run_it(still_cycling), 0)

    def test_a_new_copy_acknowledges_and_waits_for_that_one_process(self):
        first, rid = Supervisor(self.home, PLATFORM), "ab" * 16
        self.assertTrue(first.start())
        State(self.home).write("exit-request", {"schema": 1, "id": rid, "commit": "c" * 40})
        self.handover, seen = (rid, M.Process.me(PLATFORM)), []

        def taken():
            if (State(self.home).read("handover-ack") or {}).get("id") == rid and not seen:
                seen.append(self.phase())           # nothing of it ran while the lock was held
                first.close()
            return bool(seen) and self.phase() == "running"

        self.assertEqual(self.run_it(taken), 0)
        self.assertEqual((seen, len(self.fake.sessions)), ([None], 1))
        for name in ("exit-request", "handover-ack"):
            self.assertFalse(State(self.home).path(name).exists(), name)

    def test_the_cycle_ends_when_its_handover_is_acknowledged(self):
        # Before its chores: the new copy runs them now.
        made, built, real_hand, real_cycle = [], [], P.Handover, P.Cycle

        def handover(*a, **kw):
            made.append(real_hand(*a, **kw))
            return made[-1]

        def cycle(parts):
            built.append(real_cycle(parts))
            return built[-1]

        with mock.patch.object(P, "Handover", handover), mock.patch.object(P, "Cycle", cycle):
            self.run_it(lambda: bool(built) and self.phase() == "running")
        (hand,), (one,) = made, built
        self.assertFalse(one.parts.gone())
        hand.gone = True
        self.assertTrue(one.parts.gone())

    def test_a_new_copy_takes_the_lock_from_no_other_process(self):
        first = Supervisor(self.home, PLATFORM)
        self.assertTrue(first.start())
        self.addCleanup(first.close)
        gone = M.Process(2 ** 22 + 1, "1", M.boot_id(PLATFORM))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(P.run(self.home, stop=threading.Event(), handover=("ab" * 16, gone)), 0)
        self.assertIn("already running", out.getvalue())

    def test_a_copy_that_cannot_run_acknowledges_nothing(self):
        State(self.home).write_text("pairs", "{")
        with self.assertRaises(ValueError):
            P.run(self.home, stop=threading.Event(), handover=("ab" * 16, M.Process.me(PLATFORM)))
        self.assertFalse(State(self.home).path("handover-ack").exists())

    def test_a_ledger_clone_that_breaks_in_this_boot_is_repaired_too(self):
        broken = []

        def healed():
            if self.phase() != "running":
                return False
            if not broken:
                try:
                    (self.home / "ledger").rename(self.home / "taken")
                    broken.append(1)
                except PermissionError:
                    pass                        # git reads it now
                return False
            return (self.home / "ledger" / "lease.json").exists()

        defaults = {**full_constants(), "supervisor_cycle_s": 1}
        with mock.patch("commands.view.LedgerView.constants", lambda view: defaults):
            self.assertEqual(self.run_it(healed), 0)

    def test_a_ledger_clone_with_no_refs_is_repaired_too(self):
        State(self.home).write_text("boot", M.boot_id(PLATFORM))
        shutil.rmtree(self.home / "ledger" / ".git" / "refs")
        (self.home / "ledger" / ".git" / "packed-refs").unlink(missing_ok=True)
        self.assertEqual(self.run_it(lambda: self.phase() == "running"), 0)
        self.assertEqual(len(list(self.home.glob("ledger.damaged-*"))), 1)
        # Its records cannot be read, which is told once and holds nothing.
        said = [r.body for r in self.mine.records(HOST) if r.kind == "escalation" and r.body["condition"] == "salvage"]
        self.assertEqual(len(said), 1, said)
        self.assertIn("cannot be read", said[0]["why"])

    def test_a_request_of_an_earlier_supervisor_is_deleted(self):
        State(self.home).write("exit-request", {"schema": 1, "id": "ab" * 16, "commit": "c" * 40})
        self.assertEqual(self.run_it(lambda: self.phase() == "running"), 0)
        self.assertFalse(State(self.home).path("exit-request").exists())

    def test_the_lease_is_renewed_by_the_ticks_of_the_session(self):
        def renewed():
            token = State(self.home).read_text("main-token")
            if self.phase() == "running" and token:
                ticks.write(State(self.home), ticks.Ticks(token, 1, M.boot_id(PLATFORM), time.monotonic()))
            return ((State(self.home).read("lease") or {}).get("holds") is True
                    and Starts(State(self.home), P.copy_hash()).proven)

        quick = {**full_constants(), "supervisor_cycle_s": 1, "lease_renewal_interval_s": 1}
        with mock.patch("commands.view.LedgerView.constants", lambda view: quick):
            self.assertEqual(self.run_it(renewed), 0)
        self.assertGreater(json.loads(git(self.remote, "show", "ledger:lease.json").stdout)["sequence"], 0)

    def test_a_condition_that_held_once_ends_the_wait(self):
        # A condition can read a file another thread is writing, and read it differently a moment
        # later; the wait ends on the reading that held, not on a second reading.
        readings = iter([True])
        self.assertEqual(self.run_it(lambda: next(readings, False)), 0)

    def test_a_marker_of_the_launcher_is_recorded_and_removed(self):
        from revival import launcher
        launcher.mark(self.home, "restored", "from a to b")
        marker = launcher.RevivalState(self.home).path(launcher.MARKER)
        # Absence by the path, since a read that meets the chore's rewrite of the marker gives nothing.
        self.assertEqual(self.run_it(lambda: not marker.exists() and self.phase() == "running",
                                     detail=lambda: f"the marker {launcher.read_marker(self.home)}"), 0)
        self.assertFalse(marker.exists())          # the process has stopped, and nothing writes it now
        self.assertEqual([r.body["text"] for r in self.mine.records(HOST) if r.kind == "launcher"], ["from a to b"])

    def test_a_pending_record_is_pushed_by_the_cycle(self):
        away = self.tmp / "away.git"
        self.remote.rename(away)
        self.mine.append("retry-requested", {"target": "x"})
        away.rename(self.remote)
        self.assertEqual(self.run_it(lambda: any(r.kind == "retry-requested" for r in self.remote_kinds())), 0)

    def remote_kinds(self):
        text = git(self.remote, "show", f"ledger:{self.mine.own_file().relative_to(self.mine.clone).as_posix()}",
                   check=False).stdout
        from ledger.records import parse_lines
        return parse_lines(text)

    def test_a_second_one_is_0_and_changes_nothing(self):
        first = Supervisor(self.home, PLATFORM)
        self.assertTrue(first.start())
        nonce = State(self.home).read_text("nonce")
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(P.run(self.home, stop=threading.Event()), 0)
        finally:
            first.close()
        self.assertIn("supervisor already running", out.getvalue())
        self.assertEqual(State(self.home).read_text("nonce"), nonce)

    def test_no_host_and_no_config(self):
        (self.home / "supervisor" / "config").unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(P.run(self.home, stop=threading.Event()), 7)
            (self.home / "host.json").unlink()
            self.assertEqual(P.run(self.home, stop=threading.Event()), 5)
        self.assertFalse((self.home / "loop.lock").exists())

    def test_a_host_that_cannot_be_named_is_1(self):
        with mock.patch.object(M.Process, "me", lambda platform: None), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(P.run(self.home, stop=threading.Event()), 1)

    def test_an_escalation_is_a_record_and_one_issue_a_day(self):
        calls = []

        class Runner:
            def perform(self, *a):
                calls.append(a)
                return Result(self.state, "why", "k")

        runner, day = Runner(), datetime.now(timezone.utc)
        runner.state = "done"
        write = P.Teller(self.mine, runner, "ORG/docs", lambda: day)
        write("sessions", "will not end")
        write("sessions", "another reason")
        self.assertEqual([r.body for r in self.mine.records(HOST) if r.kind == "escalation"],
                         [{"condition": "sessions", "why": "will not end"}, {"condition": "sessions", "why": "another reason"}])
        kind, fields, _, claim = calls[0]
        keys = [key(kind, call[1]) for call in calls]
        self.assertEqual(keys[0], keys[1])
        self.assertEqual((kind, fields["repo"], fields["label"], claim), ("issue", "ORG/docs", "vadgr-escalation", ESCALATION))
        self.assertIn(f"{day:%Y-%m-%d}", fields["body"])
        self.assertIn(HOST, fields["title"])
        self.assertIn("\n    will not end\n", fields["body"])
        self.assertEqual(fields["assignee"], "-")
        P.Teller(self.mine, runner, "ORG/docs", lambda: day, lambda: "owner-1")("sessions", "after a restart")
        self.assertEqual((calls[2][1]["assignee"], key(kind, calls[2][1])), ("owner-1", keys[0]))
        P.Teller(self.mine, runner, "ORG/docs", lambda: day + timedelta(days=1))("sessions", "x" * 3000)
        self.assertNotEqual(key(kind, calls[3][1]), keys[0])
        self.assertIn("    " + "x" * 2000 + "\n", calls[3][1]["body"])
        P.Teller(self.mine, runner, "ORG/docs", lambda: day)("another", "two\nlines")
        self.assertIn("\n    two\n    lines\n", calls[4][1]["body"])

    def test_neither_the_issue_nor_the_record_holds_what_may_not_leave(self):
        calls, secret = [], "ghp_" + "A1" * 18

        class Runner:
            def perform(self, *a):
                calls.append(a[1]["body"])
                return Result("done", "", "k")
        write = P.Teller(self.mine, Runner(), "ORG/docs", lambda: datetime.now(timezone.utc), hidden=Scanner(self.home).hidden)
        write("clone", f"{'x' * 1990} {secret}")                       # which the limit of an issue would cut in two
        write("clone", f"a push with {secret} failed")
        said = [*calls, *(r.body["why"] for r in self.mine.records(HOST) if r.kind == "escalation")]
        self.assertEqual((len(said), [s for s in said if "ghp_" in s]), (4, []))
        self.assertIn("a push with <credential> failed", calls[1])
        self.assertEqual(said[3], "a push with <credential> failed")

    def test_a_ledger_that_cannot_be_written_stops_no_issue(self):
        calls = []

        class Runner:
            def perform(self, *a):
                calls.append(a)
                return Result("done", "", "k")
        with mock.patch.object(self.mine, "append", side_effect=OSError("no clone")):
            P.Teller(self.mine, Runner(), "ORG/docs", lambda: datetime.now(timezone.utc))("c", "w")
        self.assertEqual(len(calls), 1)

    def test_an_issue_that_is_not_made_is_an_error_and_is_tried_again(self):
        class Runner:
            def perform(self, *a):
                return Result("refused", "HALT", "k")
        with self.assertRaises(RuntimeError):
            P.Teller(self.mine, Runner(), "ORG/docs", lambda: datetime.now(timezone.utc))("c", "w")

    def test_an_issue_tried_again_is_no_second_record(self):
        states = ["refused", "refused", "done", "done"]

        class Runner:
            def perform(self, *a):
                of.append(a[1]["of"])
                return Result(states.pop(0), "HALT", "k")
        day, of = [datetime.now(timezone.utc)], []

        def whys():
            return [r.body["why"] for r in self.mine.records(HOST) if r.kind == "escalation"]
        write = P.Teller(self.mine, Runner(), "ORG/docs", lambda: day[0])
        with mock.patch.object(self.mine, "append", side_effect=OSError("no clone")), self.assertRaises(RuntimeError):
            write("c", "never written")
        with self.assertRaises(RuntimeError):
            write("c", "61 s")
        day[0] += timedelta(days=1)
        write("c", "121 s")
        self.assertEqual(whys(), ["61 s"])
        self.assertEqual(of[1], of[2])                    # on the next day too
        write("c", "it came back")
        self.assertEqual(whys(), ["61 s", "it came back"])

    def test_a_snapshot_tells_a_ledger_that_is_away_from_an_epoch_that_is_lost(self):
        view = LedgerView(self.home / "ledger")
        snaps = P._snapshots(self.home, HOST, read_config(self.home), self.mine, view, full_constants())
        tree = Worktree(self.tmp, "docs", "item-1", "b", 1)
        self.assertEqual(snaps.run(tree).kind, "epoch")
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(snaps.run(tree).kind, "error")

    def test_one_that_lasts_is_one_record_and_one_issue_until_its_end(self):
        states, keys = ["refused", "done", "done", "done", "done"], []

        class Runner:
            def perform(self, kind, fields, *a):
                keys.append(key(kind, fields))
                return Result(states.pop(0), "HALT", "k")

        def rows():
            return [(r.body["condition"], r.body.get("state")) for r in self.mine.records(HOST) if r.kind == "escalation"]
        day = [datetime.now(timezone.utc)]

        def teller():
            return P.Teller(self.mine, Runner(), "ORG/docs", lambda: day[0])
        write = teller()
        with self.assertRaises(RuntimeError):
            write("snapshots", "the store refuses", True)
        self.assertEqual((rows(), write.lasting()), ([("snapshots", "set")], {"snapshots"}))
        day[0] += timedelta(days=2)
        write("snapshots", "the store refuses", True)
        write = teller()                                    # a restart finds the same issue
        self.assertEqual(write.lasting(), {"snapshots"})
        write("snapshots", "another reason", True)
        self.assertEqual((rows(), len(set(keys))), ([("snapshots", "set")], 1))
        write.over("snapshots")
        self.assertEqual((rows(), write.lasting(), teller().lasting()), ([("snapshots", "set"), ("snapshots", "cleared")], set(), set()))
        self.assertEqual([r.body.get("state") for r in self.remote_records(HOST) if r.kind == "escalation"], ["set", "cleared"])
        write("snapshots", "it came back", True)
        self.assertEqual((rows()[-1], len(set(keys))), (("snapshots", "set"), 2))
        write("canary-bad", "once")
        self.assertEqual((rows()[-1], write.lasting()), (("canary-bad", None), {"snapshots"}))

    def test_one_that_lasts_is_tried_again_until_it_is_recorded(self):
        keys = []

        class Runner:
            def perform(self, kind, fields, *a):
                keys.append(key(kind, fields))
                return Result("done", "", "k")
        day = [datetime.now(timezone.utc)]
        write = P.Teller(self.mine, Runner(), "ORG/docs", lambda: day[0])
        with mock.patch.object(self.mine, "append", side_effect=OSError("disk")), self.assertRaises(OSError):
            write("snapshots", "w", True)
        self.assertEqual(len(keys), 1)                                     # the owner knows, and status does not
        day[0] += timedelta(days=1)
        write("snapshots", "w", True)
        self.assertEqual((len(set(keys)), write.lasting()), (1, {"snapshots"}))
        with mock.patch.object(self.mine, "push", side_effect=OSError("offline")):
            write("pin", "w", True)                                        # a chore pushes what is pending
        self.assertEqual(write.lasting(), {"snapshots", "pin"})
        day[0] += timedelta(days=1)
        write.over("snapshots")
        write("snapshots", "again", True)
        self.assertNotEqual(keys[-1], keys[0])

    def test_one_that_ends_before_it_is_recorded_leaves_no_day_for_the_next(self):
        keys = []

        class Runner:
            def perform(self, kind, fields, *a):
                keys.append(key(kind, fields))
                return Result("done", "", "k")
        day = [datetime.now(timezone.utc)]
        write = P.Teller(self.mine, Runner(), "ORG/docs", lambda: day[0])
        with mock.patch.object(self.mine, "append", side_effect=OSError("disk")), self.assertRaises(OSError):
            write("snapshots", "w", True)
        self.assertEqual(write.lasting(), {"snapshots"})                    # so a cycle says that it is over
        before = len(self.mine.records(HOST))
        write.over("snapshots")
        self.assertEqual((write.lasting(), len(self.mine.records(HOST))), (set(), before))
        day[0] += timedelta(days=3)
        write("snapshots", "again", True)
        self.assertEqual(len(set(keys)), 2)

    def test_a_report_of_one_time_that_fails_lasts_never(self):
        write = P.Teller(self.mine, None, "", lambda: datetime.now(timezone.utc))
        with mock.patch.object(self.mine, "append", side_effect=OSError("disk")), self.assertRaises(OSError):
            write("canary-bad", "w")
        self.assertEqual(write.lasting(), set())

    def test_an_end_is_kept_when_it_cannot_be_pushed_and_tried_again_when_it_cannot_be_written(self):
        write = P.Teller(self.mine, None, "", lambda: datetime.now(timezone.utc))
        write("c", "w", True)
        with mock.patch.object(self.mine, "append", side_effect=OSError("disk")), self.assertRaises(OSError):
            write.over("c")
        self.assertEqual(write.lasting(), {"c"})
        with mock.patch.object(self.mine, "push", side_effect=OSError("offline")):
            write.over("c")
        self.assertEqual((write.lasting(), self.mine.records(HOST)[-1].body["state"]), (set(), "cleared"))

    def test_the_end_of_a_session_is_a_record(self):
        say = P.say_end(self.mine)
        say(Ending("failed", "x" * 3000), ExitRecord("a" * 32, 7, "y" * 3000, False, 2, None))
        say(Ending("failed", "it ended early"), None)
        first, last = [r.body for r in self.mine.records(HOST) if r.kind == "session-end"]
        self.assertEqual((first["kind"], len(first["why"]), first["code"], len(first["reason"]), first["ticks"]), ("failed", 2000, 7, 2000, 2))
        self.assertEqual(last, {"kind": "failed", "why": "it ended early", "code": None, "reason": "", "ticks": 0})

    def test_the_owner_is_an_account_or_nobody(self):
        for owner, want in (("owner-1", "owner-1"), ("bot_corp", "bot_corp"), ("octo cat", "-"), ("owner-1\n", "-"), ("-x", "-")):
            with mock.patch.object(P, "settings_of", lambda view: {"owner": owner}):
                self.assertEqual(P.owner_of(None), want, owner)
        with mock.patch.object(P, "settings_of", mock.Mock(side_effect=P.Unjudged("x"))):
            self.assertEqual(P.owner_of(None), "-")

    def test_with_no_home_repository_it_is_a_record_alone(self):
        P.Teller(self.mine, None, "", lambda: datetime.now(timezone.utc))("c", "w")
        self.assertEqual(len([r for r in self.mine.records(HOST) if r.kind == "escalation"]), 1)
        with mock.patch.object(self.mine, "append", side_effect=OSError("no clone")), self.assertRaises(OSError):
            P.Teller(self.mine, None, "", lambda: datetime.now(timezone.utc))("c", "w")

    def test_the_oracle_holds_only_with_the_lease_and_without_halt(self):
        view = LedgerView(self.home / "ledger", control_branch="control")
        view.refresh_control()
        lease = [True]
        chore = P.oracle_chore(self.home, None, self.mine, view, view, lambda: lease[0], dict, lambda condition, why: None)
        self.assertTrue(chore._holds())
        lease[0] = False
        self.assertFalse(chore._holds())
        lease[0] = True
        self.owner_writes("HALT", "", "stop all")
        view.refresh_control()
        self.assertFalse(chore._holds())

    def test_the_oracle_chore_is_the_hosts_with_one_set_of_answers(self):
        from supervisor import oracle_reading
        view = LedgerView(self.home / "ledger", control_branch="control")
        with mock.patch.object(P, "HostAnswers", wraps=oracle_reading.HostAnswers) as made:
            chore = P.oracle_chore(self.home, None, self.mine, view, view, lambda: False, dict, lambda condition, why: None)
        self.assertIsInstance(chore, oracle_reading.Oracle)
        self.assertEqual(made.call_count, 1)

    def test_the_oracle_reads_with_one_set_of_answers(self):
        from supervisor import oracle_reading
        view = LedgerView(self.home / "ledger", control_branch="control")
        view.refresh()
        seen = []
        when = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with mock.patch.object(P, "oracle_read", lambda home, settings, answers, *rest: seen.append(answers)), \
                mock.patch.object(P, "settings_of", lambda judging: {}), mock.patch.object(P, "github_time", lambda api: when):
            chore = P.oracle_chore(self.home, None, self.mine, view, view, lambda: True, dict, lambda condition, why: None)
            chore._reading({})
            chore._reading({})
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0], seen[1])
        self.assertIsInstance(seen[0], oracle_reading.HostAnswers)

    def test_the_watch_of_the_workflows_is_a_chore_that_records_and_tells(self):
        api, raised = HostedApi(), []
        api.answers["repos/ORG/docs"] = {"default_branch": "master"}
        late = {"workflow_runs": [{"updated_at": "2026-12-13T08:00:00Z"}]}
        api.answers[f"repos/ORG/docs/actions/workflows/{FILES[0]}/runs?status=success&branch=master&per_page=1"] = late
        view = LedgerView(self.home / "ledger", control_branch="control")
        view.refresh()
        with mock.patch.object(P, "settings_of", lambda judging: {"docs": "ORG/docs"}):
            chore = P.hosted_chore(self.home, api, self.mine, view, lambda: False, lambda: {"review_daily_cap": 40},
                                   P._recorder(self.mine), lambda condition, why: raised.append(condition))
            deadline = time.monotonic() + 30
            while not raised and time.monotonic() < deadline:
                self.assertIsNone(chore.step())
                time.sleep(0.05)
        self.assertEqual(raised, [f"workflow {FILES[0]}"])
        self.assertEqual([r.body for r in self.mine.records(HOST) if r.kind == "hosted"], [{"stalled": {FILES[0]: "2026-12-13T08:00:00Z"}}])

    def test_the_watch_steps_in_the_cycle(self):
        stepped = threading.Event()

        class Watch:
            def step(self):
                stepped.set()
        with mock.patch.object(P, "hosted_chore", lambda *a: Watch()):
            self.assertEqual(self.run_it(stepped.is_set), 0)

    def test_the_oracle_is_the_chore_named_oracle(self):
        made = {}

        def keep(name, real):
            def make(*a, **kw):
                made.setdefault(name, []).append(real(*a, **kw))
                return made[name][-1]
            return make

        with mock.patch.object(P, "oracle_chore", keep("oracle", P.oracle_chore)), mock.patch.object(P, "Parts", keep("Parts", P.Parts)):
            self.run_it(lambda: "Parts" in made)
        self.assertEqual(len(made["oracle"]), 1)
        self.assertEqual(made["Parts"][0].chores["oracle"], made["oracle"][0].step)


class AwakeTests(unittest.TestCase):
    def test_what_can_stop_this_machine_is_said_by_its_own_host_alone(self):
        asked = []

        def needs(run, platform, login_by_hand):
            asked.append((platform, login_by_hand))
            return [mock.Mock(why="it sleeps"), mock.Mock(why="it locks")] if not login_by_hand else []

        with mock.patch.object(P.awake, "needs", needs):
            self.assertEqual(P._awake(None, "windows", False), "it sleeps; it locks")
            self.assertIsNone(P._awake(None, "linux", True))
            self.assertIsNone(P._awake(None, "wsl", False))
        self.assertEqual(asked, [("windows", False), ("linux", True)])

    def test_the_word_of_the_owner_is_read_at_each_look(self):
        view = mock.Mock(control_text=lambda name: self.text if name.endswith("settings.json") else None)
        for hosts, expected in ((["a"], True), ([], False), ("a", False), (None, False)):
            self.text = json.dumps({**OWNERS, "login_by_hand": hosts})
            self.assertEqual(P.waits_for_login(view, "a"), expected, hosts)
        self.text = None
        self.assertFalse(P.waits_for_login(view, "a"))


class CopyTests(unittest.TestCase):
    def test_the_hash_changes_with_the_code(self):
        import shutil
        import tempfile
        root = Path(tempfile.mkdtemp(prefix="vadgr-copy-"))
        self.addCleanup(shutil.rmtree, root, True)
        for name in ("supervisor/a.py", "ledger/b.py"):
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_bytes(b"x = 1\n")
        one = P.copy_hash(root)
        self.assertEqual(P.copy_hash(root), one)
        (root / "ledger" / "b.py").write_bytes(b"x = 2\n")
        two = P.copy_hash(root)
        (root / "ledger" / "b.py").rename(root / "ledger" / "c.py")
        self.assertEqual(len({one, two, P.copy_hash(root)}), 3)


class CommandCase(HostCase):
    def setUp(self):
        super().setUp()
        self.started: list[Path] = []
        self.up = "started"
        for module in (auto_implement, resume):
            patch = mock.patch.object(module, "supervise", self.supervise)
            patch.start()
            self.addCleanup(patch.stop)
        quota = mock.patch.object(F, "read_quota", lambda run: self.quota)
        quota.start()
        self.addCleanup(quota.stop)
        self.quota = (5, 9)

    def supervise(self, home):
        self.started.append(home)
        return self.up

    def run_it(self, module, *argv) -> tuple[int, list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(host, "push_retry_s", lambda clone, control: 0.1):
            code = module.main([*argv, "--home", str(self.home)])
        return code, out.getvalue().splitlines()


class StartTests(CommandCase):
    def test_auto_implement_clears_the_stop_and_starts(self):
        self.mine.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": ""})
        self.assertEqual(self.run_it(auto_implement)[0], 0)
        self.assertEqual(self.stops(), [("owner", "set"), ("owner", "cleared")])
        self.assertEqual(self.started, [self.home])
        self.run_it(auto_implement)
        self.assertEqual(len(self.stops()), 2)          # nothing to clear

    def test_auto_implement_clears_no_budget_stop(self):
        self.mine.append("stop", {"stop": "budget", "state": "set", "until": None, "reason": "spent"})
        self.assertEqual(self.run_it(auto_implement)[0], 9)
        self.assertEqual(self.stops(), [("budget", "set")])
        self.assertEqual(len(self.started), 1)

    def test_auto_implement_never_enables(self):
        self.mine.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": ""})
        self.enable(False)
        code, out = self.run_it(auto_implement)
        self.assertEqual((code, self.started, len(self.stops())), (4, [], 1))
        self.assertIn("setup --readmit", "\n".join(out))
        self.assertFalse((self.home / "enabled").exists())

    def test_resume_clears_nothing_and_still_starts(self):
        self.mine.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": ""})
        self.assertEqual(self.run_it(resume)[0], 8)
        self.assertEqual((len(self.stops()), len(self.started)), (1, 1))

    def test_resume_exits_by_the_state(self):
        self.assertEqual(self.run_it(resume)[0], 0)
        self.quota = (0, 1795000000)
        code, out = self.run_it(resume)
        self.assertEqual(code, 10)
        self.assertIn("2026-", "\n".join(out))
        self.quota = None                                # a wait that no code names
        self.assertEqual(self.run_it(resume)[0], 0)
        self.quota = (5, 9)
        self.owner_writes("HALT", "", "stop all")
        self.assertEqual(self.run_it(resume)[0], 3)
        self.enable(False)
        self.assertEqual(self.run_it(resume)[0], 4)
        self.owner_writes("hosts.json", (self.control / "hosts.json").read_text().replace(HOST, "vadgr-win-09"), "x")
        self.assertEqual(self.run_it(resume)[0], 5)
        self.assertEqual(len(self.started), 6)

    def test_an_unreadable_ledger_still_starts_the_supervisor_that_repairs_it(self):
        (self.home / "ledger").rename(self.tmp / "gone")
        for module in (resume, auto_implement):
            self.assertEqual(self.run_it(module)[0], 7)
        self.assertEqual(len(self.started), 2)

    def test_offline_the_stop_is_cleared_here(self):
        self.mine.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": ""})
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.run_it(auto_implement)[0], 7)
        self.assertEqual(self.stops()[-1], ("owner", "cleared"))

    def test_no_host(self):
        (self.home / "host.json").unlink()
        for module in (resume, auto_implement):
            self.assertEqual(self.run_it(module)[0], 5)
        self.assertEqual(self.started, [])

    def test_what_the_start_said_is_printed_and_a_failed_one_is_1(self):
        self.up = "supervisor already running"
        self.assertIn("supervisor already running", self.run_it(resume)[1])
        self.up = None
        self.assertEqual(self.run_it(resume)[0], 1)
        self.assertEqual(self.run_it(auto_implement)[0], 1)


class LaunchTests(HostCase):
    def test_a_supervisor_that_ends_at_once(self):
        for code, want in ((0, "supervisor already running"), (1, None), (7, None)):
            script = [sys.executable, "-c", f"import sys; sys.exit({code})"]
            with mock.patch.object(launch, "command", lambda home: script):
                self.assertEqual(launch.supervise(self.home, wait_s=20), want)

    def test_one_that_takes_the_lock(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); from supervisor.loop import Supervisor; "
                "from pathlib import Path; s = Supervisor(Path(sys.argv[2]), sys.argv[3]); s.start(); time.sleep(120)")
        script = [sys.executable, "-c", code, str(P.SKILL), str(self.home), PLATFORM]
        with mock.patch.object(launch, "command", lambda home: script):
            self.assertEqual(launch.supervise(self.home, wait_s=60), "supervisor started")
        from supervisor.loop import holder
        named = holder(self.home)
        self.assertTrue(named.alive(PLATFORM))
        # It outlives the call, and it is ended by what it is.
        self.assertTrue(M.end(named, PLATFORM))

    def test_a_slow_second_one_is_not_taken_for_a_start(self):
        first = Supervisor(self.home, PLATFORM)
        self.assertTrue(first.start())
        self.addCleanup(first.close)
        script = [sys.executable, "-c", "import time; time.sleep(1.5)"]
        with mock.patch.object(launch, "command", lambda home: script):
            self.assertEqual(launch.supervise(self.home, wait_s=20), "supervisor already running")

    def test_a_live_supervisor_is_found_before_its_pair_is_read(self):
        first = Supervisor(self.home, PLATFORM)
        self.assertTrue(first.start())
        self.addCleanup(first.close)
        asked = []
        with mock.patch.object(launch, "command", lambda home: asked.append(home) or ["x"]):
            self.assertEqual(launch.supervise(self.home, wait_s=5), "supervisor already running")
        self.assertEqual(asked, [])

    def test_a_running_supervisors_log_is_never_moved(self):
        # On Linux and macOS a rename succeeds under a running writer, and a second
        # firing would leave it writing to a file that no longer has a name.
        first = Supervisor(self.home, PLATFORM)
        self.assertTrue(first.start())
        self.addCleanup(first.close)
        (self.home / "logs").mkdir()
        (self.home / "logs" / "supervisor.log").write_text("of the running one")
        started = []
        with mock.patch.object(launch, "start", lambda args, log: started.append(args)):
            for _ in range(2):
                self.assertEqual(launch.supervise(self.home, wait_s=5), "supervisor already running")
        self.assertEqual(started, [])
        self.assertEqual((self.home / "logs" / "supervisor.log").read_text(), "of the running one")
        self.assertFalse((self.home / "logs" / "supervisor.log.previous").exists())

    def test_a_holder_that_does_not_live_is_no_start(self):
        dead = M.Process(2 ** 22 + 1, "1", M.boot_id(PLATFORM))
        answers = iter([None])
        script = [sys.executable, "-c", "import time; time.sleep(30)"]
        with mock.patch.object(launch, "command", lambda home: script), \
                mock.patch.object(launch, "holder", lambda home: next(answers, dead)):
            self.assertIsNone(launch.supervise(self.home, wait_s=1))

    def test_a_log_that_is_held_open_stops_no_start(self):
        (self.home / "logs").mkdir()
        (self.home / "logs" / "supervisor.log").write_text("of the running one")
        with mock.patch("supervisor.detached.os.replace", side_effect=PermissionError("in use")), \
                mock.patch.object(launch, "command", lambda home: [sys.executable, "-c", "print(1)"]):
            self.assertEqual(launch.supervise(self.home, wait_s=20), "supervisor already running")
        self.assertEqual((self.home / "logs" / "supervisor.log").read_text(), "of the running one")

    def test_one_that_says_nothing(self):
        script = [sys.executable, "-c", "import time; time.sleep(30)"]
        with mock.patch.object(launch, "command", lambda home: script):
            self.assertIsNone(launch.supervise(self.home, wait_s=1))

    def test_its_words_go_to_a_log_and_the_one_before_is_kept(self):
        script = [sys.executable, "-c", "print('hello')"]
        with mock.patch.object(launch, "command", lambda home: script):
            launch.supervise(self.home, wait_s=20)
            launch.supervise(self.home, wait_s=20)
        logs = self.home / "logs"
        self.assertEqual((logs / "supervisor.log").read_text().strip(), "hello")
        self.assertEqual((logs / "supervisor.log.previous").read_text().strip(), "hello")

    def test_the_installed_pair_is_started_when_it_is_sound(self):
        commit = "c" * 40
        folder = self.home / "supervisor" / "bin" / commit
        (folder / "supervisor").mkdir(parents=True)
        (folder / "supervisor" / "process.py").write_text("x")
        State(self.home).write(f"bin/{commit}.json", {"schema": 1, "sha256": pairs._digest(folder)})
        store = pairs.PairStore(self.home, pairs.SkillClone(self.home / "skill"))
        store.install(commit)
        self.assertEqual(Path(launch.command(self.home)[-3]), folder / "supervisor" / "process.py")
        (folder / "supervisor" / "process.py").write_text("torn")
        self.assertEqual(launch.command(self.home), [])         # no skill clone to build it from
        self.assertIsNone(launch.supervise(self.home, wait_s=5))
        State(self.home).write_text("pairs", "{")
        self.assertEqual(launch.command(self.home), [])

    def test_a_torn_installed_pair_gives_way_to_the_previous_one(self):
        good, bad = "c" * 40, "d" * 40
        store = pairs.PairStore(self.home, pairs.SkillClone(self.home / "skill"))
        for commit in (good, bad):
            (self.home / "supervisor" / "bin" / commit / "supervisor").mkdir(parents=True)
            (store.folder(commit) / "supervisor" / "process.py").write_text(commit)
            State(self.home).write(f"bin/{commit}.json", {"schema": 1, "sha256": pairs._digest(store.folder(commit))})
        store.completed(good)
        store.install(bad)
        (store.folder(bad) / "supervisor" / "process.py").write_text("torn")
        self.assertEqual(Path(launch.command(self.home)[-3]), store.folder(good) / "supervisor" / "process.py")
        self.assertEqual(store.read().installed, bad)

    def test_the_command_is_the_process_of_this_skill(self):
        command = launch.command(self.home)
        self.assertEqual(Path(command[-3]).resolve(), Path(P.__file__).resolve())
        self.assertEqual(command[-2:], ["--home", str(self.home)])


if __name__ == "__main__":
    unittest.main()
