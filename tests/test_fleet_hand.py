import contextlib
import io
import json
from unittest import mock
import unittest
from datetime import datetime, timedelta, timezone

from tests import support
from tests.control_support import VERSION_ONE, host
from tests.test_effects_run import DOCS, HOST, REPO, TokenCase

from commands import retire
from fleet import hand
from fleet.verdicts import Verdict
from ledger import lease as L
from ledger.control import DEFAULT_CONSTANTS as C
from ledger.store import PushOutcome
from obligations import named
from supervisor.cycle import SAME
from supervisor.plan import VALUES

MAC, WSL, LINUX, SPARE, LINUX2 = "vadgr-macos-01", "vadgr-wsl-01", "vadgr-linux-01", "vadgr-win-02", "vadgr-linux-02"
NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
FLEET = {**VERSION_ONE, "machines": [*VERSION_ONE["machines"], {"machine_id": "m3"}],
         "hosts": [*VERSION_ONE["hosts"], host(SPARE, "m3", "windows", (20000, 20099), role="backup"),
                   host(LINUX2, "m3", "linux", (20100, 20199), role="backup", hostname="M3-GUEST")]}
ROWS = FLEET["hosts"]
ALIVE = {h["host_id"]: Verdict("idle", "") for h in ROWS if h["host_id"] != HOST}


class HandCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.owner_writes("hosts.json", json.dumps(FLEET), "a larger fleet")
        self.clones = {}
        for h in (MAC, WSL, LINUX, SPARE, LINUX2):
            self.state(h, "admitted")
        self.mine.append("setup", {"state": "admitted", "reason": ""})
        self.mine.push()
        self.when = NOW
        self.holds, self.halt = True, None
        self.hand = hand.Hand(self.mine, self.view(), constants=lambda: C, holds=lambda: self.holds, date=lambda: self.when)

    def of(self, name):
        if name not in self.clones:
            self.clones[name] = self.joined(name)
        return self.clones[name]

    def state(self, name, state):
        self.of(name).append("setup", {"state": state, "reason": ""})
        self.of(name).push()

    def step(self, *dead, **verdicts):
        found = {**ALIVE, **{h: Verdict("dead", "gone") for h in dead}, **verdicts}
        return self.hand.step({h: v for h, v in found.items() if v is not None})

    def holders(self, item="item-1"):
        rows = [r.body for r in self.mine.records(HOST) if r.kind == "assignment" and r.body["item"] == item]
        return [(b["host"], b["epoch"]) for b in rows]

    def kept(self, kind):
        return [r.body for r in self.mine.records(HOST) if r.kind == kind]


class ItemTests(HandCase):
    def test_an_item_of_a_dead_host_is_given_to_a_live_one_once(self):
        self.assign(host=MAC, epoch=3)
        self.step(MAC)
        self.step(MAC)
        ((_, _), (new, epoch)) = self.holders()
        self.assertEqual(epoch, 4)
        self.assertIn(new, (HOST, SPARE, LINUX, LINUX2))
        (_, body) = [r.body for r in self.mine.records(HOST) if r.kind == "assignment"]
        self.assertEqual(body["repos"], [REPO, DOCS])

    def test_the_new_epoch_has_the_values_of_the_item(self):
        self.assign(host=MAC, epoch=3)
        self.step(MAC)
        (old, new) = [r.body for r in self.mine.records(HOST) if r.kind == "assignment"]
        self.assertEqual({k: new[k] for k in VALUES}, {k: old[k] for k in VALUES})

    def test_an_item_of_a_hiding_host_is_given_away_as_a_dead_ones(self):
        self.assign(host=MAC, epoch=3)
        self.step(**{MAC: Verdict("hiding", "it does not count its time")})
        self.assertEqual([epoch for _, epoch in self.holders()], [3, 4])

    def test_a_record_that_cannot_be_read_stops_no_other_reassignment(self):
        self.assign(host=MAC, epoch=3)
        self.of(LINUX).append("obligation", {"host": LINUX, "item": "item-1"})       # no head, no platform: not whole
        self.of(LINUX).push()
        self.assertIsNone(self.step(MAC, LINUX))
        self.assertEqual([epoch for _, epoch in self.holders()], [3, 4])

    def test_a_live_host_keeps_its_item(self):
        self.assign(host=MAC, epoch=3)
        for verdict in ("idle", "healthy", "stuck", "away", "unknown"):
            self.step(**{MAC: Verdict(verdict, "")})
        self.assertEqual(self.holders(), [(MAC, 3)])

    def test_a_host_that_was_not_judged_keeps_its_item(self):
        self.assign(host=MAC, epoch=3)
        self.step(**{MAC: None})
        self.assertEqual(self.holders(), [(MAC, 3)])

    def test_never_to_a_host_that_cannot_take_it(self):
        self.assign(host=MAC, epoch=3)
        self.state(SPARE, "waiting")                                        # not admitted
        self.of(LINUX).append("stop", {"stop": "owner", "state": "set", "until": None, "reason": "x"})
        self.of(LINUX).push()
        self.of(LINUX2).append("stop", {"stop": "cannot-start", "state": "set", "until": None, "reason": "x"})
        self.of(LINUX2).push()
        self.mine.append("stop", {"stop": "budget", "state": "set", "until": None, "reason": "x"})
        self.mine.push()
        self.step(MAC)                                                      # only WSL is left, and it compiles nothing
        self.assertEqual(self.holders(), [(MAC, 3)])

    def test_never_to_a_retired_host_also_when_it_conducts(self):
        self.assign(host=MAC, epoch=3)
        for name in (HOST, LINUX, LINUX2):
            L.conductor_record(self.mine, "retirement", {"host": name, "reason": "x", "by": "owner"})
        self.step(MAC)
        self.assertEqual(self.holders(), [(MAC, 3), (SPARE, 4)])

    def test_a_stop_that_was_cleared_stops_nothing(self):
        self.assign(host=MAC, epoch=3)
        for name in (LINUX, LINUX2, SPARE):
            for state in ("set", "cleared"):
                self.of(name).append("stop", {"stop": "owner", "state": state, "until": None, "reason": "x"})
            self.of(name).push()
        self.step(MAC)
        self.assertEqual(len(self.holders()), 2)

    def test_to_the_one_that_holds_the_least(self):
        self.assign(host=MAC, epoch=1)
        for n, name in enumerate((HOST, LINUX, SPARE)):
            self.assign(item=f"item-{n + 2}", host=name, epoch=1)
        self.step(MAC)
        self.assertEqual(self.holders()[-1], (LINUX2, 2))

    def test_a_closed_item_is_nobodys(self):
        self.assign(host=MAC, epoch=1)
        self.mine.append("item", {"item": "item-1", "epoch": 1, "state": "closed", "head": "", "from": "", "why": "", "phase": 0, "iteration": 1,
                                  "repo": REPO, "minor": "0.9.9"})
        self.mine.push()
        self.step(MAC)
        self.assertEqual(self.holders(), [(MAC, 1)])

    def test_a_host_that_the_map_no_longer_names_is_gone_at_once(self):
        self.assign(host=MAC, epoch=1)
        self.owner_writes("hosts.json", json.dumps({**FLEET, "phone_bridge_machine": "m3", "machines": [m for m in FLEET["machines"] if m["machine_id"] != "m2"],
                                                    "hosts": [h for h in ROWS if h["host_id"] != MAC]}), "less")
        self.step()
        self.assertEqual(len(self.holders()), 2)

    def test_not_under_halt_and_not_without_the_role(self):
        self.assign(host=MAC, epoch=1)
        self.holds = False
        self.step(MAC)
        self.holds = True
        self.owner_writes("HALT", "", "stop all")
        self.step(MAC)
        self.assertEqual(self.holders(), [(MAC, 1)])

    def test_an_unreachable_ledger_gives_nothing(self):
        self.assign(host=MAC, epoch=1)
        self.remote.rename(self.tmp / "away.git")
        self.assertTrue(self.step(MAC))
        self.assertEqual(self.holders(), [(MAC, 1)])


class UnreadItemTests(HandCase):
    def test_an_item_record_that_cannot_be_read_stops_no_other_hand_over(self):
        self.assign(host=MAC, epoch=3)
        self.assign(item="item-2", host=SPARE, epoch=1)
        self.of(SPARE).append("item", {"item": "item-2", "epoch": 1, "state": "paused", "head": "", "from": "", "why": "",
                                       "phase": 4, "iteration": 2, "repo": REPO, "minor": "0.1.0"})
        self.of(SPARE).push()
        self.assertIsNone(self.step(MAC))
        self.assertEqual(len(self.holders()), 2)
        self.assertEqual(self.holders("item-2"), [(SPARE, 1)])


class AskedTests(HandCase):
    def ask(self, host_id=LINUX, platform="linux", what="cells", kind="obligation", item="item-1", **more):
        body = {"item": item, "epoch": 3, "head": "a" * 40, "qualified": "q", "what": what, "host": host_id, "repo": REPO, "branch": "b", **more}
        if kind == "obligation":
            body |= {"platform": platform, "parts": ["A"], "why": "w"}
        self.mine.append(kind, body)
        self.mine.push()
        (record,) = [r for r in self.mine.records(HOST) if r.kind == kind and r.body == body]
        return named.name_of(record)

    def records(self):
        return [*self.mine.records(HOST), *(r for h in self.clones.values() for r in h.records(h.host_id))]

    def asked(self, name):
        return [(a.id, a.body["what"]) for a in named.named(self.records(), name) if a.left]

    def setUp(self):
        super().setUp()
        self.assign()

    def test_what_a_dead_host_owes_goes_to_another_of_its_platform(self):
        name = self.ask()
        archive = self.ask(what="wsl-archive")
        self.step(LINUX)
        self.step(LINUX)
        self.assertEqual((self.asked(LINUX), set(self.asked(LINUX2))), ([], {(name, "cells"), (archive, "wsl-archive")}))
        self.assertEqual(len([b for b in self.kept("judgement") if b["what"] == "reassign"]), 2)

    def test_a_record_that_nobody_can_read_stops_no_reassignment(self):
        import json
        from ledger.records import Record
        name = self.ask()
        unread = Record.from_line(json.dumps({"schema": 9, "kind": "obligation", "host": WSL, "id": "u", "at": "2026-12-01T00:00:00Z",
                                              "body": {}}))
        real = self.hand._records
        with mock.patch.object(self.hand, "_records", lambda: [*real(), unread]):
            self.assertIsNone(self.step(LINUX))
        self.assertEqual(self.asked(LINUX2), [(name, "cells")])

    def test_what_the_owner_needs_is_one_record_while_it_does_not_change(self):
        self.hand.tell(["machine m2 is gone"])
        self.hand.tell(["machine m2 is gone"])
        self.hand.tell([])
        self.assertEqual([b["lines"] for b in self.kept("judgement") if b["what"] == "needs-you"], [["machine m2 is gone"], []])

    def test_each_new_line_is_raised_once_and_again_when_it_comes_back(self):
        raised = []
        self.hand.raise_it = lambda condition, why: raised.append(condition)
        for lines in (["a"], ["a"], ["a", "b"], ["b"], ["a", "b"]):
            self.hand.tell(lines)
        self.assertEqual(raised, ["a", "b", "a"])

    def test_a_line_that_could_not_be_raised_is_tried_again_while_it_stands(self):
        raised, broken = [], [True]

        def raise_it(condition, why):
            if broken[0]:
                raise RuntimeError("offline")
            raised.append(condition)
        self.hand.raise_it = raise_it
        self.hand.tell(["a", "b"])
        self.assertEqual([b["lines"] for b in self.kept("judgement") if b["what"] == "needs-you"], [["a", "b"]])
        broken[0] = False
        self.hand.tell(["b"])
        self.hand.tell(["b"])
        self.assertEqual(raised, ["b"])

    def test_another_conductor_raises_nothing_that_was_told(self):
        self.hand.tell(["a"])
        raised = []
        new = hand.Hand(self.mine, self.view(), constants=lambda: C, holds=lambda: True, date=lambda: self.when,
                        raise_it=lambda condition, why: raised.append(condition))
        new.tell(["a"])
        self.assertEqual(raised, [])

    def test_what_a_host_out_of_the_map_said_is_not_what_the_owner_sees(self):
        # status reads the hosts of the map only, and so does the hand.
        from ledger.records import Record
        said = Record(id="z", host="vadgr-zzz-01", kind="judgement", at="2026-12-01T00:00:00Z",
                      body={"what": "needs-you", "lines": ["machine m2 is gone"], "lease": [99, 99]})
        real = self.hand._records
        with mock.patch.object(self.hand, "_records", lambda: [*real(), said]):
            self.hand.tell(["machine m2 is gone"])
        self.assertEqual([b["lines"] for b in self.kept("judgement") if b["what"] == "needs-you"], [["machine m2 is gone"]])

    def test_with_no_other_of_the_platform_it_stays(self):
        name = self.ask(MAC, "macos")
        self.step(MAC)
        self.assertEqual(self.asked(MAC), [(name, "cells")])
        self.assertEqual(self.kept("judgement"), [])                 # it may still come back

    def test_a_review_goes_to_a_host_of_a_machine_that_is_not_the_assignees(self):
        name = self.ask(MAC, what="code-review", kind="request")
        self.step(MAC)
        ((new,),) = [[h for h in (SPARE, LINUX2, LINUX, WSL) if self.asked(h)]]
        self.assertIn(new, (SPARE, LINUX2))
        self.assertEqual(self.asked(new), [(name, "code-review")])

    def test_what_the_conductor_must_approve_goes_to_the_one_that_conducts_now(self):
        self.ask(MAC, what="approval", kind="request", exclusions=[["CU", "wsl", "it has no window"]])
        cells = self.ask()                                                   # what else a host that is alive was asked for stays
        for dead in ((), (), (MAC,)):                                        # also while the one that conducted before is alive
            self.step(*dead)
            self.assertEqual([h for h in (HOST, MAC, SPARE, LINUX2, LINUX, WSL) if self.asked(h)], [HOST, LINUX])
            self.assertEqual(self.asked(LINUX), [(cells, "cells")])
        self.assertEqual(len([b for b in self.kept("judgement") if b["what"] == "reassign"]), 1)

    def test_it_comes_back_to_nobody(self):
        self.ask()
        self.step(LINUX)
        self.step()
        self.assertEqual(self.asked(LINUX), [])

    def test_the_second_one_may_die_too(self):
        name = self.ask()
        self.step(LINUX)
        self.step(LINUX2)
        self.assertEqual(self.asked(LINUX), [(name, "cells")])

    def test_what_is_answered_is_left_alone(self):
        self.ask(what="wsl-archive")
        self.of(LINUX).append("archive", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": "q", "name": "n", "place": "p", "sha256": "s",
                                          "size": 1})
        self.of(LINUX).push()
        self.step(LINUX)
        self.assertEqual([b for b in self.kept("judgement") if b["what"] == "reassign"], [])


class RetireTests(HandCase):
    def dead_since(self, days):
        date = (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        L.conductor_record(self.mine, "first-dead", {"host": MAC, "state": "open", "date": date, "why": "x", "ticks": 0, "by": "heartbeat"})

    def test_after_the_window_of_dead(self):
        self.dead_since(6)
        self.step(MAC)
        self.assertEqual(self.kept("retirement"), [])
        self.when += timedelta(days=1)
        self.step(MAC)
        self.step(MAC)
        self.assertEqual([(b["host"], b["by"]) for b in self.kept("retirement")], [(MAC, "conductor")])

    def test_only_one_that_is_dead_now(self):
        self.dead_since(30)
        self.step(**{MAC: Verdict("away", "")})
        self.assertEqual(self.kept("retirement"), [])

    def test_without_a_date_it_is_not(self):
        self.dead_since(30)
        self.when = None
        self.step(MAC)
        self.assertEqual(self.kept("retirement"), [])

    def test_a_retired_host_holds_and_owes_nothing(self):
        self.assign(host=MAC, epoch=1)
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "x", "by": "owner"})
        self.step(**{MAC: None})
        self.assertEqual(len(self.holders()), 2)

    def test_a_platform_with_no_host_is_a_line_while_that_lasts_and_its_cells_stay(self):
        self.assertEqual(self.hand.without, [])
        self.assign()
        self.mine.append("obligation", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": "q", "what": "cells", "host": MAC, "repo": REPO,
                                        "branch": "b", "platform": "macos", "parts": ["A"], "why": "w"})
        self.mine.push()
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "x", "by": "owner"})
        for _ in range(2):
            self.step(**{MAC: None})
            self.assertEqual(self.hand.without, ["no host for macos: item-1"])
        self.assertEqual(self.kept("judgement"), [])
        with mock.patch.object(self.hand, "_other", lambda *a: LINUX):
            self.step(**{MAC: None})
        self.assertEqual(self.hand.without, [])

    def test_a_host_that_was_never_set_up_has_no_work_and_the_owner_is_told_at_once(self):
        new = "vadgr-win-03"
        rows = [*ROWS, host(new, "m9", "windows", (20000, 20099), role="backup", hostname="M9")]
        self.owner_writes("hosts.json", json.dumps({**FLEET, "machines": [*FLEET["machines"], {"machine_id": "m9"}], "hosts": rows}), "one more")
        self.assign()
        for name, platform in ((new, "windows"), ("", "macos")):        # the other one is on no map at all
            self.mine.append("obligation", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": "q", "what": "cells", "host": name, "repo": REPO,
                                            "branch": "b", "platform": platform, "parts": ["A"], "why": "w"})
        self.mine.push()
        with mock.patch.object(self.hand, "_able", lambda *a: []):
            self.step()
        self.assertEqual(self.hand.without, ["no host for macos: item-1", "no host for windows: item-1"])
        self.step()                                                     # and a host of it takes them once there is one
        self.assertEqual((self.hand.without, sorted(b["host"] for b in self.kept("judgement") if b["what"] == "reassign")), ([], [MAC, HOST]))

    def test_under_halt_it_did_not_look_and_without_the_role_it_says_nothing(self):
        with mock.patch.object(hand.LedgerView, "halted", lambda view: "HALT"):
            self.assertIs(self.step(), SAME)
        self.holds = False
        self.assertIsNone(self.step())

    def test_the_owners_request_is_done_at_once(self):
        self.of(LINUX).append("retire-request", {"host": MAC, "reason": "sold"})
        self.of(LINUX).push()
        self.step()
        self.step()
        (asked,) = [r.id for r in self.of(LINUX).records(LINUX) if r.kind == "retire-request"]
        self.assertEqual(self.kept("retirement"), [{"host": MAC, "reason": "sold", "by": "owner", "request": asked, "lease": [1, 1]}])

    def test_the_conductor_retires_itself_when_the_owner_asks(self):
        # What it owed goes to another host by the hand of the next conductor.
        self.of(LINUX).append("retire-request", {"host": HOST, "reason": "sold"})
        self.of(LINUX).push()
        self.step()
        self.step()
        self.assertEqual([(b["host"], b["by"]) for b in self.kept("retirement")], [(HOST, "owner")])

    def test_a_request_for_no_host_does_nothing(self):
        for name in ("vadgr-none-01", 5):
            self.of(LINUX).append("retire-request", {"host": name, "reason": "x"})
        self.of(LINUX).push()
        self.step()
        self.assertEqual(self.kept("retirement"), [])


class CommandTests(HandCase):
    def run_it(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = retire.main([*argv, "--home", str(self.home)])
        return code, out.getvalue().strip()

    def test_it_records_a_request_and_touches_no_lease(self):
        before = self.mine.lease()
        self.assertEqual(self.run_it(MAC, "the disk is gone"), (0, "asked: the conductor retires vadgr-macos-01"))
        self.assertEqual(self.kept("retire-request"), [{"host": MAC, "reason": "the disk is gone"}])
        self.assertEqual(self.mine.lease(), before)

    def test_a_request_that_cannot_be_read_is_none(self):
        support.unreadable(self.mine, "retire-request", {"host": MAC, "reason": "gone"})
        self.run_it(MAC, "gone")
        self.assertEqual(len(self.kept("retire-request")), 2)

    def test_typed_twice_it_is_retired_once(self):
        for _ in range(2):
            self.assertEqual(self.run_it(MAC, "gone")[0], 0)
        self.step()
        self.assertEqual(len(self.kept("retirement")), 1)

    def test_what_is_typed_of_a_retired_host_is_recorded(self):
        """An admission may run on it now, and this word is newer than that one."""
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "x", "by": "conductor"})
        for _ in range(2):
            self.assertEqual(self.run_it(MAC, "gone"), (0, "asked again: vadgr-macos-01 is retired already"))
        self.assertEqual(self.kept("retire-request"), [{"host": MAC, "reason": "gone"}] * 2)
        self.step()
        self.assertEqual(len(self.kept("retirement")), 1)

    def test_a_host_that_is_not_there_or_no_reason(self):
        self.assertEqual(self.run_it("vadgr-none-01", "gone")[0], 1)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_it(MAC, " ")


class StalledTests(HandCase):
    def test_the_hand_stops_at_the_first_record_the_ledger_did_not_take(self):
        self.assign(host=MAC, epoch=3)
        self.assign(item="item-2", host=MAC, epoch=1)
        calls = []

        def waits(ledger, kind, body):
            calls.append(kind)
            L.write_conductor_record(ledger, kind, body)
            return PushOutcome.PENDING
        with mock.patch.object(hand.L, "conductor_record", waits):
            why = self.step(MAC)
        self.assertEqual(calls, ["assignment"])
        self.assertIn("pending", why or "")


if __name__ == "__main__":
    unittest.main()
