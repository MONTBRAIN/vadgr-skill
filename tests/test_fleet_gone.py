"""A host that is retired or off the host map: it knows it, it stops, and it can come back."""
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest import mock

from tests.control_support import VERSION_ONE
from tests.test_effects_run import DOCS, HOST, REPO, HostCase
from tests.test_fleet_hand import MAC, NOW, HandCase
from tests.test_fleet_verdicts import JudgeCase
from tests.test_work import rec

from commands import auto_implement, gone, halt, host as H, level, retire, retry, stop
from effects.authority import ESCALATION, LABEL, Authority, work_claim
from fleet.gone import Out
from ledger import lease as L
from ledger.control import DEFAULT_CONSTANTS as C
from ledger.gitcmd import GitError
from ledger.store import LedgerUnreachable
from supervisor import facts
from verify.records import Item

WIN = "vadgr-win-01"
WITHOUT = {**VERSION_ONE, "hosts": [h for h in VERSION_ONE["hosts"] if h["host_id"] != HOST], "phone_bridge_machine": "m2"}


def retirement(id="r1", host=WIN):
    return replace(rec("retirement", {"host": host, "reason": "x", "by": "owner"}, MAC), id=id)


def admitted(*answers, host=WIN, state="admitted", **more):
    return rec("setup", {"state": state, "reason": "", **({"answers": list(answers)} if answers else {})}, host, **more)


class RetiredTests(unittest.TestCase):
    def test_until_an_admission_of_that_host_answers_it(self):
        self.assertEqual(gone.retired([admitted(), retirement()]), {WIN})
        self.assertEqual(gone.retired([retirement(), admitted()]), {WIN})
        self.assertEqual(gone.retired([retirement(), admitted("r1")]), set())

    def test_no_order_of_the_files_says_which_is_newer(self):
        self.assertEqual(gone.retired([admitted("r1"), retirement()]), set())

    def test_a_later_run_of_setup_with_no_answers_keeps_it_in(self):
        self.assertEqual(gone.retired([retirement(), admitted("r1"), admitted()]), set())

    def test_one_of_two_that_is_not_answered_holds(self):
        both = [retirement(), retirement("r2")]
        self.assertEqual(gone.retired([*both, admitted("r1")]), {WIN})
        self.assertEqual(gone.retired([*both, admitted("r1"), admitted("r2")]), set())
        self.assertEqual(gone.retired([*both, admitted("r1", "r2")]), set())

    def test_what_is_no_answer(self):
        for row in (admitted("r1", host=MAC), admitted("r1", state="waiting"), admitted("r1", opaque=True),
                    rec("setup", {"state": "admitted", "answers": "r1"}, WIN), rec("setup", {"state": "admitted", "answers": [["r1"]]}, WIN)):
            self.assertEqual(gone.retired([retirement(), row]), {WIN}, row.body)
        text = rec("setup", {"state": "admitted", "answers": "r"}, WIN)
        self.assertEqual(gone.retired([retirement("r"), text]), {WIN})         # a text is no list of ids

    def test_a_retirement_that_cannot_be_read_is_none(self):
        self.assertEqual(gone.retired([replace(retirement(), opaque=True), rec("retirement", {"host": 5}, MAC)]), set())

    def test_what_an_admission_answers(self):
        rows = [retirement(), replace(rec("retire-request", {"host": WIN, "reason": "a"}, MAC), id="q1"), retirement("r9", MAC),
                replace(rec("retire-request", {"host": MAC, "reason": "a"}, MAC), id="q9"), admitted("r1")]
        self.assertEqual(gone.named_out(rows, WIN), ["q1", "r1"])


class WhyTests(unittest.TestCase):
    def test_off_the_map_retired_and_neither(self):
        self.assertIsNone(gone.why_out(VERSION_ONE, [], HOST))
        self.assertIn("map", gone.why_out(WITHOUT, [], HOST))
        self.assertIn("setup --readmit", gone.why_out(VERSION_ONE, [retirement()], HOST))
        self.assertIn("map", gone.why_out(WITHOUT, [retirement()], HOST))

    def test_no_map_is_no_reason(self):
        self.assertIsNone(gone.why_out(None, [], HOST))


class OutCase(HostCase):
    def setUp(self):
        super().setUp()
        self.file, self.mono, self.looks = self.home / "enabled", 100.0, 0
        self.file.write_text("{}", encoding="utf-8")
        self.seen = self.view()
        real = self.seen.refresh

        def refresh():
            self.looks += 1
            real()
        self.seen.refresh = refresh
        self.out = Out(self.home, self.mine, self.seen, now=lambda: NOW, monotonic=lambda: self.mono,
                            grace_s=C["stale_limit_s"], interval_s=C["lease_renewal_interval_s"])

    def retire(self):
        L.conductor_record(self.mine, "retirement", {"host": HOST, "reason": "x", "by": "owner"})

    def drop(self):
        self.owner_writes("hosts.json", json.dumps(WITHOUT), "a smaller fleet")

    def step(self, after=1000.0):
        self.mono += after
        return self.out.step()

    def stops(self):
        return [(r.body["state"], r.body["reason"]) for r in self.mine.records(HOST) if r.kind == "stop"]


class OutTests(OutCase):
    def test_a_host_that_is_in_keeps_its_file(self):
        self.assertIsNone(self.step())
        self.assertTrue(self.file.exists())
        self.assertEqual((self.stops(), self.out.barred()), ([], False))

    def test_a_retired_one_loses_it_at_once_and_the_stop_says_why(self):
        self.retire()
        self.assertIsNone(self.step())
        self.assertFalse(self.file.exists())
        (state, why), = self.stops()
        self.assertEqual(state, "set")
        self.assertIn("retired", why)
        self.assertTrue(self.out.barred())
        self.step()
        self.assertEqual(len(self.stops()), 1)

    def test_off_the_map_it_goes_after_the_stale_limit_and_is_told(self):
        self.drop()
        self.assertIn("map", self.step())
        self.assertTrue(self.file.exists())
        self.assertTrue(self.out.barred())
        self.assertIn("map", self.step(C["stale_limit_s"] - 1))
        self.assertTrue(self.file.exists())
        self.assertIn("map", self.step(1))
        self.assertFalse(self.file.exists())
        self.assertIn("map", self.stops()[0][1])
        self.assertIn("map", self.step())

    def test_a_map_that_is_put_right_takes_nothing(self):
        self.drop()
        self.step()
        self.owner_writes("hosts.json", json.dumps(VERSION_ONE), "back")
        self.assertIsNone(self.step(C["stale_limit_s"]))
        self.assertTrue(self.file.exists())
        self.assertFalse(self.out.barred())
        self.drop()
        self.step()
        self.assertTrue(self.file.exists())         # the time is counted again

    def test_an_admission_that_only_this_clone_has_keeps_the_file(self):
        self.retire()
        self.step()
        self.mine.append("setup", {"state": "admitted", "reason": "", "answers": gone.named_out(self.mine.records(HOST), HOST)})
        self.file.write_text("{}", encoding="utf-8")
        self.assertIsNone(self.step(1))
        self.assertTrue(self.file.exists())
        self.assertEqual([state for state, _ in self.stops()], ["set", "cleared"])

    def test_a_file_that_an_admission_writes_while_it_reads_stays(self):
        self.retire()
        self.file.unlink()

        def late(*_):
            self.file.write_text("{}", encoding="utf-8")
            return gone.RETIRED
        with mock.patch("fleet.gone.why_out", side_effect=late):
            self.step()
        self.assertTrue(self.file.exists())

    def test_what_cannot_be_read_removes_nothing_and_is_told(self):
        self.retire()
        for broken in ("all_records", "host_map"):
            with mock.patch.object(self.seen, broken, side_effect=OSError("torn")):
                self.assertIn("torn", self.step())
            self.assertTrue(self.file.exists())

    def test_with_no_network_the_last_fetch_holds(self):
        self.step()
        with mock.patch.object(self.seen, "refresh", side_effect=LedgerUnreachable("down")):
            self.assertIsNone(self.step())
            self.assertTrue(self.file.exists())
            self.retire()
            self.assertIsNone(self.step())          # it stands in the clone of this host, the conductor here
        self.assertFalse(self.file.exists())

    def test_one_fetch_for_each_interval(self):
        self.step()
        for after in (10, 10, C["lease_renewal_interval_s"] - 21):
            self.step(after)
        self.assertEqual(self.looks, 1)
        self.step(1)
        self.assertEqual(self.looks, 2)

    def test_a_push_that_fails_is_told_and_the_file_is_gone(self):
        self.retire()
        self.step()
        self.file.write_text("{}", encoding="utf-8")
        with mock.patch("fleet.gone.say_enabled", return_value="the ledger push is pending"):
            self.assertIn("pending", self.step())
        self.assertFalse(self.file.exists())

    def test_one_with_no_file_has_no_role(self):
        self.file.unlink()
        self.assertIsNone(self.step())
        self.assertTrue(self.out.barred())
        self.assertEqual(self.stops(), [("set", "this host is not enabled")])


class AuthorityTests(OutCase):
    def why(self, kind="push-branch", fields=None, claim=None):
        fields = {"repo": REPO, "branch": f"{HOST}/item-1", "commit": "c"} if fields is None else fields
        authority = Authority(self.view(), HOST, DOCS)
        self.assertIsNone(authority.halted())
        return authority.why_not(kind, fields, work_claim("item-1", 3) if claim is None else claim)

    def issue(self, condition):
        return self.why("issue", {"repo": DOCS, "label": LABEL, "title": f"{HOST}: {condition}", "body": "b"}, ESCALATION)

    def test_nothing_goes_out_but_the_issue_of_this_condition(self):
        self.assign()
        self.mine.append("item", Item("item-1", 3, "implementing", "", "", "", 1, 14, REPO, "0.4.9").body())
        self.mine.push()
        self.assertIsNone(self.why())
        self.assertIsNone(self.issue("sessions"))
        for out, word in ((self.retire, "retired"), (self.drop, "map")):
            out()
            self.assertIn(word, self.why())
            self.assertIn(word, self.issue("sessions"))
            self.assertIsNone(self.issue("enabled"))

    def test_what_cannot_be_read_is_not_a_yes(self):
        self.assign()
        authority = Authority(self.view(), HOST, DOCS)
        self.assertIsNone(authority.halted())
        fields = {"repo": REPO, "branch": f"{HOST}/item-1", "commit": "c"}
        for read in ("all_records", "host_map"):
            with mock.patch.object(authority._view, read, side_effect=OSError("torn")), self.assertRaises(OSError):
                authority.why_not("push-branch", fields, work_claim("item-1", 3))          # the runner takes a failure for a refusal


class AgainTests(HandCase):
    def back(self):
        self.of(MAC).fetch()
        self.of(MAC).append("setup", {"state": "admitted", "reason": "", "answers": gone.named_out(self.mine.records(HOST), MAC)})
        self.of(MAC).push()

    def test_no_old_request_retires_it_again(self):
        for reason in ("gone", "also gone"):
            self.mine.append("retire-request", {"host": MAC, "reason": reason})
        self.mine.push()
        self.step()
        self.back()
        self.step()
        self.assertEqual(len(self.kept("retirement")), 1)
        self.assertEqual(gone.retired(self.hand._records()), set())

    def test_the_same_words_typed_again_do(self):
        def ask():
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(retire.main([MAC, "gone", "--home", str(self.home)]), 0)
        ask()
        self.step()
        self.back()
        ask()
        self.step()
        self.assertEqual(len(self.kept("retirement")), 2)
        self.assertEqual(gone.retired(self.hand._records()), {MAC})


class OwnerTests(HandCase):
    def test_a_word_that_is_typed_while_a_retired_host_is_admitted_retires_it(self):
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "dead", "by": "conductor"})
        before = set(gone.named_out(self.mine.records(HOST), MAC))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(retire.main([MAC, "sold", "--home", str(self.home)]), 0)
        self.of(MAC).fetch()
        self.of(MAC).append("setup", {"state": "admitted", "reason": "", "answers": gone.answers(self.mine.records(HOST), MAC, before)})
        self.of(MAC).push()
        self.step()
        self.assertEqual([b["by"] for b in self.kept("retirement")], ["conductor", "owner"])
        self.assertEqual(gone.retired(self.hand._records()), {MAC})


class DeathTests(JudgeCase):
    KINDS = ("first-stale", "first-dead", "first-silent", "first-outside")

    def closed_once(self):
        for kind in self.KINDS:
            L.conductor_record(self.mine, kind, {"host": MAC, "state": "open", "date": "2026-11-01T00:00:00Z", "why": "", "ticks": 0, "by": "artifacts"})
        self.step()
        self.step()
        for kind in self.KINDS:
            self.assertEqual([b["state"] for b in self.kept(kind)], ["open", "closed"], kind)

    def test_the_open_dates_of_a_retired_host_are_closed(self):
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "x", "by": "conductor"})
        self.closed_once()

    def test_the_open_dates_of_a_host_off_the_map_are_closed(self):
        fleet = {**VERSION_ONE, "hosts": [h for h in VERSION_ONE["hosts"] if h["host_id"] != MAC]}
        self.owner_writes("hosts.json", json.dumps(fleet), "one less")
        self.closed_once()

    def test_with_no_map_to_read_none_is_closed(self):
        L.conductor_record(self.mine, "first-dead", {"host": MAC, "state": "open", "date": "2026-11-01T00:00:00Z", "why": "", "ticks": 0, "by": "x"})
        with mock.patch("commands.view.LedgerView.host_map", return_value=None):
            self.step()
        self.assertEqual(len(self.kept("first-dead")), 1)

    def test_with_no_date_they_wait(self):
        L.conductor_record(self.mine, "first-dead", {"host": MAC, "state": "open", "date": "2026-11-01T00:00:00Z", "why": "", "ticks": 0, "by": "x"})
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "x", "by": "conductor"})
        self.when = None
        self.step()
        self.assertEqual(len(self.kept("first-dead")), 1)


class CommandTests(OutCase):
    COMMANDS = ((stop, ()), (retry, ("item-1",)), (retire, (MAC, "gone")), (halt, ("why",)), (level, ()), (auto_implement, ()))

    def run_it(self, module, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(auto_implement, "supervise", side_effect=AssertionError("started")):
            code = module.main([*argv, "--home", str(self.home)])
        return code, out.getvalue()

    def test_each_gives_5_off_the_map(self):
        self.drop()
        self.view().refresh()
        before = len(self.mine.records(HOST))
        for module, argv in self.COMMANDS:
            code, said = self.run_it(module, *argv)
            self.assertEqual(code, 5, module.__name__)
            self.assertIn("host map", said)
        self.assertEqual(len(self.mine.records(HOST)), before)

    def test_with_no_copy_of_a_map_each_works_as_before(self):
        with mock.patch("commands.gone.LedgerView.host_map", return_value=None):
            for module, argv in self.COMMANDS:
                if module is auto_implement:               # it goes on to start the host
                    with self.assertRaisesRegex(AssertionError, "started"):
                        self.run_it(module, *argv)
                    continue
                self.assertNotIn(gone.OFF_MAP, self.run_it(module, *argv)[1], module.__name__)

    def test_a_map_that_cannot_be_read_puts_nobody_out(self):
        broken = GitError(("show",), None, "no such ref")
        for why in (broken, OSError("torn")):
            with mock.patch("commands.gone.LedgerView.host_map", side_effect=why):
                self.assertIsNone(gone.out_here(self.mine, "control"))

    def test_a_retired_host_may_still_be_stopped(self):
        self.retire()
        self.view().refresh()
        self.assertEqual(self.run_it(stop)[0], 0)

    def test_the_script_of_a_session_opens_a_host_that_is_off_the_map(self):
        self.drop()
        self.view().refresh()
        self.assertEqual(H.opened(self.home)[1], 0)         # its tick ends it, with a record

    def test_the_preflight_asks_whether_this_host_is_out(self):
        self.view().refresh()
        out = facts.inputs(self.home, HOST, "control").out
        self.assertIsNone(out())
        self.retire()
        self.assertEqual(out(), gone.RETIRED)

    def test_auto_implement_of_a_retired_host_with_its_file_gives_4(self):
        self.retire()
        self.view().refresh()
        code, said = self.run_it(auto_implement)
        self.assertEqual(code, 4)
        self.assertIn("setup --readmit", said)


if __name__ == "__main__":
    unittest.main()
