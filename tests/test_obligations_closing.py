import json
import unittest
from unittest import mock

from tests import support
from tests.test_effects_run import HOST, REPO
from tests.test_obligations_handoff import MAC, WSL, HandoffCase, Other
from tests.test_verify_parts import NAMED

from commands.view import LedgerView
from effects.authority import Authority, request_claim
from gates import review
from gates.items import REQUIRED
from obligations import cells, heads
from supervisor import children, tick
from supervisor.state import State
from verify.parts import parse

CHILD = "c" * 32


class ClosingCase(HandoffCase):
    def ask(self, host=None, where=None, slot="1"):
        where = where or ("--key", self.key)
        call = host.call if host else self.mine_
        return call(review, "ask", "--gate", "closing", *where, "--slot", slot, "--duration", "3600")

    def said(self, rid, home=None, result="pass", ran=None, child=CHILD, **kw):
        state = State(home or self.home)
        state.write(f"{children.ANSWERS}/{rid}", {"schema": 1, "state": "started", "why": "", "token": child})
        body = {"schema": 1, "head": self.head, "answers": {n: f"I did {n}." for n in review.questions("closing")}, "findings": [],
                "result": result, "ran": {i: "pass" for i in state.read(f"reviews/{rid}")["cells"]} if ran is None else ran}
        state.write_text(f"{children.FINDINGS}/{child}", json.dumps({**body, **kw}))
        state.write(f"{children.OUTCOMES}/{child}", {"schema": 1, "state": "ended"})

    def passed(self, n=1, host=None, where=None, **kw):
        home = host.home if host else self.home
        code, got = self.ask(host, where, str(n))
        self.assertEqual(got["result"], "asked", got)
        self.said(got["review"], home, child=f"{n:032x}", **kw)
        call = host.call if host else self.mine_
        return call(review, "take", "--review", got["review"])

    def closings(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "closing"]


class PassTests(ClosingCase):
    def test_a_closing_child_has_a_tree_a_port_and_a_folder_of_its_own(self):
        seen = []
        for slot in ("1", "2", "3"):
            got = self.ask(slot=slot)[1]
            asked = State(self.home).read(f"{children.REQUESTS}/{got['review']}")
            kept = State(self.home).read(f"reviews/{got['review']}")
            self.assertEqual((asked["kind"], kept["head"]), ("closing", self.head))
            seen.append((kept["tree"], kept["port"], kept["folder"]))
            for value in (kept["tree"], str(kept["port"]), kept["folder"]):
                self.assertIn(value, asked["brief"])
            self.assertTrue(20000 <= kept["port"] <= 20099)
        self.assertEqual([len(set(column)) for column in zip(*seen)], [3, 3, 3])

    def test_its_cells_are_of_the_host_in_the_host_map(self):
        with mock.patch.object(review, "host_platform", lambda: "macos"):
            got = self.ask()[1]
        theirs = State(self.home).read(f"reviews/{got['review']}")["cells"]
        self.assertEqual(theirs, State(self.home).read(f"reviews/{self.ask(slot='2')[1]['review']}")["cells"])
        book = parse((self.path / f"E2E/{self.minor}/e2e.md").read_text(encoding="utf-8"))
        self.assertEqual(theirs, [c.id for c in book.cells if c.part in book.owed("windows")])
        self.assertNotEqual(theirs, [c.id for c in book.cells if c.part in book.owed("macos")])

    def test_a_closing_pass_names_its_slot(self):
        got = self.mine_(review, "ask", "--gate", "closing", "--key", self.key, "--duration", "3600")[1]
        self.assertEqual((got["result"], "slot" in got["why"]), ("error", True), got)

    def test_a_slot_is_one_of_three(self):
        for slot in ("0", "4"):
            with self.assertRaises(SystemExit):
                self.ask(slot=slot)

    def test_a_pass_is_a_record_and_no_gate(self):
        self.assertEqual(self.passed()[1]["result"], "pass")
        (one,) = self.closings()
        self.assertEqual((one["item"], one["head"], one["qualified"], one["result"], one["ran"]),
                         ("item-1", self.head, heads.qualified(self.path, self.head), "pass", {"A1": "pass", "AW2": "pass"}))
        self.assertEqual([r for r in self.mine.records(HOST) if r.kind == "gate"], [])

    def test_a_failed_one_is_recorded_as_failed(self):
        self.assertEqual(self.passed(result="fail", ran={"A1": "fail"})[1]["result"], "fail")
        self.assertEqual(self.closings()[0]["result"], "fail")

    def test_what_is_no_closing_pass_is_asked_again(self):
        for kw in ({"result": "ok"}, {"ran": {}}, {"ran": {"Z9": "pass"}}, {"ran": {"A1": "maybe"}}, {"ran": {"A1": "fail"}}, {"ran": "all"},
                   {"answers": {}}, {"result": "fail", "ran": {"A1": "pass"}}, {"result": "fail", "ran": {}},
                   {"result": "fail", "ran": {"A1": "maybe"}}):
            self.assertEqual(self.passed(**kw)[1]["result"], "again", kw)
            support.discard(State(self.home).path("reviews-again"))           # each one is the first
        self.assertEqual(self.closings(), [])

    def test_each_slot_has_its_own_tries(self):
        for slot, want in ((1, "again"), (1, "again"), (2, "again"), (1, "blocked"), (2, "again"), (2, "blocked")):
            self.assertEqual(self.passed(slot, result="ok")[1]["result"], want, slot)

    def test_what_looked_odd_is_kept(self):
        self.passed()
        self.assertEqual(self.closings()[0]["odd"], "I did odd.")


class GateTests(ClosingCase):
    def gate(self):
        return self.mine_(cells, "closing-passes", "--key", self.key)[1]

    def by_mac(self, n=1, **kw):
        self.request("closing")
        (row,) = [r for r in self.mac.open() if r["what"] == "closing"]
        return self.passed(n, self.mac, ("--id", row["id"]), **kw)

    def test_three_over_the_machines_that_can(self):
        self.assertIn("closing-passes", REQUIRED[("proving", "ready")])
        for n in (1, 2, 3):
            self.passed(n)
            self.assertEqual(self.gate()["result"], "refused", n)
        self.assertEqual(self.by_mac(1)[1]["result"], "pass")
        self.assertEqual(self.gate()["result"], "pass", self.gate())

    def test_the_brief_names_every_cell_and_three_passes_of_one_cell_are_not_enough(self):
        brief = State(self.home).read(f"{children.REQUESTS}/{self.ask()[1]['review']}")["brief"]
        self.assertIn("A1, AW2", brief)
        for n in (1, 2):
            self.passed(n, ran={"A1": "pass"})
        self.by_mac(1)
        self.assertEqual(self.gate()["result"], "pass", self.gate())          # the third one ran what they left
        self.head = self.write({"src/a.rs": "b"})
        self.publish()
        for n in (1, 2):
            self.passed(n)
        self.by_mac(1, ran={"A1": "pass"})
        self.assertIn("no closing pass ran: CU-L1", self.gate()["why"])

    def test_the_brief_names_no_cell_that_this_platform_does_not_have(self):
        self.head = self.write({f"E2E/{self.minor}/e2e.md": NAMED})
        brief = State(self.home).read(f"{children.REQUESTS}/{self.ask()[1]['review']}")["brief"]
        self.assertEqual(("A1" in brief, "AW2" in brief), (True, False))

    def test_two_are_not_enough(self):
        self.passed(1)
        self.by_mac(1)
        self.assertIn("2 of 3", self.gate()["why"])

    def test_a_failed_one_refuses_until_a_new_head(self):
        for n in (1, 2):
            self.passed(n)
        self.by_mac(1)
        self.assertEqual(self.gate()["result"], "pass")
        self.passed(3, result="fail", ran={"A1": "fail"})
        self.assertEqual(self.gate()["result"], "refused")

    def test_of_this_head_alone(self):
        for n in (1, 2):
            self.passed(n)
        self.by_mac(1)
        self.head = self.write({"src/a.rs": "b"})
        self.assertEqual(self.gate()["result"], "refused")

    def test_one_machine_when_no_other_owes_a_part(self):
        book = (self.path / f"E2E/{self.minor}/e2e.md").read_text(encoding="utf-8")
        for old, new in (("| A: the install | pass | not run | pass: Not-Needed is not said here | | |",
                          "| A: the install | pass | not run | pass | Not-Needed: no macOS cell | |"),
                         ("| Not-Needed: it has no window | **Not-Needed**: shared code | not-needed: the same | not run | |",
                          "| Not-Needed: x | Not-Needed: x | not run | Not-Needed: x | |")):
            self.assertIn(old, book)
            book = book.replace(old, new)
        self.head = self.write({f"E2E/{self.minor}/e2e.md": book})
        for n in (1, 2, 3):
            self.passed(n)
        self.assertEqual(self.gate()["result"], "pass", self.gate())

    def test_an_answered_request_is_closed_and_one_of_another_host_is_not(self):
        self.by_mac(1)
        self.assertEqual([r for r in self.mac.open() if r["what"] == "closing"], [])
        self.request("closing", WSL)
        wsl = Other(self, WSL, "wsl")
        self.assertEqual([r["what"] for r in wsl.open()], ["closing"])


class ReviewAuthorityTests(HandoffCase):
    def authority(self, host=MAC):
        view = LedgerView(self.mac.home / "ledger")
        authority = Authority(view, host, "ORG/vadgr-docs")
        self.assertIsNone(authority.halted())
        return authority

    def why(self, kind="submit-review", host=MAC, claim=None, **kw):
        fields = {"repo": REPO, "number": "5", "head": self.head, "host": MAC, "gate": "code-review", "findings": "0",
                  "model": "claude-fable-5-2", **kw}
        return self.authority(host).why_not(kind, fields, claim or request_claim(self.name))

    def setUp(self):
        super().setUp()
        self.request()
        self.name = self.mac.open()[0]["id"]

    def test_nothing_else(self):
        self.recorded()
        for kw in ({"findings": "1"}, {"model": "claude-fable-5-1"}, {"gate": "design-review"}, {"head": "f" * 40}, {"repo": "ORG/other"}, {"host": HOST}, {"kind": "comment"}, {"kind": "push-branch"},
                   {"claim": request_claim("0" * 12)}, {"claim": {"by": "request"}}, {"claim": {"by": "request", "id": 5}}):
            self.assertIsNotNone(self.why(**kw), kw)

    def test_a_request_of_closing_passes_reviews_nothing(self):
        self.request("closing")
        (row,) = [r for r in self.mac.open() if r["what"] == "closing"]
        self.assertIsNotNone(self.why(claim=request_claim(row["id"])))

    def recorded(self):
        self.mac.ledger.append("gate", {"item": "item-1", "epoch": 4, "gate": "code-review", "head": self.head, "result": "pass",
                                        "why": "0 findings", "model": "claude-fable-5-2"})
        self.mac.ledger.push()

    def test_the_review_that_this_host_was_asked_for_once_it_is_recorded(self):
        self.assertIn("record", self.why())
        self.recorded()
        self.assertEqual(self.mac.open(), [])
        self.assertIsNone(self.why())

    def test_a_lost_epoch_ends_it(self):
        self.recorded()
        self.assertIsNone(self.why())
        self.assign(host="vadgr-linux-01", epoch=5)
        self.assertIsNotNone(self.why())


class TickTests(HandoffCase):
    def test_a_tick_names_what_this_host_was_asked_for(self):
        self.owes()
        self.request()
        view = LedgerView(self.mac.home / "ledger")
        view.refresh()
        got = tick.asked(view.all_records(), MAC)
        self.assertEqual({(r["what"], r["item"]) for r in got}, {("cells", "item-1"), ("code-review", "item-1")})
        self.assertEqual({r["id"] for r in got}, {r["id"] for r in self.mac.open()})

    def test_what_was_asked_for_a_blocked_item_is_no_next_action(self):
        self.owes()
        self.mine.append("item", {"item": "item-1", "epoch": 4, "state": "blocked", "head": self.head, "from": "proving", "why": "w",
                                  "phase": 0, "iteration": 14, "repo": REPO, "minor": self.minor})
        self.mine.push()
        view = LedgerView(self.mac.home / "ledger")
        view.refresh()
        self.assertEqual(tick.asked(view.all_records(), MAC), [])
        self.assertEqual(self.mac.open(), [])
        # What it blocked itself keeps its row: the request is named there once the item goes on.
        stuck = {(r.body["item"], "macos", part) for r in view.all_records() if r.kind == "obligation" for part in r.body["parts"]}
        with mock.patch.object(tick, "parts", lambda _: {part: mock.Mock(host=MAC) for part in stuck}):
            self.assertEqual([(a["left"], bool(a["blocked"])) for a in tick.asked(view.all_records(), MAC)], [([], True)])

    def test_a_record_that_cannot_be_read_is_told_and_does_not_end_the_tick(self):
        self.mine.append("obligation", {"item": "item-1", "host": MAC, "epoch": 4})
        self.mine.push()
        view = LedgerView(self.mac.home / "ledger")
        view.refresh()
        self.assertEqual(tick.asked(view.all_records(), MAC), [{"what": "unreadable", "why": "a request to a host cannot be read"}])


if __name__ == "__main__":
    unittest.main()
