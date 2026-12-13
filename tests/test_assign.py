"""The conductor gives the next minor of the plan to a host, and says once when there is none."""
import contextlib
import io
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from tests import support
from tests.test_effects_run import HOST, OTHER, TokenCase
from tests.test_verify_mode import it

from commands.machine_lock import host_platform
from effects.runner import Result
from gates.desk import Unjudged
from gates.mode import Now
from ledger import lease as L
from ledger.store import PushOutcome
from supervisor import assign, machine as M, plan as P
from supervisor.state import State
from verify.control import RECORDED
from verify.mode import Facts, open_iteration

TOKEN, DOCS, WSL = "a" * 32, "ORG/docs", "vadgr-wsl-01"
SETTINGS = {"schema": 1, "owner": "TheOwner", "docs": DOCS, "store": "ORG/store", "skill": "ORG/skill",
            "products": ["ORG/vadgr", "ORG/vadgr-mobile"]}
FIRST = it(9, 1, vadgr=["1.0.0", "1.1.0"])
SECOND = it(9, 2, vadgr_mobile=["0.5.0"])


class AssignCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.entry()
        self.order, self.released, self.unread, self.issues, self.texts, self.made = [FIRST, SECOND], set(), "", [], [], "done"
        self.lease(holds=True)
        self.admit(self.mine)
        self.set_products()

        class Runner:
            def perform(_, kind, fields, reason, claim):
                self.issues.append((kind, fields["title"]))
                self.texts.append(fields["body"])
                return Result(self.made, "no network", "k")

        def current(home, view, api, now):
            if self.unread:
                raise Unjudged(self.unread)
            facts = Facts((), {key: "2027-01-01T00:00:00Z" for key in self.released})
            return Now(self.order, facts, {}, 0, open_iteration(self.order, facts))
        for name, value in (("monotonic", lambda: 1000.0), ("current", current), ("runner_of", lambda *a: Runner()),
                            ("github_time", lambda api: datetime(2027, 1, 2, tzinfo=timezone.utc))):
            patch = mock.patch.object(assign, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def set_products(self, *products):
        self.owner_writes("authority/settings.json", json.dumps({**SETTINGS, "products": list(products) or SETTINGS["products"],
                                                                 "recorded": {k: "2026-12-01" for k in RECORDED}}), "settings")

    def admit(self, ledger, state="admitted"):
        ledger.append("setup", {"state": state})
        ledger.push()

    def lease(self, **kw):
        State(self.home).write("lease", {"schema": 1, "boot": M.boot_id(host_platform()), "mono": 1000.0, "holds": False,
                                         "claimable": None, **kw})

    def call(self, *argv, token=TOKEN, how="--next"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = assign.main([how, *argv, "--nonce", self.nonce, "--token", token, "--home", str(self.home)])
        got = json.loads(out.getvalue())
        self.assertEqual(code, 1 if got["state"] == "refused" else 0)
        return got

    def bodies(self, kind, what=None):
        view = self.view()
        view.refresh()
        # Without its place in the lease, which every conductor record carries.
        return [{k: v for k, v in r.body.items() if k != "lease"} for r in view.records(HOST)
                if r.kind == kind and (what is None or r.body.get("what") == what)]


class NextTests(AssignCase):
    def test_each_call_gives_the_next_free_minor(self):
        values = {"phase": 9, "iteration": 1, "repo": "ORG/vadgr", "minor": "1.0.0"}
        self.assertEqual(self.call(), {"state": "assigned", "item": "vadgr-1.0.0", "epoch": 1, "host": HOST, **values,
                                       "free": ["vadgr-1.1.0"], "astray": []})
        self.assertEqual(self.bodies("assignment"), [{"item": "vadgr-1.0.0", "host": HOST, "epoch": 1,
                                                      "repos": ["ORG/vadgr", DOCS], **values}])
        got = self.call()
        self.assertEqual((got["item"], got["free"]), ("vadgr-1.1.0", []))
        self.assertEqual(self.call(), {"state": "none", "iteration": "9.1", "held": {"vadgr-1.0.0": HOST, "vadgr-1.1.0": HOST}, "astray": []})
        self.assertEqual(len(self.bodies("assignment")), 2)

    def test_the_next_iteration_after_the_last_release(self):
        self.released = {("vadgr", "1.0.0")}
        self.assertEqual(self.call()["item"], "vadgr-1.1.0")
        self.released.add(("vadgr", "1.1.0"))
        self.mine.append("item", {"item": "vadgr-1.1.0", "epoch": 1, "state": "merged", "head": "", "from": "", "why": "", "phase": 9,
                                  "iteration": 1, "repo": "ORG/vadgr", "minor": "1.1.0"})
        self.mine.push()
        got = self.call()
        self.assertEqual((got["item"], got["iteration"], got["astray"]), ("vadgr-mobile-0.5.0", 2, []))

    def test_what_cannot_be_read_is_refused(self):
        self.unread = "the release v1.0.0 of ORG/vadgr: 502"
        self.assertIn("502", self.call()["why"])
        self.unread = ""
        with mock.patch.object(assign, "github_time", lambda api: None):
            self.assertEqual(self.call()["state"], "refused")
        self.assertEqual(self.bodies("assignment"), [])

    def test_without_the_role_or_the_session_or_under_halt_nothing_is_assigned(self):
        self.assertEqual(self.call(token="f" * 32)["state"], "refused")
        self.lease(holds=False)
        self.assertEqual(self.call()["state"], "refused")
        self.lease(holds=True)
        self.owner_writes("HALT", "", "stop all")
        self.assertIn("stop all", self.call()["why"])
        self.assertEqual(self.bodies("assignment"), [])

    def test_a_host_that_lost_the_lease_assigns_nothing(self):
        L.claim(self.joined(OTHER), 1)
        self.assertEqual(self.call()["state"], "refused")
        self.assertEqual(self.bodies("assignment"), [])

    def unpushed(self):
        """Nothing that this host writes gets out."""
        return mock.patch.object(type(self.mine), "push", lambda ledger: PushOutcome.PENDING)

    def test_what_was_not_pushed_is_given_to_nobody_else(self):
        self.admit(self.joined(OTHER))
        with self.unpushed():
            self.assertIn("pending", self.call()["why"])
        got = self.call("--host", OTHER)
        self.assertEqual((got["item"], got["host"]), ("vadgr-1.1.0", OTHER))
        self.assertEqual([(b["item"], b["host"]) for b in self.bodies("assignment")], [("vadgr-1.0.0", HOST), ("vadgr-1.1.0", OTHER)])

    def test_it_is_chosen_and_written_under_one_lock(self):
        hosts, held, opened = [], set(), assign.H.opened

        def looking(name, real):
            def looked(*a):
                held.add((name, hosts[-1].ledger.lock._depth))
                return real(*a)
            return mock.patch.object(assign.P, name, looked)

        def opening(home):
            host, code = opened(home)
            hosts.append(host)
            return host, code
        with mock.patch.object(assign.H, "opened", opening), looking("minors", P.minors), looking("told", P.told):
            self.assertEqual(self.call()["state"], "assigned")
        self.assertEqual(held, {("minors", 1), ("told", 1)})

    def test_an_unreachable_ledger_assigns_nothing(self):
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.call()["state"], "refused")

    def test_an_assignment_that_cannot_be_read_holds_its_minor(self):
        support.unreadable(self.mine, "assignment", {"item": "vadgr-1.0.0", "host": OTHER, "epoch": 9})
        self.assertEqual(self.call()["item"], "vadgr-1.1.0")
        self.assertEqual(self.call()["held"], {"vadgr-1.0.0": "?", "vadgr-1.1.0": HOST})


class CheckTests(AssignCase):
    def due(self, conducts=True, mono=1000.0):
        from supervisor import tick
        session = mock.Mock(state=State(self.home), boot=M.boot_id(host_platform()), constants={"reprobe_interval_s": 3600})
        with mock.patch.object(tick, "monotonic", lambda: mono):
            return tick._plan_due(session, conducts)

    def test_it_tells_and_gives_nothing(self):
        self.assertEqual(self.call(how="--check"), {"state": "free", "iteration": "9.1", "free": ["vadgr-1.0.0", "vadgr-1.1.0"], "astray": []})
        self.assertEqual(self.bodies("assignment"), [])
        self.order = []
        self.assertEqual((self.call(how="--check")["state"], len(self.issues)), ("stopped", 1))

    def test_with_no_free_minor_it_answers_as_next_does(self):
        self.call()
        self.call()
        self.assertEqual(self.call(how="--check"), self.call())

    def test_it_names_no_host_and_needs_none_that_can_work(self):
        self.mine.append("stop", {"stop": "budget", "state": "set"})
        self.mine.push()
        self.assertEqual(self.call(how="--check")["state"], "free")
        for argv in (["--check", "--host", OTHER], ["--check", "--next"], []):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as got:
                assign.main([*argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
            self.assertEqual(got.exception.code, 2, argv)

    def test_it_is_due_for_the_conductor_once_in_each_interval(self):
        self.assertEqual((self.due(), self.due(conducts=False)), (True, False))
        for how in ("--check", "--next"):
            State(self.home).remove(P.READ)
            self.call(how=how)
            self.assertEqual((self.due(mono=4599.9), self.due(mono=4600.0)), (False, True), how)

    def test_after_a_restart_of_the_machine_or_a_reading_that_was_refused_it_is_due(self):
        self.unread = "502"
        self.call(how="--check")
        self.assertTrue(self.due())
        self.unread = ""
        self.call(how="--check")
        self.assertFalse(self.due())
        State(self.home).write(P.READ, {"schema": 1, "boot": "another", "mono": 1000.0})
        self.assertTrue(self.due())


class HostTests(AssignCase):
    def test_another_host_that_can_work(self):
        self.admit(self.joined(OTHER))
        got = self.call("--host", OTHER)
        self.assertEqual((got["host"], self.bodies("assignment")[0]["host"]), (OTHER, OTHER))

    def test_one_that_can_not(self):
        there = self.joined(OTHER)
        self.assertIn("not admitted", self.call("--host", OTHER)["why"])
        self.admit(there)
        there.append("stop", {"stop": "owner", "state": "set"})
        there.push()
        self.assertIn("owner stop", self.call("--host", OTHER)["why"])
        there.append("stop", {"stop": "owner", "state": "cleared"})
        there.push()
        L.conductor_record(self.mine, "retirement", {"host": OTHER, "reason": "r", "by": "owner"})
        self.assertIn("retired", self.call("--host", OTHER)["why"])
        self.admit(self.joined(WSL))
        self.assertIn("builds no package", self.call("--host", WSL)["why"])
        self.assertIn("host map", self.call("--host", "vadgr-win-09")["why"])
        self.assertEqual(self.bodies("assignment"), [])

    def test_this_host_is_judged_too(self):
        self.mine.append("stop", {"stop": "budget", "state": "set"})
        self.mine.push()
        self.assertIn("budget stop", self.call()["why"])


class StoppedTests(AssignCase):
    def judged(self):
        return [b["hash"] for b in self.bodies("judgement", "plan-stopped") if b["told"]]

    def test_a_plan_that_has_run_out_is_told_once(self):
        self.order = []
        for _ in range(2):
            got = self.call()
            self.assertEqual((got["state"], got["astray"]), ("stopped", []))
        self.assertEqual((self.issues, len(self.bodies("escalation")), len(self.judged())),
                         ([("issue", f"{HOST}: plan-stopped")], 1, 1))

    def test_a_repository_that_is_no_product(self):
        self.order = [it(9, 1, vadgr=["1.0.0"], vadgr_cloud=["0.1.0"])]
        self.assertIn("vadgr-cloud", self.call()["why"])
        self.assertEqual(self.bodies("assignment"), [])
        self.set_products(*SETTINGS["products"], "ORG/vadgr-cloud")
        self.assertEqual(self.call()["state"], "assigned")
        self.assertEqual(self.judged()[1:], [""])                 # nothing is wrong any more, and that is no issue
        self.assertEqual(len(self.issues), 1)

    def test_it_is_told_again_when_the_plan_or_the_products_changed(self):
        self.order = []
        self.call()
        self.set_products("ORG/vadgr")
        self.call()
        self.released, self.order = {("vadgr", "1.0.0"), ("vadgr", "1.1.0")}, [FIRST]
        self.call()
        self.assertEqual((len(self.issues), len(set(self.judged()))), (3, 3))
        # An issue is found again by its text, so another reading on the same day has another one.
        self.assertEqual(len(set(self.texts)), 3)

    def test_an_issue_that_was_not_made_is_tried_again_with_no_second_record(self):
        self.order, self.made = [], "refused"
        for _ in range(2):
            self.assertEqual(self.call()["issue"], "no network")
        self.assertEqual((len(self.issues), len(set(self.texts)), len(self.bodies("escalation")), self.judged()), (2, 1, 1, []))
        self.assertEqual([b["told"] for b in self.bodies("judgement", "plan-stopped")], [False])
        self.assertIsNotNone(State(self.home).read(P.READ))          # once in each interval, not in each tick
        self.made = "done"
        self.assertNotIn("issue", self.call())
        self.assertEqual((len(self.bodies("escalation")), len(self.judged())), (1, 1))

    def test_a_telling_that_was_not_pushed_is_not_told_again(self):
        self.order = []
        with mock.patch.object(type(self.mine), "push", lambda ledger: PushOutcome.PENDING):
            self.assertEqual(self.call()["state"], "refused")
        self.assertEqual(self.call()["state"], "stopped")
        self.mine.push()
        self.assertEqual((len(self.issues), len(self.bodies("escalation")), len(self.judged())), (1, 1, 1))

    def test_a_clock_that_is_behind_makes_no_second_record(self):
        there = self.joined(OTHER)
        L.claim(there, 1)
        with mock.patch("verify.records._utc_now", lambda: "2030-01-01T00:00:00Z"):
            L.conductor_record(there, "judgement", {"what": "plan-stopped", "hash": "another"})
        L.claim(self.mine, 2)
        self.order, self.made = [], "refused"
        for _ in range(2):
            self.call()
        self.assertEqual(len(self.bodies("escalation")), 1)

    def test_what_another_conductor_told_is_not_told_again(self):
        self.order = []
        self.call()
        untold, told = self.bodies("judgement", "plan-stopped")
        for body, issues in ((told, []), (untold, [("issue", f"{HOST}: plan-stopped")])):
            self.setUp()
            self.order = []
            there = self.joined(OTHER)
            L.claim(there, 1)
            L.conductor_record(there, "judgement", body)
            L.claim(self.mine, 2)
            self.assertEqual((self.call()["state"], self.issues), ("stopped", issues))
            self.assertEqual(self.bodies("escalation"), [])


class AstrayTests(AssignCase):
    def setUp(self):
        super().setUp()
        self.call()
        self.renamed, self.order = [it(9, 1, vadgr=["1.1.0"]), SECOND], [it(9, 1, vadgr=["1.1.0"]), SECOND]

    def judged(self):
        return [b["items"] for b in self.bodies("judgement", "plan-astray") if b["told"]]

    def test_it_is_told_once_and_the_other_minors_are_given(self):
        got = self.call()
        self.assertEqual((got["item"], got["astray"]), ("vadgr-1.1.0", ["vadgr-1.0.0"]))
        self.assertEqual(self.call()["astray"], ["vadgr-1.0.0"])
        self.assertEqual((self.issues, self.judged()), ([("issue", f"{HOST}: plan-astray")], [["vadgr-1.0.0"]]))

    def test_the_row_back_ends_it_and_the_same_set_later_is_told_again(self):
        self.call()
        self.order = [FIRST, SECOND]
        self.assertEqual(self.call()["astray"], [])
        self.assertEqual((len(self.issues), len(self.bodies("escalation")), self.judged()), (1, 1, [["vadgr-1.0.0"], []]))
        self.order = self.renamed
        self.call()
        self.assertEqual((len(self.issues), len(set(self.texts)), len(self.judged())), (2, 2, 3))      # on one day too

    def test_a_hand_over_of_it_is_no_new_telling(self):
        self.call()
        L.conductor_record(self.mine, "assignment", {"item": "vadgr-1.0.0", "host": OTHER, "epoch": 2, "repos": []})
        self.call()
        self.assertEqual((len(self.issues), len(self.judged())), (1, 1))

    def marks(self):
        from supervisor import tick
        view = self.view()
        view.refresh()
        return {a["item"]: a.get("astray", False) for a in tick._assignments(mock.Mock(**{"host.host_id": HOST}), view)}

    def test_it_is_marked_though_no_issue_can_be_made(self):
        self.made = "refused"
        self.assertEqual(self.call()["issue"], "no network")
        self.assertEqual(self.marks(), {"vadgr-1.0.0": True, "vadgr-1.1.0": False})

    def test_the_tick_marks_it_for_its_holder_until_the_row_is_back(self):
        marks = self.marks
        self.assertEqual(marks(), {"vadgr-1.0.0": False})
        self.call()
        self.assertEqual(marks(), {"vadgr-1.0.0": True, "vadgr-1.1.0": False})
        self.order = [FIRST, SECOND]
        self.call()
        self.assertEqual(marks(), {"vadgr-1.0.0": False, "vadgr-1.1.0": False})


if __name__ == "__main__":
    unittest.main()
