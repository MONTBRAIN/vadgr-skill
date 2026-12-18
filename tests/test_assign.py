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
from effects.kinds import key
from effects.runner import Result
from gates.desk import Unjudged
from gates.findings import still_open
from gates.mode import Now
from ledger import lease as L
from ledger.store import PushOutcome
from supervisor import assign, machine as M, plan as P
from supervisor.shipped import Shipped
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
        self.order, self.released, self.unread, self.issues, self.texts, self.keys, self.made = [FIRST, SECOND], set(), "", [], [], [], "done"
        self.shipped = {repo: Shipped(("v0.9.9",), frozenset(), ()) for repo in (*SETTINGS["products"], "ORG/vadgr-cloud")}
        self.lease(holds=True)
        self.admit(self.mine)
        self.set_products()

        class Runner:
            def perform(_, kind, fields, reason, claim):
                self.issues.append((kind, fields["title"]))
                self.texts.append(fields["body"])
                self.keys.append(key(kind, fields))
                return Result(self.made, "no network", "k")

        def current(home, view, api, now):
            if self.unread:
                raise Unjudged(self.unread)
            facts = Facts((), {key: "2027-01-01T00:00:00Z" for key in self.released})
            return Now(self.order, facts, {}, 0, open_iteration(self.order, facts))
        for name, value in (("monotonic", lambda: 1000.0), ("current", current), ("runner_of", lambda *a: Runner()),
                            ("shipped", lambda api, repo: self.shipped[repo]),
                            ("github_time", lambda api: datetime(2027, 1, 10, tzinfo=timezone.utc))):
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
        return mock.patch.object(type(self.mine), "push", lambda ledger, **kw: PushOutcome.PENDING)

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


A, B = "a" * 40, "b" * 40
PATCH = "patch-vadgr-1.0.1"
VALUES = {"phase": 9, "iteration": 1, "repo": "ORG/vadgr", "minor": "1.0.1"}


class PatchCase(AssignCase):
    """1.0.0 is released, 1.1.0 is open, and a revert waits on the default branch."""

    def setUp(self):
        super().setUp()
        self.released = {("vadgr", "1.0.0")}
        self.ship()
        self.defect("revert-a", f"revert:{A}")

    def ship(self, *waiting, tags=("v1.0.0",), after=(A, B), repo="ORG/vadgr"):
        self.shipped[repo] = Shipped(tuple(tags), frozenset(after), tuple(waiting))

    def defect(self, key, *sources, repo="vadgr", at="2027-01-02T00:00:00Z"):
        L.conductor_record(self.mine, "defect", {"key": key, "repo": repo, "minors": ["1.0.0"], "at": at, "weight": 1,
                                                 "kinds": [s.partition(":")[0] for s in sources], "sources": list(sources)})

    def named(self, kind="finding"):
        return [(b["item"], b["finding"]) for b in self.bodies(kind)]

    def items(self):
        return [b["item"] for b in self.bodies("assignment")]


class PatchTests(PatchCase):
    def test_a_defect_comes_before_a_minor(self):
        got = self.call()
        self.assertEqual(got, {"state": "assigned", "item": PATCH, "epoch": 1, "host": HOST, **VALUES, "finding": "revert-a", "astray": []})
        self.assertEqual(self.bodies("assignment"), [{"item": PATCH, "host": HOST, "epoch": 1, "repos": ["ORG/vadgr", DOCS], **VALUES}])
        (one,) = self.bodies("finding")
        self.assertEqual({k: one[k] for k in ("item", "epoch", "finding", "gate", "where")},
                         {"item": PATCH, "epoch": 1, "finding": "revert-a", "gate": "oracle", "where": "vadgr"})
        for said in ("revert", A, "2027-01-02T00:00:00Z"):
            self.assertIn(said, one["detail"])
        self.assertEqual(self.call()["item"], "vadgr-1.1.0")          # it is in hand

    def test_its_finding_is_one_that_the_item_must_close(self):
        self.call()
        view = self.view()
        view.refresh()
        self.assertEqual(still_open(view.all_records(), PATCH), ["revert-a"])

    def test_a_defect_is_given_when_the_plan_has_nothing_left(self):
        self.order, self.released = [FIRST], {("vadgr", "1.0.0"), ("vadgr", "1.1.0")}
        self.ship(tags=("v1.0.0", "v1.1.0"))
        self.assertEqual(self.call()["item"], "patch-vadgr-1.1.1")
        self.assertEqual(self.call()["state"], "stopped")

    def test_a_second_defect_is_added_to_the_open_patch(self):
        self.call()
        self.defect("revert-b", f"revert:{B}")
        got = self.call("--host", HOST)
        self.assertEqual((got["state"], got["item"], got["finding"]), ("added", PATCH, "revert-b"))
        self.assertNotIn("host", got)
        self.assertEqual((self.items(), self.named()), ([PATCH], [(PATCH, "revert-a"), (PATCH, "revert-b")]))

    def test_it_is_added_under_the_epoch_that_the_patch_has(self):
        L.conductor_record(self.mine, "assignment", {"item": PATCH, "host": OTHER, "epoch": 3, "repos": ["ORG/vadgr", DOCS], **VALUES})
        self.assertEqual(self.call()["epoch"], 3)
        self.assertEqual([b["epoch"] for b in self.bodies("finding")], [3])

    def test_the_oldest_one_first(self):
        self.defect("revert-b", f"revert:{B}", at="2027-01-01T00:00:00Z")
        self.assertEqual([self.call()["finding"] for _ in range(2)], ["revert-b", "revert-a"])

    def test_a_cut_after_the_assignment_leaves_the_defect_to_add(self):
        with mock.patch.object(type(self.mine), "append", side_effect=OSError("disk")):
            self.assertIn("disk", self.call()["why"])
        self.assertEqual((self.items(), self.named()), ([PATCH], []))
        self.assertEqual(self.call()["state"], "added")
        self.assertEqual((self.items(), self.named()), ([PATCH], [(PATCH, "revert-a")]))

    def test_an_assignment_that_was_not_pushed_gives_no_finding(self):
        real = L.conductor_record
        with mock.patch.object(L, "conductor_record", lambda ledger, kind, body: PushOutcome.PENDING if kind == "assignment" else real(ledger, kind, body)):
            self.assertIn("the ledger push is", self.call()["why"])
        self.assertEqual((self.items(), self.named()), ([], []))

    def test_a_version_of_the_plan_has_the_fix(self):
        self.order = [FIRST, it(9, 2, vadgr=["1.0.1"])]
        got = self.call()
        self.assertEqual((got["state"], got["item"]), ("added", "vadgr-1.0.1"))
        self.assertEqual((self.items(), self.named()), ([], [("vadgr-1.0.1", "revert-a")]))      # nobody has that minor yet

    def test_one_that_gets_nothing_holds_nothing(self):
        self.ship({"number": 5, "merged_at": "2027-01-09T00:00:00Z"})
        self.ship(repo="ORG/vadgr-mobile", tags=("v0.4.0",))
        self.order = [FIRST, it(9, 2, vadgr_mobile=["0.4.0", "0.5.0"])]
        self.defect("revert-m", f"revert:{A}", repo="vadgr-mobile", at="2027-01-05T00:00:00Z")
        self.defect("revert-x", f"revert:{A}", repo="elsewhere", at="2027-01-01T00:00:00Z")
        self.assertNotIn("revert-a", self.call(how="--check")["defects"])
        self.assertEqual(self.call()["item"], "patch-vadgr-mobile-0.4.1")
        self.assertEqual(self.call()["item"], "vadgr-1.1.0")
        self.assertEqual(self.issues, [])

    def test_what_a_release_holds_asks_for_nothing(self):
        self.ship(tags=("v1.0.0", "v1.0.1"), after=())
        self.assertEqual(self.call()["item"], "vadgr-1.1.0")
        self.ship(tags=("v1.0.0", "v1.0.1"))                          # a release that does not hold it
        self.assertEqual(self.call()["item"], "patch-vadgr-1.0.2")

    def test_one_of_an_astray_patch_is_given_again(self):
        self.call()
        self.ship(tags=("v1.0.0", "v1.0.1"))
        got = self.call()
        self.assertEqual((got["item"], got["astray"], got["finding"]), ("patch-vadgr-1.0.2", [PATCH], "revert-a"))
        self.assertEqual(self.named(), [(PATCH, "revert-a"), ("patch-vadgr-1.0.2", "revert-a")])

    def test_check_names_them_and_writes_nothing(self):
        got = self.call(how="--check")
        self.assertEqual((got["state"], got["defects"]), ("free", ["revert-a"]))
        self.assertNotIn("requests", got)
        self.assertEqual((self.items(), self.named()), ([], []))
        self.call()
        self.assertNotIn("defects", self.call(how="--check"))

    def test_a_host_that_takes_no_minor_takes_no_patch(self):
        self.joined(OTHER)
        self.assertIn("not admitted", self.call("--host", OTHER)["why"])
        self.admit(self.joined(WSL))
        self.assertIn("builds no package", self.call("--host", WSL)["why"])
        self.assertEqual((self.items(), self.named()), ([], []))

    def test_it_is_chosen_and_written_under_the_lock(self):
        held, real, opened, hosts = [], P.fix, assign.H.opened, []

        def opening(home):
            host, code = opened(home)
            hosts.append(host)
            return host, code

        def looked(*a):
            held.append(hosts[-1].ledger.lock._depth)
            return real(*a)
        with mock.patch.object(assign.H, "opened", opening), mock.patch.object(assign.P, "fix", looked):
            self.call()
        self.assertEqual(set(held), {1})

    def test_a_product_that_cannot_be_read_gets_no_patch_and_holds_nothing_else(self):
        self.defect("revert-m", f"revert:{A}", repo="vadgr-mobile", at="2027-01-05T00:00:00Z")
        self.ship(repo="ORG/vadgr-mobile", tags=("v1.0.0",))
        self.order = [it(9, 1, **{"vadgr": ["1.0.0"], "vadgr-mobile": ["1.0.0"]}), *self.order[1:]]
        self.released.add(("vadgr-mobile", "1.0.0"))
        with self.without("ORG/vadgr"):
            got = self.call()
            self.assertEqual((got["item"], got["unread"]), ("patch-vadgr-mobile-1.0.1", {"ORG/vadgr": "502"}))
            self.assertEqual(self.call()["state"], "assigned")                  # a minor
        self.assertEqual([f for _, f in self.named()], ["revert-m"])
        got = self.call()
        self.assertEqual((got["finding"], "unread" in got), ("revert-a", False))

    def without(self, *repos):
        def read(api, repo):
            if repo in repos:
                raise ValueError("502")
            return self.shipped[repo]
        return mock.patch.object(assign, "shipped", read)

    def after(self, seconds):
        return mock.patch.object(assign, "monotonic", lambda: 1000.0 + seconds)

    def test_what_is_told_of_one_holds_nothing_that_may_not_leave(self):
        def read(api, repo):
            raise ValueError("dial tcp 100." + "101.102.103:443 " + chr(0x2014) + " refused")
        with mock.patch.object(assign, "shipped", read), self.after(0):
            self.call(how="--check")
        with mock.patch.object(assign, "shipped", read), self.after(3600):
            self.lease(holds=True, mono=4600.0)
            self.call(how="--check")
        for said in (self.bodies("escalation")[-1]["why"], self.texts[-1]):
            self.assertIn("dial tcp <tailnet address>:443 - refused", said)

    def test_one_that_cannot_be_read_for_an_hour_is_told_once(self):
        with self.without("ORG/vadgr"):
            for seconds in (0, 5, 3599):
                with self.after(seconds):
                    self.lease(holds=True, mono=1000.0 + seconds)
                    self.call(how="--check")
            self.assertEqual(self.issues, [])
            for seconds in (3600, 3700):
                with self.after(seconds):
                    self.lease(holds=True, mono=1000.0 + seconds)
                    self.call(how="--check")
        self.assertEqual(self.issues, [("issue", f"{HOST}: product-unread")])
        self.assertIn("ORG/vadgr: 502", self.bodies("escalation")[-1]["why"])
        self.lease(holds=True)
        self.call(how="--check")
        self.assertEqual([b["hash"] == "" for b in self.bodies("judgement", "product-unread") if b["told"]], [False, True])

    def test_an_issue_that_is_tried_again_is_the_same_one(self):
        self.made = "failed"
        for answer, seconds in (("502", 0), ("503", 3600), ("504", 3700)):
            with self.after(seconds), mock.patch.object(assign, "shipped", mock.Mock(side_effect=ValueError(answer))), \
                    mock.patch.object(assign, "github_time", lambda api: datetime(2027, 1, 10 + seconds // 3700, tzinfo=timezone.utc)):
                self.lease(holds=True, mono=1000.0 + seconds)
                self.call(how="--check")
        self.assertEqual((len(self.issues), len(set(self.keys))), (2, 1))
        self.assertIn("ORG/vadgr: 503", self.texts[0])

    def test_one_reading_between_begins_the_hour_again(self):
        for seconds, repos in ((0, ["ORG/vadgr"]), (3000, []), (3700, ["ORG/vadgr"]), (7000, ["ORG/vadgr"])):
            with self.after(seconds), self.without(*repos):
                self.lease(holds=True, mono=1000.0 + seconds)
                self.call(how="--check")
        self.assertEqual(self.issues, [])

    def test_the_hour_of_another_boot_or_of_another_shape_is_none(self):
        for there in ({"boot": "other", "mono": 1.0, "unread": {"ORG/vadgr": -9000.0}}, {"mono": 1.0, "unread": ["ORG/vadgr"]},
                      {"mono": 1.0, "unread": {"ORG/vadgr": "x"}}):
            State(self.home).write(assign.P.READ, {"schema": 1, "boot": M.boot_id(host_platform()), **there})
            with self.without("ORG/vadgr"):
                self.call(how="--check")
            self.assertEqual(self.issues, [], there)

    def test_an_unread_product_hides_nothing_of_another(self):
        self.ship({"number": 5, "merged_at": "2027-01-01T00:00:00Z"})
        self.call(how="--check")
        self.ship({"number": 6, "merged_at": "2027-01-01T00:00:00Z"}, repo="ORG/vadgr-mobile")
        with self.without("ORG/vadgr"):
            self.call(how="--check")
        self.assertEqual([b["late"] for b in self.bodies("judgement", "release-waits") if b["told"]],
                         [["ORG/vadgr#5"], ["ORG/vadgr#5", "ORG/vadgr-mobile#6"]])
        self.call(how="--check")
        self.assertEqual(len(self.issues), 2)

    def test_an_astray_patch_keeps_its_mark_while_its_product_cannot_be_read(self):
        self.call()
        self.ship(tags=("v1.0.0", "v1.0.1"))
        self.assertEqual(self.call(how="--check")["astray"], [PATCH])
        with self.without("ORG/vadgr"):
            self.assertEqual(self.call(how="--check")["astray"], [PATCH])
        self.assertEqual(self.issues, [("issue", f"{HOST}: plan-astray")])
        self.ship()
        self.assertEqual(self.call(how="--check")["astray"], [])

    def test_what_was_told_of_a_product_holds_while_it_cannot_be_read(self):
        self.defect("revert-a", f"revert:{B}")
        self.ship({"number": 5, "merged_at": "2027-01-01T00:00:00Z"})
        self.call(how="--check")
        before = self.bodies("judgement", "release-waits")
        with self.without("ORG/vadgr"):
            self.call(how="--check")
        self.call(how="--check")
        self.assertEqual((self.bodies("judgement", "release-waits"), self.issues), (before, [("issue", f"{HOST}: release-waits")]))

    def test_a_defect_that_cannot_be_read_is_told_once_and_hides_no_other(self):
        L.conductor_record(self.mine, "defect", {"key": "torn", "repo": "vadgr", "sources": "x"})
        self.assertEqual(self.call()["finding"], "revert-a")
        self.call()
        self.assertEqual(self.issues, [("issue", f"{HOST}: defect-unread")])
        (torn,) = [r.id for r in self.mine.records(HOST) if r.kind == "defect" and r.body["key"] == "torn"]
        self.assertIn(torn, self.bodies("escalation")[-1]["why"])

    def test_one_that_merged_with_its_finding_open_is_given_again(self):
        self.call()
        self.mine.append("item", {"item": PATCH, "epoch": 1, "state": "merged", "head": "", "from": "", "why": "", **VALUES})
        self.ship(tags=("v1.0.0", "v1.0.1"))
        self.assertEqual(self.call(how="--check")["defects"], ["revert-a"])
        self.mine.append("closure", {"item": PATCH, "finding": "revert-a", "by": "commit", "commit": A})
        self.assertNotIn("defects", self.call(how="--check"))


class RequestTests(PatchCase):
    def setUp(self):
        super().setUp()
        self.ship(after=())
        L.conductor_record(self.mine, "owner-request", {"request": "owner-1", "where": "ORG/vadgr#4", "detail": "Make it faster on Linux.", "from": "github"})

    def ask(self, *more, request="owner-1", repo="vadgr"):
        return self.call("--request", request, "--repo", repo, *more)

    def test_it_is_a_patch_with_his_words(self):
        got = self.ask()
        self.assertEqual((got["state"], got["item"], got["finding"]), ("assigned", PATCH, "owner-1"))
        (one,) = self.bodies("owner-finding")
        self.assertEqual({k: one[k] for k in ("item", "finding", "kind", "detail", "where", "platforms", "from")},
                         {"item": PATCH, "finding": "owner-1", "kind": "owner", "detail": "Make it faster on Linux.", "where": "ORG/vadgr#4",
                          "platforms": ["linux"], "from": "github"})

    def test_what_is_refused(self):
        self.assertIn("owner-2", self.ask(request="owner-2")["why"])
        self.assertIn("vadgr-cloud", self.ask(repo="vadgr-cloud")["why"])
        self.ask()
        self.assertIn(PATCH, self.ask()["why"])
        self.assertEqual(len(self.bodies("owner-finding")), 1)

    def test_while_a_release_waits_it_gets_nothing(self):
        self.ship({"number": 5, "merged_at": "2027-01-09T00:00:00Z"})
        got = self.ask()
        self.assertEqual((got["state"], "#5" in got["why"]), ("none", True))
        self.assertEqual((self.items(), self.named("owner-finding")), ([], []))

    def test_one_whose_item_merged_with_it_open_is_named_again(self):
        self.ask()
        self.mine.append("finding", {"item": PATCH, "epoch": 1, "finding": "revert-a", "gate": "oracle", "where": "vadgr", "detail": "x"})
        self.mine.append("item", {"item": PATCH, "epoch": 1, "state": "merged", "head": "", "from": "", "why": "", **VALUES})
        self.assertEqual(self.call(how="--check")["requests"], ["owner-1"])          # and no defect, which asks by itself
        self.mine.append("closure", {"item": PATCH, "finding": "owner-1", "by": "commit", "commit": A})
        self.assertNotIn("requests", self.call(how="--check"))

    def test_check_names_the_request_of_an_astray_patch_alone(self):
        self.assertNotIn("requests", self.call(how="--check"))
        self.ask()
        self.assertNotIn("requests", self.call(how="--check"))
        self.ship(tags=("v1.0.1",), after=())
        self.assertEqual(self.call(how="--check")["requests"], ["owner-1"])
        self.assertEqual(self.ask()["item"], "patch-vadgr-1.0.2")
        self.assertNotIn("requests", self.call(how="--check"))

    def test_the_two_go_together_and_with_next(self):
        for argv in (["--next", "--request", "owner-1"], ["--next", "--repo", "vadgr"], ["--check", "--request", "owner-1", "--repo", "vadgr"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as got:
                assign.main([*argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
            self.assertEqual(got.exception.code, 2, argv)


    def test_one_of_a_product_that_cannot_be_read_waits(self):
        with mock.patch.object(assign, "shipped", side_effect=ValueError("502")):
            got = self.ask()
        self.assertEqual((got["state"], got["why"], self.items()), ("none", "502", []))


class WaitingReleaseTests(AssignCase):
    def wait(self, *rows):
        self.shipped["ORG/vadgr"] = Shipped(("v0.9.9",), frozenset(), tuple({"number": n, "merged_at": at} for n, at in rows))

    def test_a_merge_that_waits_longer_than_a_soak_is_told_once(self):
        self.wait((5, "2027-01-03T00:00:00Z"))                         # a soak to the second
        self.call()
        self.assertEqual(self.issues, [])
        self.wait((5, "2027-01-02T23:59:59Z"), (6, "2027-01-09T00:00:00Z"))
        for _ in range(2):
            self.assertNotEqual(self.call(how="--check")["state"], "refused")
        self.assertEqual(self.issues, [("issue", f"{HOST}: release-waits")])
        (one,) = self.bodies("escalation")
        self.assertEqual(("ORG/vadgr#5" in one["why"], "#6" in one["why"]), (True, False))

    def test_the_release_ends_it(self):
        self.wait((5, "2027-01-01T00:00:00Z"))
        self.call()
        self.wait()
        self.call()
        self.assertEqual([b["hash"] == "" for b in self.bodies("judgement", "release-waits") if b["told"]], [False, True])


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

    def test_one_that_was_judged_dead_takes_nothing_until_it_is_back(self):
        self.admit(self.joined(OTHER))
        for state in ("open", "closed"):
            L.conductor_record(self.mine, "first-dead", {"host": OTHER, "state": state, "date": "2027-01-09T00:00:00Z", "why": "silent"})
            got = self.call("--host", OTHER)
            self.assertEqual("is dead" in got.get("why", ""), state == "open", got)

    def test_this_host_is_not_dead_for_itself(self):
        L.conductor_record(self.mine, "first-dead", {"host": HOST, "state": "open", "date": "2027-01-09T00:00:00Z", "why": "silent"})
        self.assertEqual(self.call()["host"], HOST)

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
        self.assertEqual(len(set(self.keys)), 3)                 # another reading on the same day has another issue

    def test_an_issue_that_was_not_made_is_tried_again_with_no_second_record(self):
        self.order, self.made = [], "refused"
        for _ in range(2):
            self.assertEqual(self.call()["issue"], "no network")
        self.assertEqual((len(self.issues), len(set(self.keys)), len(self.bodies("escalation")), self.judged()), (2, 1, 1, []))
        self.assertEqual([b["told"] for b in self.bodies("judgement", "plan-stopped")], [False])
        self.assertIsNotNone(State(self.home).read(P.READ))          # once in each interval, not in each tick
        self.made = "done"
        self.assertNotIn("issue", self.call())
        self.assertEqual((len(self.bodies("escalation")), len(self.judged())), (1, 1))

    def test_a_telling_that_was_not_pushed_is_not_told_again(self):
        self.order = []
        with mock.patch.object(type(self.mine), "push", lambda ledger, **kw: PushOutcome.PENDING):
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
        for body, issues in ((told, []), (untold, [("issue", f"{OTHER}: plan-stopped")])):     # its own issue, whoever makes it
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



class AstrayFixTests(unittest.TestCase):
    def test_a_defect_waits_when_its_patch_is_a_minor_that_is_astray(self):
        # It would else be written to that item at every call, and no free minor would ever be given.
        from types import SimpleNamespace
        from ledger.records import Record
        from oracle.plans import Iteration
        from verify.mode import Facts
        records = [
            Record("c-1", "cond", "assignment", "2026-12-10T00:00:00Z", {"item": "vadgr-0.6.1", "host": "host-a", "epoch": 1,
                   "repos": ["o/vadgr", "o/docs"], "phase": 1, "iteration": 13, "repo": "o/vadgr", "minor": "0.6.1", "lease": [1, 1]}),
            Record("a-1", "host-a", "item", "2026-12-10T00:00:01Z", {"item": "vadgr-0.6.1", "epoch": 1, "state": "blocked", "head": "",
                   "from": "implementing", "why": "astray", "phase": 1, "iteration": 13, "repo": "o/vadgr", "minor": "0.6.1"}),
            Record("o-1", "cond", "defect", "2026-12-11T00:00:00Z", {"key": "d1", "repo": "vadgr", "at": "2026-12-11T00:00:00Z",
                   "kinds": ["revert"], "sources": ["revert:abc"]})]
        order = [Iteration(1, 13, {"vadgr": ("0.7.0",)}), Iteration(1, 14, {"vadgr": ("0.6.1",)})]
        facts = Facts((), {("vadgr", "0.6.0"): "2026-12-01T00:00:00Z"})
        products = {"o/vadgr": Shipped(("v0.6.0",), frozenset({"abc"}), ())}
        gone = {a["item"] for a in P.astray(order, facts, records, {r: s.tags for r, s in products.items()})}
        self.assertEqual(gone, {"vadgr-0.6.1"})
        work = assign._Fixes(SimpleNamespace(ledger=None), "host-b", "o/docs", order, products, {}, records, gone, {})
        self.assertEqual(work.defects(), [])

if __name__ == "__main__":
    unittest.main()
