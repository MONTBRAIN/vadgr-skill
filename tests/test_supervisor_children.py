import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_agent import Session
from tests.test_supervisor_sessions import NONCE, PLATFORM, SessionsCase

from commands.probes import Call
from supervisor import ask
from supervisor import children as C
from supervisor.children import Children
from supervisor.preflight import HALTED, Verdict
from supervisor.state import State

GO = Verdict(0, "", None)
GRACE, LONGEST = 900, 43200


class ChildrenCase(SessionsCase):
    def setUp(self):
        super().setUp()
        self.state = State(self.home)
        self.mono, self.verdict, self.stop = 0.0, GO, None
        self.s, self.main = self.started_main()
        self.children = self.make(self.s)

    def make(self, sessions, stopped=None) -> Children:
        return Children(self.home, sessions, preflight=lambda: self.verdict, grace_s=GRACE, longest_s=LONGEST, stopped=stopped or (lambda: self.stop),
                        monotonic=lambda: self.mono)

    def ask(self, kind="review", item="item-1", duration_s=600, brief="look at #5", nonce=NONCE, token=None) -> str:
        return C.request(self.home, nonce, token or self.main.token, kind, item, duration_s, brief)

    def answer(self, rid) -> dict | None:
        return C.answer(self.home, rid)

    def started(self, **kw) -> str:
        rid = self.ask(**kw)
        self.assertIsNone(self.children.step())
        got = self.answer(rid)
        self.assertEqual(got["state"], "started", got)
        self.fake.appear(self.fake.sessions[-1])
        self.s.refresh()
        return got["token"]

    def live(self) -> list[Session]:
        return [s for s in self.fake.sessions if s.running and "--child" in s.prompt]


class ListingTests(ChildrenCase):
    def test_one_step_reads_the_listing_once_whatever_the_number_of_children(self):
        for n in range(3):
            self.started(item=f"item-{n}")
        before = sum(1 for c in self.fake.calls if c[:2] == ["claude", "agents"])
        self.assertIsNone(self.children.step())
        self.assertLessEqual(sum(1 for c in self.fake.calls if c[:2] == ["claude", "agents"]) - before, 2)


class StopTests(ChildrenCase):
    def test_a_stop_ends_every_child_and_says_so(self):
        tokens = [self.started(), self.started(kind="closing")]
        self.stop = "50 USD"
        self.assertIsNone(self.children.step())
        self.assertEqual((self.live(), self.s.children()), ([], []))
        self.assertEqual([C.outcome(self.home, t) for t in tokens], ["stopped", "stopped"])

    def test_a_stop_that_cannot_be_read_ends_none_and_hides_no_other_end(self):
        over, late = self.started(), self.started(kind="closing")
        self.fake.sessions[-2].running = False
        def unread():
            raise OSError("the control branch cannot be read")
        self.children = self.make(self.s, unread)
        self.assertIsNone(self.children.step())
        self.assertEqual((C.outcome(self.home, over), C.outcome(self.home, late), len(self.live())), ("ended", None, 1))

    def test_one_that_had_ended_keeps_how_it_ended(self):
        token = self.started(kind="closing")
        self.fake.sessions[-1].running = False
        self.stop = "50 USD"
        self.children.step()
        self.assertEqual(C.outcome(self.home, token), "ended")

    def test_one_that_will_not_end_is_named_and_kept(self):
        token = self.started()
        self.stop = "50 USD"
        with mock.patch.object(type(self.s), "end", lambda sessions, entry: False):
            self.assertIn(token[:8], self.children.step())
        self.assertIsNone(C.outcome(self.home, token))


class ModelTests(ChildrenCase):
    def line(self) -> list[str]:
        return [c for c in self.fake.calls if c[:2] == ["claude", "--bg"]][-1]

    def test_a_review_is_on_fable_and_has_no_helper(self):
        token = self.started()
        self.assertEqual(self.line(), ["claude", "--bg", "--permission-mode", "bypassPermissions", "--disallowedTools", "Agent,Task,Workflow",
                                       "--model", "fable", f"/vadgr resume --child {token}"])

    def test_a_closing_pass_and_the_main_session_name_no_model(self):
        self.assertNotIn("--model", self.line())
        self.started(kind="closing")
        self.assertEqual(self.line()[:-1], ["claude", "--bg", "--permission-mode", "bypassPermissions"])

    def test_the_outcome_holds_the_models_in_its_one_write(self):
        for models in (["claude-fable-5-2"], None):
            token, wrote, real = self.started(), [], State.write
            self.fake.sessions[-1].running = False
            with mock.patch.object(C, "models", lambda home, session: (wrote.append(session), models)[1]), \
                    mock.patch.object(State, "write", lambda s, name, obj: (wrote.append(obj) if "outcomes" in name else None, real(s, name, obj))[1]):
                self.children.step()
            self.assertIsNone(self.s.child(token))
            self.assertEqual(wrote, [f"uuid-{self.fake.sessions[-1].id}",
                                     {"schema": 1, "state": "ended", "models": models}])

    def test_a_closing_pass_is_not_read_for_its_models(self):
        token = self.started(kind="closing")
        self.fake.sessions[-1].running = False
        with mock.patch.object(C, "models", side_effect=AssertionError("read")):
            self.assertIsNone(self.children.step())
        self.assertEqual(self.state.read(f"child-outcomes/{token}"), {"schema": 1, "state": "ended", "models": None})

    def test_a_transcript_that_is_too_much_ends_its_child_all_the_same(self):
        token = self.started()
        self.fake.sessions[-1].running = False
        with mock.patch.object(C, "models", side_effect=MemoryError()):
            self.assertIsNone(self.children.step())
        self.assertEqual(self.state.read(f"child-outcomes/{token}"), {"schema": 1, "state": "ended", "models": None})
        self.assertIsNone(self.s.child(token))

    def test_a_child_whose_session_was_never_seen_has_none(self):
        rid = self.ask()
        self.children.step()
        token = self.answer(rid)["token"]
        self.fake.sessions[-1].running = False
        self.children.step()
        self.assertEqual(self.state.read(f"child-outcomes/{token}"), {"schema": 1, "state": "ended", "models": []})


class RequestTests(ChildrenCase):
    def test_a_request_starts_one_child(self):
        token = self.started()
        for _ in range(3):
            self.assertIsNone(self.children.step())
        self.assertEqual([s.prompt for s in self.live()], [f"/vadgr resume --child {token}"])
        entry = self.s.child(token)
        self.assertEqual((entry.kind, entry.item, entry.duration_s, entry.brief), ("review", "item-1", 600, "look at #5"))
        self.assertEqual(list((self.home / "supervisor" / "child-requests").iterdir()), [])

    def test_each_request_is_its_own_child(self):
        self.assertNotEqual(self.started(), self.started(kind="closing"))
        self.assertEqual(len(self.live()), 2)

    def test_a_request_that_is_not_of_this_main_session_is_refused(self):
        for kw in ({"nonce": "f" * 32}, {"token": "f" * 32}):
            rid = self.ask(**kw)
            self.children.step()
            self.assertEqual(self.answer(rid)["state"], "refused")
        self.assertEqual(self.live(), [])

    def test_a_bad_request_is_refused(self):
        good = {"schema": 1, "nonce": NONCE, "token": self.main.token, "kind": "review", "item": "i", "duration_s": 5, "brief": "b"}
        for n, change in enumerate(({"kind": "main"}, {"kind": ["review"]}, {"item": 5}, {"duration_s": 0}, {"duration_s": True},
                                    {"duration_s": LONGEST + 1}, {"duration_s": "5"}, {"brief": None}, {"schema": 2})):
            rid = f"{n:032x}"
            self.state.write(f"child-requests/{rid}", {**good, **change})
            self.children.step()
            self.assertEqual(self.answer(rid)["state"], "refused", change)
        self.state.write_text("child-requests/" + "e" * 32, "{")
        self.children.step()
        self.assertEqual(self.answer("e" * 32)["state"], "refused")
        self.assertEqual(self.live(), [])

    def test_a_file_that_is_no_request_is_left_alone(self):
        folder = self.home / "supervisor" / "child-requests"
        folder.mkdir(parents=True)
        (folder / "x.tmp").write_text("{")
        self.assertIsNone(self.children.step())
        self.assertEqual([p.name for p in folder.iterdir()], ["x.tmp"])

    def test_a_forbidden_moment_keeps_the_request(self):
        self.verdict = Verdict(HALTED, "HALT", None)
        rid = self.ask()
        self.assertIsNone(self.children.step())
        self.assertEqual((self.answer(rid), self.live()), (None, []))
        self.verdict = GO
        self.children.step()
        self.assertEqual(self.answer(rid)["state"], "started")

    def test_no_child_without_a_live_main_session(self):
        rid = self.ask()
        self.s.close(self.main)
        self.children.step()
        self.assertEqual((self.answer(rid)["state"], self.live()), ("refused", []))

    def test_a_start_that_fails_is_said_and_not_repeated(self):
        self.fake.start_answer = Call(1, "", "no login")
        rid = self.ask()
        self.children.step()
        self.assertEqual(self.answer(rid), {"schema": 1, "state": "failed", "why": "no login", "token": ""})
        self.fake.start_answer = None
        self.children.step()
        self.assertEqual(self.live(), [])

    def test_the_request_is_removed_after_its_answer(self):
        order = []
        real = State.remove
        with mock.patch.object(State, "remove", lambda s, n: (order.append(C.answer(self.home, n[-32:]) is not None), real(s, n))):
            self.ask()
            self.children.step()
        self.assertEqual(order, [True])


class EndTests(ChildrenCase):
    def finished(self, token):
        for s in self.fake.sessions:
            if token in s.prompt:
                s.running, s.state = False, "done"

    def test_a_child_that_ended_is_closed_and_the_main_is_not(self):
        token = self.started()
        self.finished(token)
        self.assertIsNone(self.children.step())
        self.assertEqual(C.outcome(self.home, token), "ended")
        self.assertIsNone(self.s.child(token))
        self.assertIsNotNone(self.s.live_main())

    def test_a_child_that_finished_its_turn_is_ended_and_not_waited_for(self):
        token = self.started()
        self.fake.sessions[-1].state = "done"                # and its process lives on
        self.assertIsNone(self.children.step())
        self.assertEqual((self.live(), C.outcome(self.home, token)), ([], "ended"))

    def test_a_child_that_asks_is_ended_after_a_moment(self):
        token = self.started()
        self.fake.sessions[-1].state = "blocked"
        self.children.step()
        self.mono += 300
        self.children.step()
        self.assertEqual(C.outcome(self.home, token), None)
        self.mono += 1
        self.children.step()
        self.assertEqual((self.live(), C.outcome(self.home, token)), ([], "blocked"))

    def test_one_that_asked_and_works_again_goes_on(self):
        token = self.started()
        for state in ("blocked", "working", "blocked"):
            self.fake.sessions[-1].state = state
            self.children.step()
            self.mono += 200
            self.children.step()
        self.assertIsNone(C.outcome(self.home, token))

    def test_a_finished_one_that_will_not_end_is_told(self):
        token = self.started()
        self.fake.sessions[-1].state = "done"
        self.fake.unstoppable = self.unkillable = True
        self.assertIn(token[:8], self.children.step())
        self.assertIsNone(C.outcome(self.home, token))

    def test_a_child_past_its_duration_and_the_grace_is_ended(self):
        token = self.started(duration_s=600)
        self.mono += 600 + GRACE
        self.children.step()
        self.assertEqual((len(self.live()), C.outcome(self.home, token)), (1, None))
        self.mono += 1
        self.assertIsNone(self.children.step())
        self.assertEqual((self.live(), C.outcome(self.home, token)), ([], "overdue"))
        self.assertIsNotNone(self.s.live_main())

    def test_one_that_will_not_end_is_told_and_tried_again(self):
        token = self.started()
        self.mono += 600 + GRACE + 1
        self.fake.unstoppable = self.unkillable = True
        self.assertIn(token[:8], self.children.step())
        self.assertIsNone(C.outcome(self.home, token))
        self.fake.unstoppable = self.unkillable = False
        self.assertIsNone(self.children.step())
        self.assertEqual(C.outcome(self.home, token), "overdue")

    def test_an_unreadable_listing_ends_nothing_early(self):
        token = self.started()
        self.fake.listing_answer = Call(None, "", "late")
        self.children.step()
        self.assertIsNone(C.outcome(self.home, token))

    def test_the_constants_may_change_while_it_runs(self):
        self.started(duration_s=600)
        self.children.grace_s = 10
        self.mono += 611
        self.children.step()
        self.assertEqual(self.live(), [])


class AskTests(ChildrenCase):
    def run_it(self, *argv) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(ask, "main_problem", self.main_problem), \
                mock.patch.object(ask.tokens, "child", lambda home, platform, token: self.s.child(token)):
            code = ask.main([*argv, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def main_problem(self, home, platform, nonce, token):
        return None if (nonce, token) == (NONCE, self.main.token) else "no"

    def asks(self, *more, nonce=NONCE):
        brief = self.home / "brief.md"
        brief.write_bytes("línea\r\n".encode("utf-8"))
        return self.run_it("child", "--kind", "review", "--item", "item-1", "--duration", "600", "--brief-file", str(brief),
                           "--nonce", nonce, "--token", self.main.token, *more)

    def test_the_main_session_asks_waits_and_reads(self):
        code, got = self.asks()
        self.assertEqual(code, 0)
        rid = got["request"]
        self.assertEqual(self.run_it("answer", rid), (0, {"state": "waiting"}))
        self.children.step()
        code, got = self.run_it("answer", rid)
        self.assertEqual(got["state"], "started")
        token = got["token"]
        self.assertEqual(self.s.child(token).brief, "línea\r\n")
        self.assertEqual(self.run_it("read", token), (0, {"state": "live", "findings": None}))
        found = self.home / "found.md"
        found.write_text("one finding", encoding="utf-8")
        self.assertEqual(self.run_it("findings", token, "--file", str(found))[0], 0)
        self.assertEqual(self.run_it("read", token), (0, {"state": "live", "findings": "one finding"}))
        for s in self.fake.sessions:
            if token in s.prompt:
                s.running, s.state = False, "done"
        self.children.step()
        self.assertEqual(self.run_it("read", token), (0, {"state": "ended", "findings": "one finding"}))

    def test_another_session_cannot_ask(self):
        code, got = self.asks(nonce="f" * 32)
        self.assertEqual((code, got["state"]), (1, "refused"))
        self.assertFalse((self.home / "supervisor" / "child-requests").exists())

    def test_only_a_live_child_gives_findings(self):
        found = self.home / "found.md"
        found.write_text("x")
        self.assertEqual(self.run_it("findings", "f" * 32, "--file", str(found))[0], 1)
        self.assertEqual(self.run_it("read", "f" * 32), (0, {"state": "unknown", "findings": None}))

    def test_a_name_cannot_leave_the_folder(self):
        for bad in ("../x", "x", "", "A" * 32):
            self.assertEqual(self.run_it("answer", bad)[0], 1)
            self.assertEqual(self.run_it("read", bad)[0], 1)


if __name__ == "__main__":
    unittest.main()
