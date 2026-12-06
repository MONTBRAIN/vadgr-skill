import contextlib
import io
import json
import unittest
from unittest import mock

from tests.test_effects_run import HOST, OTHER, REPO, TokenCase

from gates import items, mode
from ledger.control import MODE
from gates.items import REQUIRED, STATES, TRANSITIONS
from ledger.records import Record

TOKEN, HEAD, NEXT = "a" * 32, "1" * 40, "2" * 40


def record(host, kind, body, n=0):
    return Record(id=f"{host}-{kind}-{n}", host=host, kind=kind, at="2026-11-30T12:00:00Z", body=body)


class MachineTests(unittest.TestCase):
    def test_the_machine_is_the_one_of_the_design(self):
        self.assertEqual(STATES, ("planned", "designed", "implementing", "gated", "proving", "ready", "merged", "released", "closed",
                                  "blocked"))
        self.assertEqual({(a, b) for a, bs in TRANSITIONS.items() for b in bs}, {
            ("planned", "designed"), ("designed", "implementing"), ("implementing", "gated"), ("gated", "proving"),
            ("proving", "ready"), ("ready", "merged"), ("merged", "released"), ("released", "closed"),
            ("gated", "implementing"), ("proving", "implementing"), ("ready", "implementing")})

    def test_every_move_forward_needs_something_and_every_move_back_needs_nothing(self):
        for a, bs in TRANSITIONS.items():
            for b in bs:
                forward = STATES.index(b) > STATES.index(a)
                self.assertEqual(bool(REQUIRED.get((a, b))), forward, (a, b))
        self.assertTrue(set(REQUIRED) <= {(a, b) for a, bs in TRANSITIONS.items() for b in bs})

    def test_the_merge_and_the_release_are_read_and_his_approvals_gate_an_A_iteration(self):
        self.assertEqual(REQUIRED[("designed", "implementing")], ("design-review", "owner-design"))
        self.assertEqual(REQUIRED[("ready", "merged")], ("owner-merge", "merged-upstream"))
        self.assertEqual(REQUIRED[("merged", "released")], ("released-upstream",))


class CurrentTests(unittest.TestCase):
    def now(self, *records):
        return items.current(list(records), "item-1")

    def body(self, state, epoch=1, **kw):
        return {"item": "item-1", "epoch": epoch, "state": state, "head": "", "from": "", "why": "", "phase": 1, "iteration": 14,
                "repo": REPO, "minor": "0.4.9", **kw}

    def test_the_last_one_of_the_newest_epoch(self):
        got = self.now(record(HOST, "item", self.body("planned")), record(HOST, "item", self.body("designed")),
                       record(OTHER, "item", self.body("implementing", 2)), record(HOST, "item", self.body("gated")))
        self.assertEqual((got.state, got.epoch), ("implementing", 2))

    def test_none_and_another_item(self):
        self.assertIsNone(self.now())
        self.assertIsNone(self.now(record(HOST, "item", {**self.body("planned"), "item": "item-2"})))

    def test_one_that_cannot_be_read_is_an_error(self):
        for change in ({"state": "done"}, {"epoch": "1"}, {"head": 5}, {"iteration": "x"}, {"repo": None}):
            with self.assertRaises(ValueError):
                self.now(record(HOST, "item", {**self.body("planned"), **change}))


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
        values = {"item": "item-1", "epoch": "3", "phase": "1", "iteration": "14", "repo": REPO, "minor": "0.4.9", **kw}
        return self.call("plan", *(part for k, v in values.items() for part in (f"--{k}", v)))

    def move(self, to, head=HEAD, **kw):
        argv = ["move", "--item", "item-1", "--to", to, *(("--head", head) if head else ()),
                *(part for k, v in kw.items() for part in (f"--{k}", v))]
        return self.call(*argv)

    def gate(self, name, head=HEAD, result="pass", host=None, item="item-1", epoch=3, **more):
        ledger = self.mine if host is None else self.joined(host)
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


class PlanTests(ItemCase):
    def test_planned_once(self):
        self.assertEqual(self.plan()[0], 0)
        self.assertEqual(self.plan()[1]["state"], "planned")
        self.assertEqual(len([r for r in self.mine.records(HOST) if r.kind == "item"]), 1)
        self.assertEqual((self.state()["iteration"], self.state()["repo"]), (14, REPO))

    def test_what_is_refused(self):
        for kw in ({"epoch": "2"}, {"item": "item-9"}, {"repo": "vadgr"}, {"repo": "ORG/other"}, {"iteration": "0"}, {"phase": "-1"},
                   {"minor": ""}):
            self.assertEqual(self.plan(**kw)[1]["result"], "refused", kw)
        self.assertEqual(self.call("show", "--item", "item-1")[1]["item"], None)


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
        with mock.patch("commands.host.RETRY_WINDOW_S", 0.1):
            self.assertEqual(self.move("designed")[1]["result"], "refused")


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


if __name__ == "__main__":
    unittest.main()
