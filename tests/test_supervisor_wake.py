"""The wake-up of the verifying workflow, by the host that holds an item."""

import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path

from tests.support import discard

from commands.protections import Answer
from ledger.records import Record
from supervisor import wake as W
from supervisor.state import State

ME, OTHER, DOCS, REPO, ITEM = "vadgr-win-01", "vadgr-linux-01", "ORG/docs", "ORG/vadgr", "vadgr-0-6-0"
HEAD, NEXT = "a" * 40, "b" * 40
CALL = ["gh", "api", "-X", "POST", "repos/ORG/docs/actions/workflows/verify.yml/dispatches", "-f", "ref=master"]


def given(host=ME, epoch=1, item=ITEM):
    return Record.new(ME, "assignment", {"item": item, "host": host, "epoch": epoch})


def state(name, head=HEAD, epoch=1, item=ITEM):
    return Record.new(ME, "item", {"item": item, "epoch": epoch, "state": name, "head": head, "from": "", "why": "", "phase": 3,
                                   "iteration": 1, "repo": REPO, "minor": "0.6"})


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.home)
        self.records, self.calls, self.mono, self.halt, self.flights = [given(), state("ready")], [], 0.0, None, []
        self.runs, self.broken, self.later = [], False, False
        self.chore = self.new()

    def new(self):
        return W.Wake(State(self.home), self, host_id=ME, docs=DOCS, records=lambda: self.records, halted=lambda: self.halt,
                      run=lambda args, timeout_s: self.calls.append(args), interval_s=120, monotonic=lambda: self.mono, start=self.start)

    def get(self, path):
        if self.broken:
            return Answer(None, None, {})
        if path == f"repos/{DOCS}":
            return Answer(200, {"default_branch": "master"}, {})
        self.assertEqual(path, f"repos/{REPO}/actions/runs?status=completed&per_page=100")
        return Answer(200, {"workflow_runs": [{"updated_at": at, "event": event, "head_branch": branch} for at, event, branch in self.runs]}, {})

    def start(self, work):
        done = Future()

        def go():
            try:
                done.set_result(work())
            except Exception as exc:
                done.set_exception(exc)
        self.flights.append(go)
        if not self.later:
            go()
        return done

    def steps(self, n=2):
        said = []
        for _ in range(n):
            said.append(self.chore.step())
            self.mono += 120
        return said

    def test_a_ready_item_wakes_it_once_also_after_a_restart(self):
        self.assertEqual(self.steps(3), [None] * 3)
        self.assertEqual(self.calls, [CALL])
        self.chore = self.new()
        self.steps()
        self.assertEqual(self.calls, [CALL])

    def test_a_new_head_wakes_it_again(self):
        self.steps()
        self.records += [state("implementing"), state("ready", NEXT)]
        self.steps()
        self.assertEqual(len(self.calls), 2)

    def test_no_other_state_wakes_it(self):
        for name in ("planned", "implementing", "gated", "proving", "released", "closed", "blocked"):
            self.records = [given(), state(name)]
            self.steps()
        self.assertEqual((self.calls, self.flights), ([], []))

    def test_only_the_host_that_holds_it_now(self):
        for records in ([given(OTHER), state("ready")], [given(), state("ready"), given(OTHER, 2)], [state("ready")],
                        [given(), given(epoch=2), state("ready")], [given(), given(OTHER), state("ready")]):
            self.records = records
            self.steps()
        self.assertEqual(self.calls, [])
        self.records = [given(OTHER), given(epoch=2), state("ready", epoch=2)]
        self.steps()
        self.assertEqual(len(self.calls), 1)

    def test_during_a_release_each_candidate_and_release_that_ends_wakes_it(self):
        self.records = [given(), state("merged")]
        self.steps()
        self.assertEqual(len(self.calls), 1)
        self.runs = [("T09", "pull_request", "x"), ("T07", "workflow_dispatch", "master"), ("T05", "push", "v0.5.0")]
        self.steps()
        self.assertEqual(len(self.calls), 2)
        for other in (("T12", "pull_request", "v1"), ("T12", "push", "master"), ("T12", "schedule", "master"), ("T12", "push", "vadgr-x"),
                      ("T12", "push", None)):
            self.runs.insert(0, other)
            self.steps()
            self.assertEqual(len(self.calls), 2, other)
        self.runs.insert(0, ("T13", "push", "v0.6.0"))
        self.steps()
        self.assertEqual(len(self.calls), 3)
        self.runs.append(("T14", "workflow_dispatch", "master"))          # begun before the others, and the last to end
        self.steps()
        self.assertEqual(len(self.calls), 4)

    def test_halt_wakes_nothing_and_its_end_does(self):
        self.halt = "stop all"
        self.steps()
        self.assertEqual((self.calls, self.flights), ([], []))
        self.halt = None
        self.steps()
        self.assertEqual(len(self.calls), 1)

    def test_github_that_does_not_answer_is_asked_again(self):
        self.broken = True
        self.assertEqual((self.steps(3), self.calls), ([None] * 3, []))
        self.broken = False
        self.steps()
        self.assertEqual(len(self.calls), 1)

    def test_it_looks_once_per_interval_and_never_twice_at_a_time(self):
        self.later = True
        self.steps(3)
        self.assertEqual(len(self.flights), 1)
        self.flights[0]()
        self.later = False
        self.assertIsNone(self.chore.step())
        self.assertEqual(len(self.flights), 2)
        self.mono += 119
        self.chore.step()
        self.assertEqual(len(self.flights), 2)

    def test_a_record_that_cannot_be_read_keeps_no_other_item_from_it(self):
        torn = Record.new(ME, "item", {"item": "cua-0-8-0", "epoch": 1})
        self.records += [given(item="cua-0-8-0"), torn]
        self.steps()
        self.assertEqual(len(self.calls), 1)

    def test_two_items_are_one_wake_up(self):
        self.records += [given(item="cua-0-8-0"), state("ready", item="cua-0-8-0")]
        self.steps()
        self.assertEqual(len(self.calls), 1)
        self.records += [state("implementing"), state("ready", NEXT)]          # one of the two has changed
        self.steps()
        self.assertEqual(len(self.calls), 2)


if __name__ == "__main__":
    unittest.main()
