import os
import unittest
from unittest import mock

from tests.support import retirement      # it puts the skill on the path

from commands.machine_lock import Holder, MachineLock, read_holder

from tests.fake_github import DOCS
from tests.test_setup_steps import LOCK_PLATFORM, StepsCase
from tests.test_toolchain import Machine

from commands import setup
from commands.admission import Outcome
from ledger.store import LedgerUnreachable

PASS = [Outcome("a", "pass", "", "h1", 3, 12), Outcome("b", "pass", "", "h1", 1, 0)]
FAIL = [PASS[0], Outcome("b", "fail", "exit 1", "h1", 1, 0)]
ABSENT = Outcome("b", "absent", "no script", "h1", 0, 0)
BLOCKED = [PASS[0], Outcome("b", "blocked", "no producer", "", 0, 0)]


class AdmissionCase(StepsCase):
    def admitted_by(self, outcomes, *extra, **kwargs):
        self.calls = []

        def admit(work, platform, products):
            self.calls.append((work.host_id, platform, products, (self.home / "enabled").exists()))
            return outcomes

        self.admit = admit
        return self.run_setup(*extra, **kwargs)

    def enabled(self) -> bool:
        return (self.home / "enabled").exists()

    def setup_states(self, host_id="vadgr-win-01") -> list[str]:
        return [r["body"]["state"] for r in self.record(host_id) if r["kind"] == "setup"]


class AdmissionTests(AdmissionCase):
    def test_setup_admits_only_on_a_full_pass(self):
        code, out = self.admitted_by(PASS)
        self.assertEqual((code, self.states()[10]), (0, "pass"), out)
        self.assertTrue(self.enabled())
        self.assertEqual(self.setup_states(), ["waiting", "admitted"])
        cells = [r["body"] for r in self.record() if r["kind"] == "admission"]
        self.assertEqual(cells, [
            {"cell": "a", "result": "pass", "why": "", "head": "h1", "seconds": 3, "count": 12},
            {"cell": "b", "result": "pass", "why": "", "head": "h1", "seconds": 1, "count": 0}])

    def test_a_failed_cell_is_not_a_host(self):
        code, _ = self.admitted_by(FAIL)
        self.assertEqual((code, self.states()[10]), (1, "refused"))
        self.assertFalse(self.enabled())
        self.assertEqual(self.setup_states(), ["waiting", "not a host"])
        self.assertIn("b", self.reasons(10)[0])

    def test_a_blocked_cell_waits(self):
        code, _ = self.admitted_by(BLOCKED)
        self.assertEqual((code, self.states()[10]), (1, "blocked"))
        self.assertFalse(self.enabled())
        self.assertEqual(self.setup_states()[-1], "waiting")
        self.assertIn("no producer", self.reasons(10)[0])

    def test_a_failure_wins_over_a_block(self):
        self.admitted_by([FAIL[1], BLOCKED[1]])
        self.assertEqual(self.setup_states()[-1], "not a host")

    def test_no_cell_at_all_admits_nobody(self):
        self.admitted_by([])
        self.assertFalse(self.enabled())
        self.assertNotEqual(self.setup_states()[-1], "admitted")

    def test_a_second_run_keeps_the_admission_and_runs_no_cell(self):
        self.admitted_by(PASS)
        before = self.record()
        code, _ = self.admitted_by(FAIL)
        self.assertEqual((code, self.calls), (0, []))
        self.assertTrue(self.enabled())
        self.assertEqual(self.setup_states()[-1], "admitted")
        # Only the steps record may differ, since step 10 of the first run was not in it.
        self.assertEqual([r for r in self.record() if r["kind"] != "setup-steps"],
                         [r for r in before if r["kind"] != "setup-steps"])

    def test_readmit_removes_enabled_first_and_runs_again(self):
        self.admitted_by(PASS)
        code, _ = self.admitted_by(FAIL, "--readmit")
        self.assertEqual(self.calls[0][3], False)
        self.assertFalse(self.enabled())
        self.assertEqual(self.setup_states()[-1], "not a host")
        self.admitted_by(PASS, "--readmit")
        self.assertTrue(self.enabled())
        self.assertEqual(self.setup_states()[-1], "admitted")

    def test_an_admission_answers_what_put_the_host_out(self):
        self.admitted_by(PASS)
        led = setup.Ledger(self.tmp / "mac", "vadgr-macos-01", self.url(DOCS))
        led.create_or_join(None)
        led.append("retire-request", {"host": "vadgr-win-01", "reason": "x"})
        retirement(led, "vadgr-win-01")
        led.push()
        named = sorted(r.id for r in led.records("vadgr-macos-01") if r.kind.startswith("retire"))
        self.admitted_by(FAIL, "--readmit")
        self.assertNotIn("answers", [r["body"] for r in self.record() if r["kind"] == "setup"][-1])
        self.admitted_by(PASS, "--readmit")
        self.assertEqual([r["body"] for r in self.record() if r["kind"] == "setup"][-1], {"state": "admitted", "reason": "", "answers": named})
        self.assertTrue(self.enabled())

    def test_it_answers_what_the_conductor_wrote_while_the_test_ran(self):
        led = setup.Ledger(self.tmp / "mac", "vadgr-macos-01", self.url(DOCS))

        def during(work, platform, products):
            led.create_or_join(None)
            retirement(led, "vadgr-win-01")
            led.push()
            return PASS
        self.admit = during
        self.run_setup()
        named = [r.id for r in led.records("vadgr-macos-01") if r.kind == "retirement"]
        last = [r["body"] for r in self.record() if r["kind"] == "setup"][-1]
        self.assertEqual((last["state"], last.get("answers"), len(named)), ("admitted", named, 1))

    def test_the_owners_word_while_the_test_ran_holds(self):
        """It was typed after the owner asked for this admission, so it is the newer one."""
        self.admitted_by(PASS)
        led = setup.Ledger(self.tmp / "mac", "vadgr-macos-01", self.url(DOCS))
        led.create_or_join(None)
        led.append("retire-request", {"host": "vadgr-win-01", "reason": "before"})
        led.push()
        before = [r.id for r in led.records("vadgr-macos-01") if r.kind == "retire-request"]
        served = []

        def during(work, platform, products):
            led.append("retire-request", {"host": "vadgr-win-01", "reason": "now"})
            for request in (before[0], led.records("vadgr-macos-01")[-1].id):
                retirement(led, "vadgr-win-01", request=request)
                served.append(led.records("vadgr-macos-01")[-1].id)
            led.push()
            return PASS
        self.admit = during
        self.run_setup("--readmit")
        last = [r["body"] for r in self.record() if r["kind"] == "setup"][-1]
        # The request that was there before, and the retirement that it gave, also when that came late.
        self.assertEqual((last["state"], last.get("answers")), ("admitted", sorted([*before, served[0]])))

    def test_a_ledger_that_cannot_be_read_before_the_test_runs_no_cell(self):
        with mock.patch.object(setup, "_ledger_now", side_effect=[[], LedgerUnreachable("no network")]):       # step 8 still reads it
            code, _ = self.admitted_by(PASS)
        self.assertEqual((code == 0, self.calls, self.enabled()), (False, [], False))
        self.assertIn("no network", self.reasons(10)[0])

    def test_a_plain_run_on_a_retired_host_tests_it_again(self):
        for now, enabled in ((FAIL, False), (PASS, True)):
            with self.subTest(enabled=enabled):
                self.admitted_by(PASS, "--readmit")
                led = setup.Ledger(self.tmp / f"mac-{enabled}", "vadgr-macos-01", self.url(DOCS))
                led.create_or_join(None)
                retirement(led, "vadgr-win-01")
                led.push()
                named = [r.id for r in led.records("vadgr-macos-01") if r.kind == "retirement"][-1]
                self.calls.clear()
                self.admitted_by(now)
                self.assertEqual(self.setup_states()[-2:], ["waiting", "admitted" if enabled else "not a host"])
                self.assertEqual((bool(self.calls), self.enabled()), (True, enabled))
                last = [r["body"] for r in self.record() if r["kind"] == "setup"][-1]
                self.assertEqual(named in last.get("answers", []), enabled)

    def test_readmit_on_a_machine_that_is_now_refused_leaves_it_not_enabled(self):
        self.admitted_by(PASS)
        self.machine.github.scopes = "repo"
        self.admitted_by(PASS, "--readmit")
        self.assertFalse(self.enabled())

    def test_a_plain_run_that_is_refused_does_not_remove_enabled(self):
        self.admitted_by(PASS)
        self.machine.github.scopes = "repo"
        self.admitted_by(PASS)
        self.assertTrue(self.enabled())

    def test_a_blocked_step_is_never_admitted_and_runs_no_cell(self):
        self.machine.machine = Machine(absent=["node"])
        self.admitted_by(PASS, elevated=False)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.enabled())
        self.assertEqual(self.states()[10], "blocked")

    def test_what_the_product_does_not_have_holds_nobody_back(self):
        code, out = self.admitted_by([PASS[0], ABSENT])
        self.assertEqual((code, self.enabled(), self.setup_states()[-1]), (0, True, "admitted"), out)
        self.assertIn(("b", "absent", "no script"), [(r["body"]["cell"], r["body"]["result"], r["body"]["why"]) for r in self.record()
                                                     if r["kind"] == "admission"])

    def test_only_absent_rows_admit_nobody(self):
        self.admitted_by([ABSENT])
        self.assertEqual((self.enabled(), self.setup_states()[-1]), (False, "waiting"))

    def test_absent_hides_no_failure_and_no_wait(self):
        for row, state in ((FAIL[1], "not a host"), (BLOCKED[1], "waiting")):
            self.admitted_by([PASS[0], ABSENT, row])
            self.assertEqual((self.enabled(), self.setup_states()[-1]), (False, state))

    def test_a_wsl_host_is_admitted_by_its_own_rows(self):
        code, out = self.admitted_by(PASS, platform="wsl")
        self.assertEqual([c[1] for c in self.calls], ["wsl"], out)
        self.assertEqual(self.setup_states("vadgr-wsl-01"), ["waiting", "admitted"])

    def test_an_admission_that_cannot_be_recorded_enables_nothing(self):
        real = setup.register.register

        def register(ledger, state, *rest):
            return "the ledger push is pending" if state == "admitted" else real(ledger, state, *rest)

        with mock.patch.object(setup.register, "register", register):
            code, _ = self.admitted_by(PASS)
        self.assertEqual((code, self.states()[10]), (1, "blocked"))
        self.assertFalse(self.enabled())

    def test_a_ledger_that_refuses_the_cell_records_is_a_reason_not_a_crash(self):
        real = setup.Ledger.append

        def append(ledger, kind, body):
            if kind == "admission":
                raise setup.LedgerConflict("a stray file in the ledger clone")
            return real(ledger, kind, body)

        with mock.patch.object(setup.Ledger, "append", append):
            code, _ = self.admitted_by(PASS)
        self.assertEqual((code, self.states()[10]), (1, "blocked"))
        self.assertIn("a stray file in the ledger clone", " ".join(self.reasons(10)))
        self.assertFalse(self.enabled())

    def test_a_readmit_that_cannot_read_the_control_branch_keeps_enabled(self):
        # Nothing has run, so the host stays what the ledger says it is.
        self.admitted_by(PASS)
        (self.hub / f"{DOCS}.git").rename(self.tmp / "docs-gone.git")
        code, _ = self.admitted_by(PASS, "--readmit")
        self.assertEqual(code, 7)
        self.assertTrue(self.enabled())

    def test_an_admitted_host_with_a_step_now_blocked_stays_admitted_and_records_the_step(self):
        # Only --readmit, a retirement or the host map take enabled away.
        self.admitted_by(PASS)
        self.machine.machine = Machine(absent=["node"])
        code, _ = self.admitted_by(PASS, elevated=False)
        self.assertEqual((code, self.calls), (1, []))
        self.assertTrue(self.enabled())
        self.assertEqual(self.setup_states()[-1], "admitted")
        steps = [r for r in self.record() if r["kind"] == "setup-steps"][-1]["body"]["steps"]
        self.assertEqual({s["step"]: s["state"] for s in steps}[4], "blocked")

    def test_the_cells_run_under_the_machine_lock(self):
        held = []

        def admit(work, platform, products):
            holder = read_holder(self.home, LOCK_PLATFORM)
            held.append((holder.host_id, holder.cell) if holder else None)
            return PASS

        self.admit = admit
        self.run_setup()
        self.assertEqual(held, [("vadgr-win-01", "setup")])
        self.assertIsNone(read_holder(self.home, LOCK_PLATFORM))

    def test_the_tools_are_installed_under_the_machine_lock(self):
        self.machine.machine = Machine(absent=["node"])
        node = next(t for t in setup.toolchain.TOOLS if t.name == "node").install["windows"].commands
        real, held = self.machine.machine, []

        def machine(args, timeout_s):
            if args in node:
                holder = read_holder(self.home, LOCK_PLATFORM)
                held.append(holder.cell if holder else None)
            return real(args, timeout_s)

        self.machine.machine = machine
        self.run_setup()
        self.assertEqual(held, ["setup"])

    def test_a_machine_lock_held_by_another_cell_stops_setup_before_any_step(self):
        # Another heavy cell, or a second setup on this home: nothing runs,
        # and the next run starts again.
        other = Holder(host_id="vadgr-win-01", session="s", cell="install", started_at="2026-12-03T00:00:00Z",
                       pid=os.getpid())
        with MachineLock(self.home, other, platform=LOCK_PLATFORM):
            code, out = self.admitted_by(PASS)
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn("install", " ".join(out))
        self.assertFalse((self.home / "logs" / "setup.json").exists())
        self.assertFalse(self.enabled())

    def test_a_machine_lock_that_cannot_be_taken_is_a_reason_not_a_crash(self):
        def refused(lock, timeout_s=None):
            raise PermissionError(13, "Access is denied")

        with mock.patch.object(setup.machine_lock.MachineLock, "acquire", refused):
            code, out = self.admitted_by(PASS)
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn("Access is denied", " ".join(out))

    def test_the_cells_run_for_this_host(self):
        self.admitted_by(PASS)
        self.assertEqual(self.calls, [("vadgr-win-01", "windows", ["ORG/vadgr", "ORG/vadgr-mobile"], False)])


if __name__ == "__main__":
    unittest.main()
