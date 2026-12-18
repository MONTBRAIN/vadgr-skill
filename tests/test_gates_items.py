import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from tests.test_effects_run import DOCS, HOST, OTHER, REPO, TokenCase

from gates import items, mode
from ledger.control import CEILING, MODE
from supervisor.blocked import OWNER
from supervisor.snapshot import Worktree
from supervisor.worktrees import Registry
from gates.items import REQUIRED, STATES, TRANSITIONS

TOKEN, HEAD, NEXT = "a" * 32, "1" * 40, "2" * 40


class MachineTests(unittest.TestCase):
    def test_every_move_forward_needs_something_and_every_move_back_needs_nothing(self):
        for a, bs in TRANSITIONS.items():
            for b in bs:
                forward = STATES.index(b) > STATES.index(a)
                self.assertEqual(bool(REQUIRED.get((a, b))), forward, (a, b))
        self.assertTrue(set(REQUIRED) <= {(a, b) for a, bs in TRANSITIONS.items() for b in bs})

    def test_the_merge_and_the_release_are_read_and_his_approvals_gate_an_A_iteration(self):
        self.assertEqual(REQUIRED[("designed", "implementing")], (*REQUIRED[("planned", "designed")], "design-review", "owner-design"))
        self.assertEqual(REQUIRED[("ready", "merged")], ("owner-merge", "merged-upstream"))
        self.assertEqual(REQUIRED[("merged", "released")], ("released-upstream",))


class ItemCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.entry()
        self.assign(epoch=3)

    def call(self, *argv, token=TOKEN):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = items.main([*argv, "--nonce", self.nonce, "--token", token, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def plan(self, **kw):
        values = {"item": "item-1", "epoch": "3", **kw}
        return self.call("plan", *(part for k, v in values.items() for part in (f"--{k}", v)))

    def move(self, to, head=HEAD, **kw):
        argv = ["move", "--item", "item-1", "--to", to, *(("--head", head) if head else ()),
                *(part for k, v in kw.items() for part in (f"--{k}", v))]
        return self.call(*argv)

    def gate(self, name, head=HEAD, result="pass", host=None, item="item-1", epoch=3, **more):
        ledger = self.mine if host is None else self.joined(host)
        more = {**({"model": "claude-fable-5-2"} if name in ("design-review", "code-review") else {}), **more}
        ledger.append("gate", {"item": item, "epoch": epoch, "gate": name, "head": head, "result": result, "why": "", **more})
        ledger.push()

    def gates(self, a, b, **kw):
        if (a, b) == ("implementing", "gated"):
            for step in items.STEPS:
                self.mine.append("step", {"item": "item-1", "epoch": 3, "step": step, "note": "done"})
        for name in REQUIRED[(a, b)]:
            self.gate(name, **kw)

    def state(self):
        return self.call("show", "--item", "item-1")[1]["item"]


class LookTests(ItemCase):
    def setUp(self):
        super().setUp()
        self.plan()
        self.assertEqual(self.move("blocked", head=None, why="no phone")[0], 0)
        self.documents = self.home / "repos" / DOCS.partition("/")[2]
        (self.documents / "general").mkdir(parents=True)
        (self.documents / "general" / "PLANS.md").write_text("plans")

    READ = ("--read", "general/PLANS.md")

    def look(self, *more, found="no phone yet", item="item-1"):
        return self.call("look", "--item", item, "--found", found, *more)

    def looks(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "look"]

    def test_what_a_look_found_is_recorded(self):
        self.assertEqual(self.look()[:1], (0,))
        self.assertEqual(self.look("--owner", "phone")[0], 0)
        self.assertEqual(self.looks(), [{"item": "item-1", "epoch": 3, "cell": "", "found": "no phone yet", "owner": owner, "read": []}
                                        for owner in ("", "phone")])
        self.assertEqual(self.state()["state"], "blocked")

    def test_the_four_words_and_no_fifth(self):
        for owner in OWNER:
            self.assertEqual(self.look("--owner", owner, *self.READ)[0], 0, owner)
        with self.assertRaises(SystemExit):
            self.look("--owner", "nobody")
        self.assertEqual(len(self.looks()), 4)

    def test_a_question_to_the_owner_names_what_was_read(self):
        for owner in ("account", "change"):
            got = self.look("--owner", owner)[1]
            self.assertEqual((got["result"], "--read" in got["why"]), ("refused", True), owner)
        tree = self.home / "worktrees" / "vadgr" / "fix"
        tree.mkdir(parents=True)
        (tree / "README.md").write_text("x")
        Registry(self.home).add(Worktree(tree, "vadgr", "item-1", f"{HOST}/fix", 3))
        self.assertEqual(self.look("--owner", "change", *self.READ, "--read", "README.md")[0], 0)
        self.assertEqual(self.looks()[-1]["read"], ["general/PLANS.md", "README.md"])

    def test_what_was_read_is_a_file_of_the_documents_or_of_the_items_worktree(self):
        tree = self.home / "worktrees" / "vadgr" / "other"
        tree.mkdir(parents=True)
        (tree / "README.md").write_text("x")
        Registry(self.home).add(Worktree(tree, "vadgr", "item-2", f"{HOST}/other", 3))
        for name in ("general/NONE.md", "general", "", "README.md", "../../host.json", str(Path(self.documents / "general" / "PLANS.md"))):
            got = self.look("--owner", "change", *self.READ, "--read", name)[1]
            self.assertEqual((got["result"], "is no file of the documents" in got["why"]), ("refused", True), got)
        self.assertEqual(self.looks(), [])

    def test_what_is_no_row_of_this_host_is_refused(self):
        self.assertEqual(self.look("--cell", "A1")[1]["result"], "refused")
        self.assertEqual(self.look(item="item-2")[1]["result"], "refused")
        self.move("planned", head=None)
        self.assertEqual(self.look()[1]["result"], "refused")
        self.assertEqual(self.looks(), [])

    def test_the_text_is_ascii_and_short(self):
        self.assertEqual(self.look(found="  no\n telef\u00f3no \u00a7 " + "x" * 200)[0], 0)
        self.assertEqual(self.looks()[0]["found"], "no telefono ? " + "x" * 106)
        self.assertEqual(self.look(found=" \n ")[1]["result"], "refused")

    def test_an_item_of_another_host_is_planned_first(self):
        self.assign(epoch=4)
        self.assertEqual(self.look()[1]["result"], "refused")
        self.assertEqual(self.looks(), [])
        self.assertEqual((self.plan(epoch="4")[0], self.look()[0]), (0, 0))
        self.assertEqual(self.looks()[0]["epoch"], 4)

    def test_another_hosts_item(self):
        self.assign(epoch=4, host=OTHER)
        self.assertEqual(self.look()[1]["result"], "refused")


class PlanTests(ItemCase):
    def test_planned_once(self):
        self.assertEqual(self.plan()[0], 0)
        self.assertEqual(self.plan()[1]["state"], "planned")
        self.assertEqual(len([r for r in self.mine.records(HOST) if r.kind == "item"]), 1)
        self.assertEqual((self.state()["iteration"], self.state()["repo"]), (14, REPO))

    def test_an_assignment_that_cannot_be_read_stops_no_plan(self):
        support.unreadable(self.mine, "assignment", {"item": "item-1", "host": HOST, "epoch": 3, "repos": "x"})
        self.assertEqual(self.plan()[1]["result"], "done")

    def test_the_four_values_are_those_of_the_assignment(self):
        self.assign(epoch=4, planned={"phase": 2, "iteration": 1, "repo": "ORG/docs", "minor": "1.2.3"})
        self.assertEqual(self.plan(epoch="4")[0], 0)
        self.assertEqual([self.state()[k] for k in ("phase", "iteration", "repo", "minor")], [2, 1, "ORG/docs", "1.2.3"])

    def test_a_hand_over_that_lost_them_does_no_harm_and_one_that_never_had_them_is_refused(self):
        self.assign(epoch=4, planned={})
        self.assertEqual(self.plan(epoch="4")[0], 0)
        self.assertEqual(self.state()["minor"], "0.4.9")
        self.assign(item="item-2", planned={})
        self.assertIn("no assignment of item-2", self.plan(item="item-2")[1]["why"])

    def test_what_is_refused(self):
        for kw in ({"epoch": "2"}, {"item": "item-9"}, {"item": "a b"}):
            self.assertEqual(self.plan(**kw)[1]["result"], "refused", kw)
        self.assertEqual(self.call("show", "--item", "item-1")[1]["item"], None)

    def test_a_reserved_id_is_refused_though_it_is_held(self):
        for item in ("design", "patch-x", "patch-1.2.3"):
            self.assign(item=item, epoch=3)
            code, got = self.plan(item=item)
            self.assertEqual((code, got["result"]), (1, "refused"), item)
            self.assertIn(item, got["why"])
        self.assertEqual([r for r in self.mine.records(HOST) if r.kind == "item"], [])


class MoveTests(ItemCase):
    def setUp(self):
        super().setUp()
        self.plan()

    def to_implementing(self):
        self.gates("planned", "designed")
        self.move("designed")
        self.gates("designed", "implementing")
        self.move("implementing")
        self.assertEqual(self.state()["state"], "implementing")

    def test_the_design_moves_on_at_one_head_that_every_design_gate_passed_on(self):
        self.gates("planned", "designed")
        self.move("designed")
        other = "b" * 40
        self.gate("design-review", head=other)
        self.gate("owner-design", head=other)
        code, got = self.move("implementing", head=other)
        self.assertEqual((code, sorted(got["missing"])), (1, sorted(REQUIRED[("planned", "designed")])))
        for name in REQUIRED[("planned", "designed")]:
            self.gate(name, head=other)
        self.assertEqual(self.move("implementing", head=other)[0], 0)

    def test_a_release_and_a_close_are_of_the_head_that_merged(self):
        self.to_implementing()
        for a, b in (("implementing", "gated"), ("gated", "proving")):
            self.gates(a, b)
            self.assertEqual(self.move(b)[0], 0, b)
        self.gates("proving", "ready")
        self.gate("code-review", host="vadgr-macos-01")
        self.assertEqual(self.move("ready")[0], 0)
        self.gates("ready", "merged")
        self.assertEqual(self.move("merged")[0], 0)
        other = "b" * 40
        self.gates("merged", "released", head=other)
        code, got = self.move("released", head=other)
        self.assertEqual((code, got["result"]), (1, "refused"), got)
        self.assertNotIn("implementing", got["why"])
        self.gates("merged", "released")
        self.assertEqual(self.move("released")[0], 0)
        self.gates("released", "closed", head=other)
        self.assertEqual(self.move("closed", head=other)[1]["result"], "refused")

    def test_a_review_that_names_no_fable_model_is_no_pass(self):
        self.gates("planned", "designed")
        self.move("designed")
        self.gate("owner-design")
        for model in (None, "claude-opus-5-5", 5, "x claude-fable-5-2"):
            self.gate("design-review", model=model)
            code, got = self.move("implementing")
            self.assertEqual((code, got["missing"]), (1, ["design-review"]), model)
        self.gate("design-review")
        self.gate("design-review", model=None)                  # it says nothing, so it takes nothing back
        self.gate("design-review", result="fail", model=None)   # what is no pass counts, whoever wrote it
        self.assertEqual(self.move("implementing")[1]["missing"], ["design-review"])
        self.gate("design-review")
        self.assertEqual(self.move("implementing")[0], 0)

    def test_the_code_review_names_a_fable_model_too(self):
        self.to_implementing()
        for a, b in (("implementing", "gated"), ("gated", "proving")):
            self.gates(a, b)
            self.assertEqual(self.move(b)[0], 0, b)
        self.gates("proving", "ready")
        for model, missing in ((None, ["code-review"]), ("claude-opus-5-5", ["code-review"]), ("claude-fable-5-2", None)):
            self.gate("code-review", host="vadgr-macos-01", model=model)
            self.assertEqual(self.move("ready")[1].get("missing"), missing, model)

    def test_a_B_pass_of_the_owner_holds_while_his_mode_record_stands(self):
        self.gates("planned", "designed")
        self.move("designed")
        self.gate("design-review")
        self.gate("owner-design", mode=mode.digest(None))
        self.assertEqual(self.move("implementing")[0], 0)

    def test_a_B_pass_of_the_owner_ends_with_the_record_it_read(self):
        self.gates("planned", "designed")
        self.move("designed")
        self.gate("design-review")
        self.gate("owner-design", mode=mode.digest(None))
        self.owner_writes(MODE, json.dumps({"schema": 1, "mode": "A", "since": "2026-12-06T00:00:00Z"}), "mode A")
        code, got = self.move("implementing")
        self.assertEqual((code, got["missing"]), (1, ["owner-design"]))
        self.gate("owner-design")          # his approval reads no record of his mode
        self.assertEqual(self.move("implementing")[0], 0)

    def test_a_move_needs_every_gate_on_that_head(self):
        need = REQUIRED[("planned", "designed")]
        self.assertGreaterEqual(len(need), 2)
        for name in need:
            code, got = self.move("designed")
            self.assertEqual((code, got["result"]), (1, "refused"))
            self.assertIn(name, got["missing"])
            self.gate(name)
        code, got = self.move("designed")
        self.assertEqual((code, got["state"]), (0, "designed"))
        self.assertEqual((self.state()["state"], self.state()["head"]), ("designed", HEAD))

    def test_after_the_gates_every_move_forward_is_on_the_gated_head(self):
        # Another commit with its own cells passed would skip the eleven gates.
        self.to_implementing()
        self.gates("implementing", "gated")
        self.assertEqual(self.move("gated")[0], 0)
        self.gates("gated", "proving", head=NEXT)
        code, got = self.move("proving", head=NEXT)
        self.assertEqual((code, got["result"]), (1, "refused"))
        self.assertEqual(self.state()["state"], "gated")
        # A new head goes back to implementing, and through the gates again.
        self.assertEqual(self.move("implementing", why="a new head")[0], 0)
        self.gates("implementing", "gated", head=NEXT)
        self.assertEqual(self.move("gated", head=NEXT)[0], 0)
        self.assertEqual(self.move("proving", head=NEXT)[0], 0)

    def test_a_result_of_another_head_item_or_epoch_is_none(self):
        for kw in ({"head": NEXT}, {"item": "item-2"}, {"epoch": 2}):
            self.gates("planned", "designed", **kw)
            self.assertEqual(self.move("designed")[1]["result"], "refused", kw)

    def test_the_newest_result_counts(self):
        self.gates("planned", "designed")
        name = REQUIRED[("planned", "designed")][0]
        self.gate(name, result="refused")
        self.assertEqual(self.move("designed")[1]["missing"], [name])
        self.gate(name)
        self.assertEqual(self.move("designed")[0], 0)

    def test_a_review_is_another_hosts_and_never_its_own(self):
        self.to_implementing()
        for name in items.BY_ANOTHER:
            self.assertIn(name, {n for names in REQUIRED.values() for n in names})

    def test_a_state_is_not_jumped_over(self):
        for to in ("implementing", "gated", "ready", "closed", "planned", "nonsense"):
            self.assertEqual(self.move(to)[1]["result"], "refused", to)
            self.assertEqual(self.move(to, why="because")[1]["result"], "refused", to)
        self.assertEqual(self.state()["state"], "planned")

    def test_a_step_that_is_not_recorded_blocks_gated(self):
        for a, b in (("planned", "designed"), ("designed", "implementing")):
            self.gates(a, b)
            self.assertEqual(self.move(b)[1]["result"], "done")
        with mock.patch.object(items, "STEPS", ()):
            self.gates("implementing", "gated")
        self.assertEqual(self.move("gated")[1]["missing"], [f"step {s}" for s in items.STEPS])
        for step in items.STEPS[:-1]:
            self.mine.append("step", {"item": "item-1", "epoch": 2, "step": step, "note": "by another epoch"})
        self.mine.append("step", {"item": "item-2", "epoch": 3, "step": items.STEPS[-1], "note": "of another"})
        self.mine.push()
        self.assertEqual(self.move("gated")[1]["missing"], [f"step {items.STEPS[-1]}"])

    def test_back_to_implementing_for_a_finding_with_a_reason(self):
        self.to_implementing()
        self.gates("implementing", "gated")
        self.move("gated")
        self.assertEqual(self.move("implementing")[1]["result"], "refused")
        self.assertEqual(self.move("implementing", why="a test is red")[0], 0)
        self.assertEqual(self.state()["why"], "a test is red")

    def test_blocked_and_back_to_where_it_was_with_its_work(self):
        self.to_implementing()
        self.assertEqual(self.move("blocked")[1]["result"], "refused")
        self.assertEqual(self.move("blocked", why="no phone")[0], 0)
        self.assertEqual(self.move("blocked", why="again")[1]["result"], "refused")
        self.assertEqual((self.state()["state"], self.state()["from"]), ("blocked", "implementing"))
        self.assertEqual(self.move("gated")[1]["result"], "refused")
        self.assertEqual(self.move("implementing")[0], 0)
        self.assertEqual(self.state()["state"], "implementing")

    def test_blocked_from_gated_returns_to_gated_or_for_a_finding_to_implementing(self):
        self.to_implementing()
        self.gates("implementing", "gated")
        self.move("gated")
        self.move("blocked", why="x")
        self.assertEqual(self.move("proving")[1]["result"], "refused")
        self.assertEqual(self.move("gated")[0], 0)
        self.move("blocked", why="x")
        self.assertEqual(self.move("implementing", why="a finding")[0], 0)

    def test_a_block_is_no_way_round_the_review_of_the_design(self):
        self.gates("planned", "designed")
        self.move("designed")
        self.move("blocked", why="x")
        code, got = self.move("implementing", why="a finding")
        self.assertEqual((code, got["result"], self.state()["state"]), (1, "refused", "blocked"))
        self.assertEqual(self.move("designed")[0], 0)
        self.assertEqual(self.move("implementing")[1]["missing"], ["design-review", "owner-design"])

    def test_the_whole_text_of_what_is_open_is_shown(self):
        for name, title in (("f1", "wrong"), ("f2", "worse")):
            self.mine.append("finding", {"item": "item-1", "epoch": 3, "finding": name, "gate": "owner-request", "head": HEAD, "kind": "owner",
                                         "title": title, "where": "a.rs:1", "detail": "why it is " + title, "observed": 0, "on_demand": False})
        self.mine.append("closure", {"item": "item-1", "epoch": 3, "finding": "f1", "fix": NEXT, "reply": ""})
        self.mine.push()
        self.assertEqual(self.call("show", "--item", "item-1")[1]["findings"],
                         [{"finding": "f2", "gate": "owner-request", "title": "worse", "where": "a.rs:1", "detail": "why it is worse"}])

    def test_a_closed_item_stays_closed(self):
        self.mine.append("item", {**{k: v for k, v in self.state().items()}, "state": "closed"})
        self.mine.push()
        for to in ("blocked", "implementing", "planned"):
            self.assertEqual(self.move(to, why="x")[1]["result"], "refused", to)

    def test_a_host_that_lost_the_epoch_moves_nothing(self):
        self.gates("planned", "designed")
        self.assign(host=OTHER, epoch=4)
        self.assertEqual(self.move("designed")[1]["result"], "refused")

    def test_another_session_moves_nothing(self):
        self.gates("planned", "designed")
        code, got = self.call("move", "--item", "item-1", "--to", "designed", "--head", HEAD, token="f" * 32)
        self.assertEqual((code, got["result"]), (1, "refused"))

    def test_a_head_is_a_whole_commit(self):
        self.gates("planned", "designed", head="abc")
        for head in ("abc", "", "main"):
            self.assertEqual(self.move("designed", head=head)[1]["result"], "refused")

    def test_an_unreachable_ledger_moves_nothing(self):
        self.gates("planned", "designed")
        self.state()                                                 # every result is in the last reading
        self.remote.rename(self.tmp / "away.git")
        before = len(self.mine.records(HOST))
        self.assertEqual(self.move("designed")[1]["result"], "refused")
        self.assertEqual(len(self.mine.records(HOST)), before)       # decided on no old reading

    def test_a_move_that_is_not_on_the_remote_is_not_done(self):
        self.gates("planned", "designed")
        hook = self.remote / "hooks" / "update"
        hook.write_text("#!/bin/sh\nexit 1\n", newline="\n")
        hook.chmod(0o755)
        with mock.patch("commands.host.push_retry_s", lambda clone, control: 0.1):
            self.assertEqual(self.move("designed")[1]["result"], "refused")


class CeilingTests(ItemCase):
    """At L0 the system reads, plans, designs and reports, and nothing more."""

    def level(self, text):
        self.owner_writes(CEILING, text, "a ceiling")

    def to(self, a, b):
        self.gates(a, b)
        return self.move(b)

    def test_each_move_of_the_work_waits_at_the_lowest_level(self):
        self.plan()
        self.level(json.dumps({"schema": 1, "ceiling": "L0", "frozen": False}))
        self.assertEqual(self.to("planned", "designed")[0], 0)
        way = [("designed", "implementing"), ("implementing", "gated"), ("gated", "proving"), ("proving", "ready")]
        for a, b in way:
            self.gates(a, b)
            if b == "ready":
                self.gate("code-review", host="vadgr-macos-01")                  # of another machine
            got = self.move(b)[1]
            self.assertEqual((got["result"], "L0" in got["why"], self.state()["state"]), ("refused", True, a), b)
            self.level(json.dumps({"schema": 1, "ceiling": "L1", "frozen": False}))
            self.assertEqual(self.move(b)[0], 0, b)
            self.level(json.dumps({"schema": 1, "ceiling": "L0", "frozen": False}))

    def test_a_ceiling_that_cannot_be_read_is_the_lowest_and_none_is_no_limit(self):
        self.plan()
        self.to("planned", "designed")
        self.level("{")
        self.assertIn("ceiling", self.to("designed", "implementing")[1]["why"])
        self.level(None)
        self.assertEqual(self.move("implementing")[0], 0)

    def test_a_block_and_a_way_back(self):
        self.plan()
        self.to("planned", "designed")
        self.to("designed", "implementing")
        self.level(json.dumps({"schema": 1, "ceiling": "L0", "frozen": False}))
        self.assertEqual(self.move("blocked", head=None, why="no phone")[0], 0)
        self.assertEqual(self.move("implementing", head=None)[1]["result"], "refused")
        self.assertEqual(self.state()["state"], "blocked")


class LimitTests(ItemCase):
    def setUp(self):
        super().setUp()
        self.most(1)
        self.plan()
        for a, b in (("planned", "designed"), ("designed", "implementing"), ("implementing", "gated")):
            self.gates(a, b)
            self.assertEqual(self.move(b)[0], 0, b)

    def most(self, n):
        self.owner_writes("constants.json", json.dumps({**support.full_constants(), "item_attempts_per_state": n}), "x")

    def looks(self):
        return [r.body["owner"] for r in self.mine.records(HOST) if r.kind == "look"]

    def test_an_entry_over_the_limit_blocks_the_item_in_the_state_that_it_entered(self):
        code, got = self.move("implementing", why="a test is red")
        self.assertEqual((code, got["result"]), (1, "refused"))
        self.assertIn("item_attempts_per_state = 1", got["why"])
        now = self.state()
        self.assertEqual((now["state"], now["from"], now["head"], now["why"]), ("blocked", "implementing", HEAD, got["why"]))
        self.assertEqual(self.looks(), ["change"])
        self.assertEqual([r.body["read"] for r in self.remote_records(HOST) if r.kind == "look"], [["constants.json"]])

    def test_the_way_back_is_closed_until_the_owner_raises_the_constant(self):
        self.move("implementing", why="a test is red")
        before = len([r for r in self.mine.records(HOST) if r.kind == "item"])
        self.assertEqual(self.move("implementing")[1]["result"], "refused")
        self.assertEqual((self.looks(), len([r for r in self.mine.records(HOST) if r.kind == "item"])), (["change"] * 2, before))
        self.most(2)
        self.assertEqual(self.move("implementing")[0], 0)
        self.assertEqual(self.state()["state"], "implementing")

    def test_an_item_that_was_blocked_for_another_reason_is_the_owners_then(self):
        self.move("blocked", why="no phone")
        self.call("look", "--item", "item-1", "--found", "still none", "--owner", "phone")
        self.assertEqual(self.move("implementing", why="a test is red")[1]["result"], "refused")
        self.assertEqual(self.looks(), ["phone", "change"])
        self.assertEqual((self.state()["state"], self.state()["from"]), ("blocked", "gated"))
        self.assertEqual(self.move("gated")[0], 0)                 # that is no entry

    def test_work_that_is_not_on_the_remote_counts(self):
        self.most(5)
        self.mine.append("worked", {"item": "item-1", "epoch": 3, "seconds": 86401})
        self.assertIn("item_working_clock_s", self.move("implementing", why="a test is red")[1]["why"])


class AnotherTests(ItemCase):
    """A review that the author's own host wrote is not a review."""

    def test_a_gate_by_another_must_be_of_another_machine(self):
        self.plan()
        self.gates("planned", "designed")
        with mock.patch.object(items, "BY_ANOTHER", frozenset({REQUIRED[("planned", "designed")][0]})):
            self.assertEqual(self.move("designed")[1]["missing"], [REQUIRED[("planned", "designed")][0]])
            self.gate(REQUIRED[("planned", "designed")][0], host="vadgr-wsl-01")     # the same machine, m1
            self.assertEqual(self.move("designed")[1]["result"], "refused")
            self.gate(REQUIRED[("planned", "designed")][0], host="vadgr-macos-01")
            self.assertEqual(self.move("designed")[0], 0)



class PendingTests(ItemCase):
    """What this host wrote and could not push yet counts at its own move: the newest result is the one
    that counts, and the move would push it with the move."""

    def setUp(self):
        super().setUp()
        self.plan()
        self.gates("planned", "designed")
        self.move("designed")
        self.gates("designed", "implementing")
        self.move("implementing")
        self.gates("implementing", "gated")

    def test_a_failed_gate_not_yet_pushed_holds_the_move(self):
        self.mine.append("gate", {"item": "item-1", "epoch": 3, "gate": "suites", "head": HEAD,
                                  "result": "refused", "why": "vadgr-test: fail exit 101"})
        self.assertNotEqual(self.move("gated")[1].get("result"), "done")

    def test_a_finding_not_yet_pushed_holds_the_move(self):
        self.mine.append("finding", {"item": "item-1", "epoch": 3, "finding": "f" * 12, "gate": "design-review", "head": HEAD,
                                     "kind": "read", "title": "t", "where": "w", "detail": "d", "observed": 1, "on_demand": True})
        self.assertNotEqual(self.move("gated")[1].get("result"), "done")

if __name__ == "__main__":
    unittest.main()
