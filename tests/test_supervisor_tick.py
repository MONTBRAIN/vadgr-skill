import contextlib
import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.test_effects_run import HOST, OTHER, PLATFORM, REPO, RunCase
from tests.test_supervisor_cycle import CycleCase

from commands.probes import Call
from commands.view import LedgerView
from effects.authority import work_claim
from effects.kinds import key
from ledger import lease as L
from ledger.control import DEFAULT_CONSTANTS
from ledger.gitcmd import GitError
from ledger.lease import HolderClock, LeaseObserver
from ledger.records import Lease
from ledger.store import Ledger
from supervisor import exits, lead, tick, ticks
from supervisor import machine as M
from supervisor.alive import Phase
from supervisor.cycle import SAME
from supervisor.handover import REQUEST
from supervisor.sessions import Entry
from supervisor.plan import READ
from supervisor.renewal import Renewal
from supervisor.state import State

TOKEN = "a" * 32


class TicksTests(RunCase):
    def test_round_trip_and_the_first_one(self):
        state = State(self.home)
        self.assertEqual(ticks.read(state, TOKEN), ticks.Ticks(TOKEN))
        one = ticks.Ticks(TOKEN, 3, "boot", 12.5, True, False, ticks.Doing("own-build", "item-1", 10.0, 70.0))
        ticks.write(state, one)
        self.assertEqual(ticks.read(state, TOKEN), one)

    def test_what_cannot_be_read_is_no_tick(self):
        state = State(self.home)
        good = {"schema": 1, "token": TOKEN, "completed": 3, "boot": "b", "mono": 1.0, "assignable": False, "unassigned": False,
                "doing": None}
        for change in ({"schema": 2}, {"token": "b" * 32}, {"completed": -1}, {"completed": True}, {"completed": "3"},
                       {"mono": "x"}, {"assignable": 1}, {"doing": {}}, {"doing": 5}):
            state.write(f"ticks/{TOKEN}", {**good, **change})
            self.assertEqual(ticks.read(state, TOKEN), ticks.Ticks(TOKEN), change)
        state.write(f"ticks/{TOKEN}", good)
        self.assertEqual(ticks.read(state, TOKEN).completed, 3)
        self.assertEqual(ticks.read(state, "../x"), ticks.Ticks("../x"))


class TickCase(RunCase):
    def setUp(self):
        super().setUp()
        (self.home / "enabled").write_text("{}")
        self.state, self.mono = State(self.home), 1000.0
        self.quota = json.dumps({"resources": {"core": {"remaining": 5, "reset": 1796083200}}})
        for name, value in (("run_tool", self.tool), ("monotonic", lambda: self.mono)):
            patch = mock.patch.object(tick, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def tool(self, args, timeout_s, cwd=None):
        return Call(0, self.quota, "") if args[:2] == ["gh", "api"] and args[2] == "rate_limit" else Call(1, "", "no")

    def call(self, what, *argv, nonce=None, token=TOKEN):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = tick.main([what, *argv, "--nonce", nonce or self.nonce, "--token", token, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def record(self):
        return exits.read(self.state, TOKEN)

    def ticks(self):
        return ticks.read(self.state, TOKEN)

    def next_session(self):
        """The main session ended and the supervisor started another one."""
        self.sessions._add(Entry("main", "c" * 32, M.boot_id(PLATFORM), self.nonce, "t", id="1", process=M.Process.me(PLATFORM)))
        self.state.write_text("main-token", "c" * 32)


class BeginTests(TickCase):
    def test_go(self):
        code, got = self.call("begin")
        self.assertEqual((code, got["state"], got["tick"]), (0, "go", 1))
        self.assertEqual(got["assignments"], [{"item": "item-1", "epoch": 3, "repos": [REPO, "ORG/docs"]}])
        self.assertEqual((got["reconciled"], got["children"], got["conductor"]), ([], [], False))
        self.assertIsNone(self.record())

    def test_a_session_that_is_not_the_main_one_leaves_and_writes_nothing(self):
        for kw in ({"token": "f" * 32}, {"nonce": "f" * 32}):
            code, got = self.call("begin", **kw)
            self.assertEqual((code, got["state"]), (1, "leave"))
        self.assertFalse((self.home / "supervisor" / "exits").exists())

    def ends(self, code):
        got = self.call("begin")
        self.assertEqual((got[0], got[1]["state"], got[1]["code"]), (1, "end", code), got)
        self.assertEqual((self.record().code, self.record().planned), (code, False))

    def test_halt(self):
        self.owner_writes("HALT", "", "stop all")
        self.ends(3)
        self.assertIn("stop all", self.record().reason)

    def test_stops(self):
        for kind, code in (("owner", 8), ("budget", 9)):
            self.mine.append("stop", {"stop": kind, "state": "set", "until": None, "reason": kind})
            self.ends(code)
            self.mine.append("stop", {"stop": kind, "state": "cleared", "until": None, "reason": ""})

    def test_not_enabled(self):
        (self.home / "enabled").unlink()
        self.ends(4)

    def test_not_in_the_host_map(self):
        self.owner_writes("hosts.json", (self.control / "hosts.json").read_text().replace(HOST, "vadgr-win-09"), "x")
        self.ends(5)

    def test_a_rate_limit_ends_with_its_reset(self):
        self.quota = json.dumps({"resources": {"core": {"remaining": 0, "reset": 1796083200}}})
        self.ends(10)
        self.assertEqual(self.record().reset_at, datetime.fromtimestamp(1796083200, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_a_quota_that_cannot_be_read_ends_nothing(self):
        self.quota = ""
        self.assertEqual(self.call("begin")[1]["state"], "go")

    def test_an_unreachable_ledger_waits_for_the_window_and_then_ends(self):
        away = self.tmp / "away.git"
        self.remote.rename(away)
        code, got = self.call("begin")
        self.assertEqual((code, got["state"]), (0, "wait"))
        self.mono += DEFAULT_CONSTANTS["ledger_unreachable_window_s"]
        self.assertEqual(self.call("begin")[1]["state"], "wait")
        self.mono += 1
        self.ends(7)

    def test_an_answer_between_starts_the_window_anew(self):
        away = self.tmp / "away.git"
        self.remote.rename(away)
        self.call("begin")
        away.rename(self.remote)
        self.assertEqual(self.call("begin")[1]["state"], "go")
        self.remote.rename(away)
        self.mono += 5000
        self.assertEqual(self.call("begin")[1]["state"], "wait")

    def test_a_window_of_an_earlier_boot_is_no_window(self):
        self.state.write("unreachable", {"schema": 1, "boot": "earlier", "mono": 1.0})
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.call("begin")[1]["state"], "wait")

    def test_the_exit_record_holds_the_ticks_completed(self):
        self.call("finish")
        self.owner_writes("HALT", "", "stop all")
        self.ends(3)
        self.assertEqual(self.record().ticks, 1)

    def test_open_intents_are_reconciled_first(self):
        fields = {"repo": REPO, "number": "5", "body": "b"}
        self.mine.append("intent", {"key": key("comment", fields), "kind": "comment", "fields": fields, "reason": "",
                                    "claim": work_claim("item-1", 3)})
        self.look_after()
        code, got = self.call("begin")
        self.assertEqual([r["state"] for r in got["reconciled"]], ["done"])

    def test_only_this_hosts_newest_epochs(self):
        self.assign(item="item-2", epoch=1)
        self.assign(item="item-2", host=OTHER, epoch=2)
        self.assign(item="item-3", host=OTHER, epoch=1)
        self.assertEqual([a["item"] for a in self.call("begin")[1]["assignments"]], ["item-1"])

    def test_what_is_still_to_fix_in_its_items_is_listed(self):
        self.assertEqual(self.call("begin")[1]["findings"], [])
        self.assign(item="item-2", host=OTHER, epoch=1)
        for item, name in (("item-1", "f1"), ("item-1", "f2"), ("item-2", "f3")):
            L.conductor_record(self.mine, "owner-finding", {"item": item, "finding": name, "gate": "owner-request", "title": f"fix {name}",
                                                            "where": "ORG/docs#5", "detail": "a long text"})
        self.mine.append("closure", {"item": "item-1", "epoch": 3, "finding": "f1", "fix": "a" * 40, "reply": ""})
        self.assertEqual(self.call("begin")[1]["findings"],
                         [{"item": "item-1", "finding": "f2", "gate": "owner-request", "title": "fix f2", "where": "ORG/docs#5"}])

    def test_a_finding_that_cannot_be_read_ends_no_tick_and_is_named(self):
        self.mine.append("finding", {"item": "item-1", "finding": "f1"})
        code, got = self.call("begin")
        self.assertEqual((code, got["state"], got["findings"]), (0, "go", [{"item": "item-1", "why": "a finding cannot be read"}]))

    def test_what_the_conductor_must_approve_is_listed_with_its_reasons(self):
        why = [["CU", "wsl", "it has no window"]]
        self.mine.append("request", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": "q", "what": "approval", "host": HOST, "repo": REPO,
                                     "branch": "b", "exclusions": why})
        (row,) = self.call("begin")[1]["asked"]
        self.assertEqual((row["what"], row["item"], row["left"], row["exclusions"], len(row["id"])), ("approval", "item-1", ["wsl CU"], why, 12))

    def blocked_since(self, age_s):
        """The item of this host is blocked for that long."""
        then = datetime.now(timezone.utc) - timedelta(seconds=age_s)
        with mock.patch("verify.records._utc_now", lambda: then.strftime("%Y-%m-%dT%H:%M:%SZ")):
            self.mine.append("item", {"item": "item-1", "epoch": 3, "state": "blocked", "head": "", "from": "planned", "why": "no phone",
                                      "phase": 0, "iteration": 14, "repo": REPO, "minor": "0.9.9"})

    def waits(self):
        return [(row["item"], row["cell"], row["due"]) for row in self.call("begin")[1]["blocked"]]

    def test_what_is_blocked_is_looked_at_again_after_the_interval(self):
        interval = DEFAULT_CONSTANTS["reprobe_interval_s"]
        self.assertEqual(self.call("begin")[1]["blocked"], [])
        self.blocked_since(interval - 60)
        self.assertEqual(self.waits(), [("item-1", "", False)])
        self.blocked_since(interval + 5)
        self.assertEqual(self.waits(), [("item-1", "", True)])

    def test_a_block_whose_push_failed_is_there_and_so_is_a_look(self):
        # Neither record is pushed: this host reads its own from its own clone.
        self.blocked_since(DEFAULT_CONSTANTS["reprobe_interval_s"] + 5)
        row, = self.call("begin")[1]["blocked"]
        self.assertEqual((row["item"], row["cell"], row["why"], row["owner"], row["due"]), ("item-1", "", "no phone", "", True))
        self.mine.append("look", {"item": "item-1", "epoch": 3, "cell": "", "found": "still none", "owner": "phone"})
        self.assertEqual(self.waits(), [("item-1", "", False)])

    def test_a_part_that_it_blocked_is_no_next_action(self):
        qualified, me = "q" * 64, self.mine.host_id
        self.mine.append("obligation", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": qualified, "what": "cells", "host": me,
                                        "platform": "windows", "parts": ["A", "B"], "repo": REPO, "branch": "b", "why": "w"})
        self.mine.push()
        self.assertEqual([(a["left"], a["blocked"]) for a in self.call("begin")[1]["asked"]], [(["A", "B"], [])])
        self.mine.append("cell", {"item": "item-1", "epoch": 3, "platform": "windows", "head": "a" * 40, "qualified": qualified, "part": "A",
                                  "cells": {"A1": {"result": "blocked", "observed": "no phone", "evidence": []}}, "result": "blocked",
                                  "artifact": "", "definitions": {"A1": "d"}})          # its push can have failed
        self.assertEqual([(a["left"], a["blocked"]) for a in self.call("begin")[1]["asked"]], [(["B"], ["A"])])

    def test_the_holder_sees_what_it_blocked_though_another_host_was_asked(self):
        # The holder runs the parts of its platform too, and another host of it can be the one that is asked.
        qualified = "q" * 64
        self.mine.append("obligation", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": qualified, "what": "cells",
                                        "host": OTHER, "platform": "windows", "parts": ["A"], "repo": REPO, "branch": "b", "why": "w"})
        self.mine.append("cell", {"item": "item-1", "epoch": 3, "platform": "windows", "head": "a" * 40, "qualified": qualified, "part": "A",
                                  "cells": {"A1": {"result": "blocked", "observed": "no phone", "evidence": []}}, "result": "blocked",
                                  "artifact": "", "definitions": {"A1": "d"}})
        self.mine.push()
        got = self.call("begin")[1]
        self.assertEqual((got["asked"], self.waits()), ([], [("item-1", "A1", False)]))
        # What stops this host does not stop the one that was asked.
        self.assertEqual([(a["left"], a["blocked"]) for a in tick.asked(tick.LedgerView(self.mine.clone).all_records(), OTHER)], [(["A"], [])])

    def test_a_request_to_retry_makes_no_look_come_sooner(self):
        self.blocked_since(60)
        self.mine.append("retry-requested", {"target": "item-1"})
        self.assertEqual(self.waits(), [("item-1", "", False)])

    def test_the_children_and_how_each_ended(self):
        self.entry("child", kind="review", item="item-1", duration_s=60)
        self.assertEqual(self.call("begin")[1]["children"], [{"token": "b" * 32, "kind": "review", "item": "item-1", "state": "live"}])
        self.state.write("child-outcomes/" + "b" * 32, {"schema": 1, "state": "ended"})
        self.assertEqual(self.call("begin")[1]["children"][0]["state"], "ended")


class LeaseTests(TickCase):
    def lease(self, **kw):
        self.state.write("lease", {"schema": 1, "boot": M.boot_id(PLATFORM), "mono": self.mono, "holds": False, "claimable": None,
                                   **kw})

    def test_the_conductor(self):
        self.lease(holds=True)
        self.assertTrue(self.call("begin")[1]["conductor"])

    def test_what_is_old_or_of_another_boot_is_not_believed(self):
        for kw in ({"mono": self.mono - 181}, {"boot": "earlier"}, {"schema": 2}, {"holds": 1}):
            self.lease(**{"holds": True, **kw})
            self.assertFalse(self.call("begin")[1]["conductor"], kw)

    def test_a_silent_lease_is_claimed(self):
        other = self.joined(OTHER)
        L.claim(other, 1)
        self.lease(claimable=[2, 0])
        got = self.call("begin")[1]
        self.assertEqual((got["claimed"], got["conductor"]), ("claimed", False))      # until its first renewal
        self.assertEqual(self.mine.lease().holder, HOST)

    def test_a_lease_that_moved_is_lost(self):
        other = self.joined(OTHER)
        L.claim(other, 1)
        self.lease(claimable=[1, 0])
        self.assertEqual(self.call("begin")[1]["claimed"], "lost")

    def test_a_lease_that_was_renewed_since_the_look_is_lost(self):
        other = self.joined(OTHER)
        L.claim(other, 1)
        self.assertTrue(L.write_renewal(other))
        other.push()
        self.lease(claimable=[2, 0])
        self.assertEqual(self.call("begin")[1]["claimed"], "lost")

    def test_what_is_no_place_of_a_lease_claims_nothing(self):
        for bad in (2, [2], [2, "0"], [True, 0], [2, 0, 0], "20", {"2": 0}):
            self.lease(claimable=bad)
            self.assertNotIn("claimed", self.call("begin")[1], bad)

    def test_nothing_is_claimed_without_a_reason(self):
        self.lease()
        self.assertNotIn("claimed", self.call("begin")[1])


    def test_the_conductor_is_told_to_read_the_plan_and_the_holder_that_its_item_left_it(self):
        self.assertNotIn("plan_due", self.call("begin")[1])
        self.lease(holds=True)
        L.conductor_record(self.mine, "judgement", {"what": "plan-astray", "hash": "h", "items": ["item-1"]})
        got = self.call("begin")[1]
        self.assertTrue(got["plan_due"])
        self.assertTrue(got["assignments"][0]["astray"])
        self.state.write(READ, {"schema": 1, "boot": M.boot_id(PLATFORM), "mono": self.mono})
        self.assertNotIn("plan_due", self.call("begin")[1])


class ChargeTests(TickCase):
    """What a tick was for is charged to it."""

    def setUp(self):
        super().setUp()
        self.assign(item="item-2", epoch=1)
        for name, epoch in (("item-1", 3), ("item-2", 1)):
            self.item(name, epoch)
        self.mine.push()
        self.call("begin")
        self.call("finish")                   # what was recorded before it is charged to nobody here

    def item(self, name, epoch, state="implementing", **more):
        self.mine.append("item", {"item": name, "epoch": epoch, "state": state, "head": "", "from": "", "why": "", "phase": 0,
                                  "iteration": 14, "repo": REPO, "minor": "0.9.9", **more})

    def step(self, name="item-1", kind="step", **more):
        self.mine.append(kind, {"item": name, "epoch": 3, "step": "red", "note": "n", **more})

    def worked(self):
        return [(r.body["item"], r.body["epoch"], r.body["seconds"]) for r in self.mine.records(HOST) if r.kind == "worked"]

    def test_a_cut_between_two_charges_charges_the_rest_alike(self):
        self.call("begin")
        self.step("item-1")
        self.step("item-2")
        self.mono += 600
        real, n = Ledger.append, [0]

        def append(led, kind, body):
            if kind == "worked":
                n[0] += 1
                if n[0] == 2:
                    raise KeyboardInterrupt("cut")
            return real(led, kind, body)

        with mock.patch.object(Ledger, "append", append), self.assertRaises(KeyboardInterrupt):
            self.call("finish", "--busy")
        self.mono += 5
        self.call("begin")
        self.mono += 60
        self.call("finish", "--busy")
        self.assertEqual(sorted(self.worked()), [("item-1", 3, 300), ("item-2", 1, 300)])

    def test_a_charge_that_cannot_be_read_is_no_charge(self):
        self.call("begin")
        self.step("item-1")
        self.step("item-2")
        line = json.dumps({"schema": 9, "id": "x", "host": HOST, "kind": "worked", "at": "t",
                           "body": {"item": "item-1", "epoch": 3, "seconds": 999}})
        path = self.mine.own_file()
        with open(path, "a", encoding="utf-8", newline=chr(10)) as fh:
            fh.write(line + chr(10))
        self.mine.commit([path.relative_to(self.mine.clone).as_posix()], "opaque")
        self.mono += 600
        self.call("finish", "--busy")
        self.assertEqual(sorted(w for w in self.worked() if w[2] != 999), [("item-1", 3, 300), ("item-2", 1, 300)])

    def test_a_cut_inside_a_declaration_lets_it_be_made_again(self):
        self.call("begin")
        said = ("--kind", "own-build", "--item", "item-1", "--seconds", "3600")
        with mock.patch.object(tick.ticks, "write", side_effect=KeyboardInterrupt("cut")), self.assertRaises(KeyboardInterrupt):
            self.call("declare", *said)
        self.assertEqual(self.call("declare", *said)[1]["state"], "declared")
        self.assertIsNotNone(self.ticks().doing)

    def tick(self, seconds=600, **kw):
        """One tick, and what was done in it."""
        self.call("begin", **kw)
        yield
        self.mono += seconds
        self.call("finish", "--busy", **kw)

    def does(self, *kinds, seconds=600):
        for _ in self.tick(seconds):
            for name, kind in kinds:
                self.step(name, kind)
        return self.worked()

    def test_what_it_recorded(self):
        self.assertEqual(self.does(("item-1", "step"), ("item-1", "gate")), [("item-1", 3, 600)])
        self.assertEqual(self.does(("item-1", "step"), seconds=70), [("item-1", 3, 600), ("item-1", 3, 70)])

    def test_nothing_for_a_tick_that_did_nothing_and_for_a_look(self):
        self.assertEqual(self.does(), [])
        self.assertEqual(self.does(("item-1", "look"), ("item-1", "retry-requested")), [])

    def test_in_equal_parts_and_not_for_the_item_of_another_host(self):
        self.assertEqual(self.does(("item-1", "step"), ("item-2", "step")), [("item-1", 3, 300), ("item-2", 1, 300)])
        self.assertEqual(self.does(("item-1", "step"), ("item-9", "cell"))[2:], [("item-1", 3, 300)])

    def test_what_it_declared(self):
        for _ in self.tick():
            self.call("declare", "--kind", "own-build", "--item", "item-2", "--seconds", "900")
        self.assertEqual(self.worked(), [("item-2", 1, 600)])

    def test_a_declaration_for_the_item_of_another_host_takes_no_part(self):
        for _ in self.tick():
            self.step()
            self.call("declare", "--kind", "own-build", "--item", "item-9", "--seconds", "900")
        self.assertEqual(self.worked(), [("item-1", 3, 600)])

    def test_a_snapshot_of_the_wait_before_it(self):
        self.mine.append("snapshot", {"key": "vadgr/item-1/vadgr/b/3", "slot": 0, "commit": "c", "parent": "p", "left_out": []})
        self.assertEqual(self.does(), [("item-1", 3, 600)])
        self.assertEqual(self.does(), [("item-1", 3, 600)])

    def test_an_item_that_it_blocked_at_its_end(self):
        for _ in self.tick():
            self.item("item-1", 3, "blocked", **{"from": "implementing"})
        self.assertEqual(self.worked(), [("item-1", 3, 600)])

    def test_nothing_over_a_restart_of_the_machine(self):
        self.call("begin")
        self.step()
        with mock.patch.object(tick, "boot_id", lambda _: "another"):
            self.mono = 5.0
            self.call("begin")
            self.assertEqual(self.worked(), [])
            self.mono += 30
            self.call("finish")
        self.assertEqual(self.worked(), [("item-1", 3, 30)])

    def test_a_tick_that_declared_and_was_cut_off(self):
        self.call("begin")
        self.call("declare", "--kind", "own-build", "--item", "item-1", "--seconds", "40000")
        self.mono += 90000
        self.next_session()
        self.call("begin", token="c" * 32)
        want = 40000 + DEFAULT_CONSTANTS["supervisor_restart_past_declared_s"]
        self.assertEqual(self.worked(), [("item-1", 3, want)])
        self.mono += 60
        self.call("finish", token="c" * 32)
        self.assertEqual(self.worked(), [("item-1", 3, want)])

    def test_a_tick_that_recorded_and_was_cut_off(self):
        longest = DEFAULT_CONSTANTS["stuck_threshold_s"] + DEFAULT_CONSTANTS["supervisor_restart_past_stuck_s"]
        for gone, want in ((50, 50), (longest + 9000, longest)):
            self.call("begin")
            self.step()
            self.mono += gone
            self.call("begin")
            self.assertEqual(self.worked()[-1], ("item-1", 3, want))

    def test_begin_blocks_an_item_that_is_over_and_charges_nothing_for_it(self):
        self.mine.append("worked", {"item": "item-1", "epoch": 3, "seconds": DEFAULT_CONSTANTS["item_working_clock_s"] + 1})
        row, = self.call("begin")[1]["blocked"]
        self.assertEqual((row["item"], row["owner"], row["due"]), ("item-1", "change", False))
        self.assertIn("item_working_clock_s", row["why"])
        self.mono += 60
        self.call("finish")
        self.assertEqual(len(self.worked()), 1)
        self.call("begin")
        self.assertEqual([r.body["from"] for r in self.mine.records(HOST) if r.kind == "item" and r.body["state"] == "blocked"], ["implementing"])
        self.assertEqual(sum(r.kind == "look" for r in self.mine.records(HOST)), 1)

    def test_a_session_killed_between_the_charge_and_the_mark_charges_once(self):
        self.call("begin")
        self.step()
        self.mono += 600
        with mock.patch.object(tick, "_set_mark", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.call("finish")
        self.mono += 5
        self.call("begin")
        self.assertEqual(self.worked(), [("item-1", 3, 600)])
        self.step()
        self.mono += 30
        self.call("finish")
        self.assertEqual(self.worked(), [("item-1", 3, 600), ("item-1", 3, 30)])

    def test_a_tick_that_began_with_no_record_of_this_host(self):
        self.call("begin")
        self.state.write("tick-mark", {**self.state.read("tick-mark"), "newest": None})
        self.mono += 60
        self.call("finish")
        self.assertEqual(self.worked(), [("item-1", 3, 30), ("item-2", 1, 30)])

    def test_the_ledger_is_read_once_for_every_item(self):
        read = []
        with mock.patch.object(LedgerView, "with_own", lambda view, ledger, real=LedgerView.with_own: read.append(1) or real(view, ledger)):
            self.call("begin")
            few = len(read)
            for n in range(3, 9):
                self.assign(item=f"item-{n}", epoch=1)
                self.item(f"item-{n}", 1)
            self.mine.push()
            self.call("begin")
        self.assertEqual(len(read), 2 * few)

    def test_a_limit_that_cannot_be_read_ends_no_tick(self):
        for exc in (tick.Refused("no"), ValueError("no"), OSError("no"), GitError(("fetch",), None, "no")):
            with mock.patch.object(tick, "Items", side_effect=exc):
                self.assertEqual(self.call("begin")[1]["state"], "go")

    def test_an_item_that_cannot_be_read_keeps_no_other_from_its_limit(self):
        self.mine.append("item", {"item": "item-1", "epoch": 3, "state": 5})
        self.mine.append("worked", {"item": "item-2", "epoch": 1, "seconds": 10**6})
        self.assertEqual([row["item"] for row in self.call("begin")[1]["blocked"]], ["item-2"])

    def test_begin_blocks_nothing_that_this_host_has_not_planned(self):
        self.mine.append("worked", {"item": "item-1", "epoch": 3, "seconds": 10**6})
        self.assign(epoch=4)
        self.assertEqual(self.call("begin")[1]["blocked"], [])
        self.assertNotIn("blocked", [r.body["state"] for r in self.mine.records(HOST) if r.kind == "item"])

    def test_a_mark_of_an_odd_shape_charges_nothing(self):
        for odd in ({"schema": 2}, {"mono": "x"}, {"names": 5}, {"doing": {"item": 5}}, {"newest": 5}, {"open": 1}):
            self.call("begin")
            self.state.write("tick-mark", {**self.state.read("tick-mark"), **odd})
            self.mono += 60
            self.call("finish")
            self.assertEqual(self.worked(), [], odd)


class FinishTests(TickCase):
    def test_a_tick_is_counted_and_the_session_waits(self):
        code, got = self.call("finish")
        self.assertEqual((code, got["state"], got["seconds"]), (0, "wait", DEFAULT_CONSTANTS["tick_interval_idle_s"]))
        self.assertEqual((self.ticks().completed, self.ticks().mono, self.ticks().boot), (1, self.mono, M.boot_id(PLATFORM)))
        self.assertEqual(self.call("finish", "--busy")[1]["seconds"], 0)
        self.assertEqual(self.ticks().completed, 2)

    def test_what_it_left_is_said(self):
        self.call("finish", "--assignable", "--unassigned")
        self.assertEqual((self.ticks().assignable, self.ticks().unassigned), (True, True))
        self.call("finish")
        self.assertEqual((self.ticks().assignable, self.ticks().unassigned), (False, False))

    def test_an_exit_request_is_answered_by_a_planned_exit(self):
        self.state.write(REQUEST, {"schema": 1, "id": "x", "commit": "c"})
        code, got = self.call("finish")
        self.assertEqual((code, got["state"]), (0, "exit"))
        self.assertEqual((self.record().code, self.record().planned, self.record().ticks), (0, True, 1))

    def test_the_tick_count_is_a_planned_exit(self):
        n = DEFAULT_CONSTANTS["session_restart_ticks"]
        ticks.write(self.state, ticks.Ticks(TOKEN, n - 2))
        self.assertEqual(self.call("finish")[1]["state"], "wait")
        self.assertEqual(self.call("finish")[1]["state"], "exit")

    def test_never_while_a_closing_child_lives(self):
        self.state.write(REQUEST, {"schema": 1, "id": "x", "commit": "c"})
        self.entry("child", kind="closing")
        self.assertEqual(self.call("finish")[1]["state"], "wait")
        self.assertIsNone(self.record())

    def test_a_closing_child_that_ended_holds_nothing(self):
        self.state.write(REQUEST, {"schema": 1, "id": "x", "commit": "c"})
        self.entry("child", kind="closing")
        self.state.write("child-outcomes/" + "b" * 32, {"schema": 1, "state": "ended"})
        self.assertEqual(self.call("finish")[1]["state"], "exit")

    def test_a_review_child_holds_nothing(self):
        self.state.write(REQUEST, {"schema": 1, "id": "x", "commit": "c"})
        self.entry("child", kind="review")
        self.assertEqual(self.call("finish")[1]["state"], "exit")

    def test_another_session_counts_nothing(self):
        self.assertEqual(self.call("finish", token="f" * 32)[1]["state"], "leave")
        self.assertEqual(self.ticks().completed, 0)

    def test_a_finished_tick_ends_what_was_declared(self):
        self.call("declare", "--kind", "own-build", "--item", "item-1", "--seconds", "600")
        self.assertEqual(self.ticks().doing, ticks.Doing("own-build", "item-1", self.mono, self.mono + 600))
        self.call("finish")
        self.assertIsNone(self.ticks().doing)

    def test_a_second_declaration_needs_something_new(self):
        self.mine.append("gate", {"item": "item-1", "epoch": 3, "gate": "suites", "head": "a" * 40, "result": "fail", "why": ""})
        said = ("--kind", "own-build", "--item", "item-1", "--seconds", "600")
        self.assertEqual(self.call("declare", *said), (0, {"state": "declared"}))
        self.mine.append("gate", {"item": "item-1", "epoch": 3, "gate": "suites", "head": "a" * 40, "result": "fail", "why": "again"})
        self.mono += 50
        code, got = self.call("declare", *said)
        self.assertEqual((code, got["state"], self.ticks().doing.until), (1, "refused", 1600.0))
        self.call("finish")
        self.assertEqual(self.call("declare", *said)[1]["state"], "refused")
        self.assertIsNone(self.ticks().doing)
        self.next_session()
        self.assertEqual(self.call("declare", *said, token="c" * 32)[1]["state"], "refused")
        self.mine.append("gate", {"item": "item-1", "epoch": 3, "gate": "suites", "head": "b" * 40, "result": "fail", "why": ""})
        self.assertEqual(self.call("declare", *said, token="c" * 32)[1]["state"], "declared")

    def test_a_declaration_has_bounds_and_kinds(self):
        for argv in (("--kind", "wait", "--item", "i", "--seconds", "60"), ("--kind", "own-build", "--item", "i", "--seconds", "0"),
                     ("--kind", "own-build", "--item", "i", "--seconds", str(DEFAULT_CONSTANTS["longest_declared_duration_s"] + 1))):
            with self.assertRaises(SystemExit):
                self.call("declare", *argv)
        self.assertIsNone(self.ticks().doing)


class WaitTests(TickCase):
    def wait(self, seconds, during=lambda: None):
        slept = []

        def sleep(s):
            slept.append(s)
            self.mono += s
            during()
        with mock.patch.object(tick, "sleep", sleep):
            code, got = self.call("wait", "--seconds", str(seconds))
        return got, sum(slept)

    def test_it_waits_and_never_longer_than_one_call_may(self):
        self.assertEqual(self.wait(30), ({"state": "done", "left": 0}, 30))
        got, slept = self.wait(700)
        self.assertEqual((got, slept), ({"state": "waiting", "left": 160}, 540))

    def test_it_returns_for_an_exit_request_or_for_lost_tokens(self):
        got, slept = self.wait(300, lambda: self.state.write(REQUEST, {"schema": 1, "id": "x", "commit": "c"}))
        self.assertEqual((got["state"], slept <= 10), ("done", True))
        self.state.remove(REQUEST)
        got, slept = self.wait(300, lambda: self.state.write_text("nonce", "f" * 32))
        self.assertEqual((got["state"], slept <= 10), ("leave", True))


class LeadTests(RunCase):
    def setUp(self):
        super().setUp()
        self.state, self.mono = State(self.home), 1000.0
        clock = lambda: self.mono
        renewal = Renewal(self.mine, HolderClock(480, clock), LeaseObserver(900, clock), interval_s=120, stuck_s=5400,
                          monotonic=clock)
        self.out = False
        self.lead = lead.Lead(self.state, self.mine, renewal, token=lambda: TOKEN, boot=lambda: "b", monotonic=clock, out=lambda: self.out)

    def shown(self):
        return {k: v for k, v in self.state.read("lease").items() if k in ("holds", "claimable")}

    def step(self, after=130):
        self.mono += after
        return self.lead.step()

    def test_a_conductor_that_ticks_renews_and_says_that_it_holds(self):
        ticks.write(self.state, ticks.Ticks(TOKEN, 1, "b", self.mono))
        self.assertIsNone(self.step())
        self.assertEqual(self.shown(), {"holds": True, "claimable": None})
        self.assertEqual(self.mine.lease().sequence > 0, True)

    def test_one_that_is_out_does_not(self):
        ticks.write(self.state, ticks.Ticks(TOKEN, 1, "b", self.mono))
        self.step()
        at = self.mine.lease().sequence
        self.assertTrue(self.lead.holds())
        self.out = True
        self.assertFalse(self.lead.holds())              # at once, and not when the lease runs out
        self.step()
        self.assertEqual((self.shown()["holds"], self.mine.lease().sequence), (False, at))

    def test_one_that_does_nothing_does_not(self):
        self.step()
        self.assertEqual(self.shown(), {"holds": False, "claimable": None})

    def test_the_role_ends_with_the_safety_window_and_not_before(self):
        ticks.write(self.state, ticks.Ticks(TOKEN, 1, "b", self.mono))
        self.step()
        ticks.write(self.state, ticks.Ticks(TOKEN, 1, "b", self.mono, True, True))
        self.step(479)
        self.assertTrue(self.shown()["holds"])
        self.step(1)
        self.assertFalse(self.shown()["holds"])

    def test_another_hosts_silence_is_claimable_after_the_window(self):
        other = self.joined(OTHER)
        L.claim(other, 1)
        for _ in range(9):
            self.step(100)
            self.assertIsNone(self.shown()["claimable"])
        for _ in range(2):
            self.step(130)
        self.assertEqual(self.shown()["claimable"], [2, 0])

    def test_the_facts_are_the_sessions_own(self):
        f = self.lead.facts()
        self.assertEqual((f.tick_age_s, f.declared_left_s, f.state_change_age_s, f.assignable, f.unassigned_at_tick),
                         (None, None, None, False, False))
        ticks.write(self.state, ticks.Ticks(TOKEN, 2, "b", 990.0, True, True, ticks.Doing("own-build", "i", 900.0, 1600.0)))
        f = self.lead.facts()
        self.assertEqual((f.tick_age_s, f.declared_left_s, f.declared_kind, f.assignable, f.unassigned_at_tick),
                         (10.0, 600.0, "own-build", True, True))
        ticks.write(self.state, ticks.Ticks(TOKEN, 2, "another boot", 990.0))
        self.assertIsNone(self.lead.facts().tick_age_s)

    def test_a_record_that_changed_a_state_has_an_age_and_no_other_has(self):
        self.mine.append("item", {"item": "old"})
        self.lead.facts()                                    # what was there before is of no age
        self.mono += 50
        self.mine.append("retry-requested", {"target": "x"})
        self.assertIsNone(self.lead.facts().state_change_age_s)
        self.mine.append("item", {"item": "item-1", "state": "gated"})
        self.assertEqual(self.lead.facts().state_change_age_s, 0)
        self.mono += 70
        self.assertEqual(self.lead.facts().state_change_age_s, 70)

    def test_an_unreachable_ledger_is_told(self):
        self.remote.rename(self.tmp / "away.git")
        self.assertIn("unreachable", self.step())
        self.assertIs(self.step(60), SAME)           # between two looks nothing is known to be better
        (self.tmp / "away.git").rename(self.remote)
        self.assertIsNone(self.step(60))


class CycleExitTests(CycleCase):
    def test_a_session_that_wrote_its_exit_record_is_ended(self):
        main = self.running()
        exits.write(self.state, exits.ExitRecord(main.token, 0, "", True, 3, None))
        self.assertEqual(self.once(), Phase("running"))
        self.assertFalse(self.fake.sessions[0].running)
        self.assertEqual(len(self.fake.sessions), 2)

    def test_one_that_will_not_end_stays_and_no_other_starts(self):
        main = self.running()
        exits.write(self.state, exits.ExitRecord(main.token, 0, "", True, 3, None))
        self.fake.unstoppable = self.unkillable = True
        for _ in range(3):
            self.assertEqual(self.once(), Phase("running"))
        self.assertEqual(len(self.fake.sessions), 1)


if __name__ == "__main__":
    unittest.main()
