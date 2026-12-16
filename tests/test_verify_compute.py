"""The compute job: over a record the fetch job wrote from clones the test builds, the run's inputs,
each pull request's gates, the brake, the selection of the merges, the decision file and the entry.
Nothing reaches a host: the stand-in answers the fetch, and compute reads the record alone."""

import ast
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oracle.brake import OFF, Brake
from tests.compute_world import (APP, BOT, DOCS, FOLDER, OWNER, SKILL, VADGR, World, item_body, ledger_lines, line,
                                 owner_files)
from tests.support import discard
from verify import checks, compute, fetch as F
from verify.checks import Finding
from verify.compute import Entry, decide, main, read_run, select, stricter
from verify.decision import dump, load
from verify.pulls import Pull
from verify.record import Record
from verify.verdict import Verdict, dump as verdict

SKILL_ROOT = Path(__file__).resolve().parents[1]
H = {n: f"{n:040x}" for n in range(1, 200)}
TAKEN = "this run's merge into the documents is taken"


def waits(number: int, repo: str = VADGR) -> str:
    return f"waits for the product pull request {repo} #{number} open on its branch"


class ComputeCase(unittest.TestCase):
    """One world per class; each test's changes to a branch are put back after it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = World(cls.tmp / "world")

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    def setUp(self):
        self.gh = self.w.github()

    def store(self) -> Path:
        path = Path(tempfile.mkdtemp())
        self.addCleanup(discard, path)
        return path

    def record(self, sha: str | None = None) -> Record:
        return self.w.fetched(self.gh, self.store(), sha)

    def decided(self, sha: str | None = None):
        return decide(self.record(sha))

    def keep(self, clone, branch: str) -> None:
        self.addCleanup(self.w.put_back, clone, branch, self.w.ref(clone, branch))

    def control(self, **changes) -> None:
        self.keep(self.w.docs, "control")
        self.w.control(owner_files(**changes))

    def ledger(self, lines_=None, by_host=None) -> None:
        self.keep(self.w.docs, "ledger")
        self.w.ledger(lines_ or [], by_host)

    def plain_ledger(self) -> list[str]:
        return ledger_lines(self.w.head, self.w.qualified)

    @staticmethod
    def pull(d, repo, number) -> dict:
        return next(p for p in d.pulls if (p["repo"], p["number"]) == (repo, number))

    def findings(self, d, repo, number) -> list:
        return self.pull(d, repo, number)["findings"]

    def gates(self, d, repo, number) -> set:
        return {(f[0], f[1]) for f in self.findings(d, repo, number)}

    @staticmethod
    def merged(d) -> list:
        return [(m["repo"], m["number"], m["after"]) for m in d.merges]

    def design_pull(self, number: int = 11) -> str:
        self.keep(self.w.docs, "vadgr/4.2/design")
        head = self.w.on(self.w.docs, "vadgr/4.2/design", {"designs/4.2.md": "the design\n"}, parents=[self.w.docs_tip])
        self.w.open(self.gh, DOCS, number, head, "vadgr/4.2/design", self.w.docs_tip)
        return head


# -- the whole run ------------------------------------------------------------------------------

class PlainTests(ComputeCase):
    def test_a_product_and_its_open_evidence_pull_request_merge_the_evidence_last(self):
        d = self.decided()
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])
        self.assertEqual([(p["repo"], p["number"], p["findings"]) for p in d.pulls], [(DOCS, 9, []), (VADGR, 5, [])])
        product = self.pull(d, VADGR, 5)
        self.assertEqual(product["evidence"], {"commit": self.w.evidence, "pull": 9})
        self.assertEqual((product["kind"], product["item"], product["mode"], product["branch"]), ("item", "x", "B", "vadgr/4.2/x"))
        self.assertIsNone(self.pull(d, DOCS, 9)["evidence"])
        self.assertEqual([m["review_app"] for m in d.merges], [APP, APP])
        self.assertEqual([m["head"] for m in d.merges], [self.w.head, self.w.evidence])
        self.assertEqual(d.mode, {"record": "B", "open": "4.2", "why": ""})
        self.assertEqual(d.ceiling, {"level": "L4", "frozen": False, "why": ""})
        self.assertFalse(d.halt)

    def test_the_pull_requests_are_in_the_records_order_documents_skill_then_products(self):
        self.design_pull()
        self.w.open(self.gh, SKILL, 3, self.w.skill_head, "vadgr-win-01/better", self.w.skill_tip)
        d = self.decided()
        self.assertEqual([(p["repo"], p["number"]) for p in d.pulls], [(DOCS, 9), (DOCS, 11), (SKILL, 3), (VADGR, 5)])
        self.assertEqual(self.merged(d), [(SKILL, 3, None), (VADGR, 5, None), (DOCS, 9, 1)])
        self.assertEqual(self.findings(d, DOCS, 11), [["merge", "held", TAKEN]])
        self.assertEqual(self.pull(d, SKILL, 3)["mode"], "B")


class RunTests(ComputeCase):
    def test_halt_as_a_file_or_a_folder_merges_nothing(self):
        for name, files in (("file", {"HALT": "stop\n"}), ("folder", {"HALT/why.txt": "stop\n"})):
            with self.subTest(name=name):
                self.control(**files)
                d = self.decided()
                self.assertTrue(d.halt)
                self.assertEqual(d.merges, [])
                self.assertEqual(self.findings(d, VADGR, 5), [["merge", "held", "HALT"]])
                self.assertEqual(self.findings(d, DOCS, 9), [["merge", "held", "HALT"]])

    def test_a_file_named_halt_below_the_top_is_no_halt(self):
        self.control(**{"notes/HALT": "x\n"})
        self.assertFalse(self.decided().halt)

    def test_the_ceiling_absent_is_l4_and_one_that_cannot_be_read_is_l0_frozen(self):
        self.assertNotIn("authority/ceiling.json", owner_files())
        d = self.decided()
        self.assertEqual((d.ceiling["level"], d.ceiling["frozen"]), ("L4", False))
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])
        self.control(**{"authority/ceiling.json": "not json"})
        d = self.decided()
        self.assertEqual((d.ceiling["level"], d.ceiling["frozen"]), ("L0", True))
        self.assertIn("cannot be read", d.ceiling["why"])
        self.assertEqual(d.merges, [])
        self.assertEqual(self.findings(d, VADGR, 5), [["merge", "held", "the ceiling is L0"]])

    def test_l2_merges_nothing_and_l3_merges(self):
        for level, merges in (("L2", []), ("L3", [(VADGR, 5, None), (DOCS, 9, 0)])):
            with self.subTest(level=level):
                self.control(**{"authority/ceiling.json": json.dumps({"schema": 1, "ceiling": level, "frozen": False})})
                self.assertEqual(self.merged(self.decided()), merges)

    def test_owner_files_the_validators_refuse_end_the_run(self):
        constants = json.loads(owner_files()["constants.json"])
        del constants["python"]
        hosts = json.loads(owner_files()["hosts.json"])
        hosts["schema"] = 2
        settings = json.loads(owner_files()["authority/settings.json"])
        settings["recorded"] = {}
        cases = {"constants": {"constants.json": json.dumps(constants)}, "hosts": {"hosts.json": json.dumps(hosts)},
                 "settings": {"authority/settings.json": json.dumps(settings)}, "no settings": {"authority/settings.json": None}}
        for name, files in cases.items():
            with self.subTest(name=name):
                self.control(**files)
                with mock.patch.object(F, "validate_constants", return_value=[]), \
                        mock.patch.object(F, "validate_hosts", return_value=[]), \
                        mock.patch.object(F, "settings", return_value=(json.loads(owner_files()["authority/settings.json"]), [])):
                    record = self.record()
                with self.assertRaises(ValueError):
                    read_run(record)
                self.assertEqual(self.run_main(record), (1, False))

    def test_settings_naming_other_documents_end_the_run(self):
        other = json.loads(owner_files()["authority/settings.json"])
        other["docs"] = "ORG/elsewhere"
        self.control(**{"authority/settings.json": json.dumps(other)})
        original = F.Job.repositories

        def unchecked(job):
            job.settings = {**job.settings, "docs": DOCS}
            original(job)
        with mock.patch.object(F.Job, "repositories", unchecked):
            record = self.record()
        with self.assertRaisesRegex(ValueError, "other documents"):
            read_run(record)

    def run_main(self, record) -> tuple[int, bool]:
        out = self.store() / "decision.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--store", str(record.store), "--record", record.digest, "--out", str(out)])
        return code, out.exists()

    def test_ledger_files_are_read_in_gits_order_and_a_host_gone_from_the_map_is_read(self):
        rest = self.plain_ledger()[1:]
        ready = line("vadgr-win", "item", item_body(self.w.head), 1)
        implementing = line("vadgr-win-01", "item", item_body(self.w.head, state="implementing"), 1)
        self.ledger(by_host={"vadgr-win": [ready] + rest, "vadgr-win-01": [implementing]})
        d = self.decided()
        self.assertNotIn("item", {f[0] for f in self.findings(d, VADGR, 5)})
        self.ledger(by_host={"vadgr-win": [implementing.replace("vadgr-win-01", "vadgr-win")] + rest,
                             "vadgr-win-01": [ready.replace("vadgr-win", "vadgr-win-01")]})
        d = self.decided()
        self.assertIn(["item", "wait", "the item is implementing"], self.findings(d, VADGR, 5))

    def raw_ledger(self, data: bytes) -> None:
        self.keep(self.w.docs, "ledger")
        kept = dict(self.w.docs.files)
        try:
            self.w.docs.files = {"README.md": "the ledger\n", "hosts/vadgr-win-01/records.jsonl": data}
            self.w.docs.commit(message="records", parents=[], branch="ledger")
        finally:
            self.w.docs.files = kept

    def test_a_record_of_a_newer_schema_ends_the_run_and_an_older_one_does_not(self):
        lines = self.plain_ledger()
        newer = json.loads(line("vadgr-win-01", "item", item_body(self.w.head, state="implementing", epoch=2), 7))
        for schema, ends in ((2, True), (0, False)):
            with self.subTest(schema=schema):
                self.ledger(lines + [json.dumps({**newer, "schema": schema}, sort_keys=True)])
                if ends:
                    with self.assertRaisesRegex(ValueError, "newer"):
                        read_run(self.record())
                else:
                    self.assertNotIn("item", {f[0] for f in self.findings(self.decided(), VADGR, 5)})

    def test_a_line_torn_inside_a_character_is_skipped_as_the_hosts_skip_it(self):
        torn = '{"schema":1,"id":"t","host":"vadgr-win-01","kind":"item","at":"x","body":{"why":"\u00e9'.encode("utf-8")[:-1]
        self.raw_ledger("".join(r + "\n" for r in self.plain_ledger()).encode("utf-8") + torn + b"\n")
        self.assertNotIn("item", {f[0] for f in self.findings(self.decided(), VADGR, 5)})

    def test_an_idle_record_gives_no_pulls_and_no_merges_and_still_the_brake(self):
        self.gh.lists = {k: v for k, v in self.gh.lists.items() if "state=open" not in k}
        d = self.decided()
        self.assertEqual((d.pulls, d.merges, d.reruns), ([], [], []))
        self.assertEqual((d.brake["state"], d.brake_why), ("off", ""))
        self.assertEqual(d.mode, {"record": "B", "open": None, "why": ""})
        self.assertEqual(load(dump(d)), d)

    def test_a_tip_that_is_not_the_runs_commit_ends_the_run(self):
        record = self.record()
        run = dict(record.run, sha=self.w.evidence)
        moved = Record(record.store, run, record.skill, record.rows, record.unfetched, record.digest)
        with self.assertRaises(ValueError):
            read_run(moved)


class BrakeTests(ComputeCase):
    ON = Brake("on", "2026-12-18T00:00:00Z", "2026-12-25T00:00:00Z", ("vadgr 0.7.0",))

    def test_the_computed_brake_on_wins_over_a_ledger_off(self):
        self.assertEqual(stricter(self.ON, OFF), self.ON)

    def test_a_ledger_on_is_kept_over_a_computed_off(self):
        self.assertEqual(stricter(OFF, self.ON), self.ON)
        self.assertEqual(stricter(OFF, None), OFF)
        self.assertEqual(stricter(self.ON, None), self.ON)
        self.assertEqual(stricter(OFF, OFF), OFF)

    def test_of_two_on_the_later_lift_the_earlier_trip_and_the_union_of_the_minors(self):
        other = Brake("on", "2026-12-17T00:00:00Z", "2026-12-24T00:00:00Z", ("vadgr 0.6.0", "vadgr 0.7.0"))
        want = Brake("on", "2026-12-17T00:00:00Z", "2026-12-25T00:00:00Z", ("vadgr 0.6.0", "vadgr 0.7.0"))
        self.assertEqual(stricter(self.ON, other), want)
        self.assertEqual(stricter(other, self.ON), want)
        never = Brake("on", None, None, ())
        self.assertEqual(stricter(self.ON, never).lifts_after, None)

    def test_a_ledger_brake_of_another_shape_raises(self):
        for bad in (Brake("maybe", None, None, ()), Brake("on", 3, None, ()), Brake("on", None, None, (1,))):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    stricter(OFF, bad)

    def brake_record(self, state="on", minors=("vadgr 0.7.0",)) -> str:
        return line("vadgr-win-01", "brake", {"state": state, "tripped_at": "2026-12-18T00:00:00Z",
                                              "lifts_after": "2026-12-25T00:00:00Z", "minors": list(minors), "lease": [1, 1]}, 99)

    def test_a_ledger_brake_on_is_in_the_decision_and_no_merge_reads_it(self):
        self.ledger(self.plain_ledger() + [self.brake_record()])
        d = self.decided()
        self.assertEqual(d.brake, {"state": "on", "tripped_at": "2026-12-18T00:00:00Z", "lifts_after": "2026-12-25T00:00:00Z",
                                   "minors": ["vadgr 0.7.0"], "computed": []})
        self.assertEqual(d.brake_why, "")
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])

    def test_the_freeze_stops_no_merge(self):
        self.control(**{"authority/ceiling.json": json.dumps({"schema": 1, "ceiling": "L4", "frozen": True})})
        d = self.decided()
        self.assertTrue(d.ceiling["frozen"])
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])

    def test_an_oracle_reading_that_fails_gives_no_brake_and_a_reason_and_the_merges_stand(self):
        record = self.record()
        with mock.patch.object(compute, "oracle_compute", side_effect=ValueError("a commit list was not read")):
            d = decide(record)
        self.assertIsNone(d.brake)
        self.assertIn("a commit list was not read", d.brake_why)
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])
        self.ledger(self.plain_ledger() + [line("vadgr-win-01", "brake", {"state": "on", "minors": 3, "lease": [1, 1]}, 99)])
        d = self.decided()
        self.assertIsNone(d.brake)
        self.assertTrue(d.brake_why)

    def test_the_computed_brake_is_read_with_the_owners_constants_at_the_runs_start(self):
        record = self.record()
        with mock.patch.object(compute, "brake", return_value=self.ON) as spy:
            d = decide(record)
        self.assertEqual(spy.call_args.args[1:], ("2026-12-20T00:00:00Z", 2, 7 * 86400))
        self.assertEqual((d.brake["state"], d.brake["computed"]), ("on", ["vadgr 0.7.0"]))
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])


# -- one pull request -----------------------------------------------------------------------------

class GateTests(ComputeCase):
    def test_a_red_check_refuses_and_compare_waits_for_a_green_row(self):
        self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"][0]["conclusion"] = "failure"
        real = compute.compare

        def only_green(repo, *args):
            if repo == "vadgr":
                raise AssertionError("compare ran over a row that is not green")
            return real(repo, *args)
        with mock.patch.object(compute, "compare", side_effect=only_green):
            d = self.decided()
        self.assertIn(["ci", "refused", "not green: test"], self.findings(d, VADGR, 5))
        self.assertIn(["merge", "held", waits(5)], self.findings(d, DOCS, 9))
        self.assertEqual(d.merges, [])

    def test_compare_lines_are_findings_of_their_kind(self):
        head = self.w.product_head("y", {"CODEOWNERS": "* @someone\n", "src/a.rs": "3\n"})
        self.keep(self.w.product, "vadgr/4.2/y")
        self.w.open(self.gh, VADGR, 6, head, "vadgr/4.2/y", self.w.tip)
        d = self.decided()
        kinds = {f[1] for f in self.findings(d, VADGR, 6) if f[0] == "compare"}
        self.assertIn("owner", kinds)
        self.assertTrue(all(f[2].startswith("[") for f in self.findings(d, VADGR, 6) if f[0] == "compare"))

    def test_a_host_style_branch_in_a_product_is_refused(self):
        head = self.w.product_head("z", {"src/a.rs": "4\n"})
        self.keep(self.w.product, "vadgr/4.2/z")
        self.w.open(self.gh, VADGR, 7, head, "vadgr-win-01/z", self.w.tip)
        d = self.decided()
        self.assertIn(["branch", "refused", "names no iteration branch"], self.findings(d, VADGR, 7))
        self.assertEqual(self.pull(d, VADGR, 7)["kind"], "other")

    def test_no_review_app_is_the_owners_and_merges_nothing(self):
        for full in (DOCS, VADGR):
            self.gh.fixture[f"repos/{full}/rules/branches/main"] = []
        d = self.decided()
        self.assertIn(["review", "owner", "the rules name no review app"], self.findings(d, VADGR, 5))
        self.assertIn(["review", "owner", "the rules name no review app"], self.findings(d, DOCS, 9))
        self.assertEqual(d.merges, [])

    def test_a_review_of_another_diff_waits(self):
        runs = self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"]
        said = json.loads(runs[1]["output"]["summary"])
        runs[1]["output"]["summary"] = verdict(Verdict("pass", "claude-fable-5-2", "5" * 64, said["evidence"], said["manifest"]))
        d = self.decided()
        self.assertIn(["review", "wait", "the review is of another diff"], self.findings(d, VADGR, 5))

    def test_two_open_evidence_pull_requests_on_the_branch_refuse_the_product(self):
        self.keep(self.w.docs, "other-x")
        other = self.w.evidence_head("x", log="another run\n", branch="other-x")
        self.w.open(self.gh, DOCS, 10, other, "vadgr/4.2/x", self.w.docs_tip, evidence_at=(other, FOLDER))
        d = self.decided()
        self.assertIn(["evidence", "refused", "two open evidence pull requests on the branch"], self.findings(d, VADGR, 5))
        self.assertIsNone(self.pull(d, VADGR, 5)["evidence"])
        self.assertEqual(d.merges, [])

    def test_an_item_whose_evidence_is_at_the_tip_merges_with_no_slot_and_a_design_takes_the_slot(self):
        self.keep(self.w.docs, "main")
        tip = self.w.on(self.w.docs, "main", {f"{FOLDER}.gitattributes": "* -text\n", f"{FOLDER}windows/run.log": "the windows run passed\n"})
        self.gh = self.w.github()
        self.gh.lists[f"repos/{DOCS}/pulls?state=open&base=main&sort=created&direction=asc&"] = []
        self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"] = self.w.passed(
            self.w.product, self.w.tip, self.w.head, (tip, FOLDER))
        head = self.w.on(self.w.docs, "vadgr/4.2/design", {"designs/4.2.md": "the design\n"}, parents=[tip])
        self.keep(self.w.docs, "vadgr/4.2/design")
        self.w.open(self.gh, DOCS, 11, head, "vadgr/4.2/design", tip)
        d = self.decided(tip)
        self.assertEqual(self.pull(d, VADGR, 5)["evidence"], {"commit": tip, "pull": None})
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 11, None)])

    def test_a_record_of_the_wrong_iteration_is_refused(self):
        self.ledger([line("vadgr-win-01", "item", item_body(self.w.head, iteration=1), 1)] + self.plain_ledger()[1:])
        d = self.decided()
        self.assertIn(["item", "refused", "the item is of iteration 4.1"], self.findings(d, VADGR, 5))


class DigestTests(ComputeCase):
    def summary(self, full, head) -> dict:
        return json.loads(self.gh.checks[f"repos/{full}/commits/{head}/check-runs?"][1]["output"]["summary"])

    def test_the_items_evidence_digest_at_its_evidence_commit_equals_its_evidence_pull_requests_at_its_head(self):
        product, evidence = self.summary(VADGR, self.w.head), self.summary(DOCS, self.w.evidence)
        self.assertEqual(product["evidence"], evidence["evidence"])
        d = self.decided()
        self.assertNotIn("review", {f[0] for p in d.pulls for f in p["findings"]})

    def test_a_design_pull_requests_evidence_digest_is_the_empty_lists(self):
        head = self.design_pull()
        self.assertEqual(self.summary(DOCS, head)["evidence"], checks.evidence_digest({}, ""))
        d = self.decided()
        self.assertEqual(self.findings(d, DOCS, 11), [["merge", "held", TAKEN]])


class ApprovalTests(ComputeCase):
    MODE_A = json.dumps({"schema": 1, "mode": "A", "since": "2026-12-01T00:00:00Z"})

    def approve(self, full, number, head):
        self.gh.lists[f"repos/{full}/pulls/{number}/reviews?"] = [
            {"user": {"login": OWNER}, "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-18T00:00:00Z"}]

    def test_in_mode_a_each_pull_request_waits_for_the_owners_approval_of_its_head(self):
        self.control(**{"authority/mode.json": self.MODE_A})
        d = self.decided()
        self.assertEqual(self.pull(d, VADGR, 5)["mode"], "A")
        self.assertIn(["approval", "wait", f"the owner has not approved {self.w.head[:12]}"], self.findings(d, VADGR, 5))
        self.assertIn("approval", {f[0] for f in self.findings(d, DOCS, 9)})
        self.approve(VADGR, 5, self.w.head)
        self.approve(DOCS, 9, self.w.evidence)
        d = self.decided()
        self.assertEqual(self.merged(d), [(VADGR, 5, None), (DOCS, 9, 0)])

    def test_an_approval_of_another_head_waits(self):
        self.control(**{"authority/mode.json": self.MODE_A})
        self.approve(VADGR, 5, self.w.tip)
        self.approve(DOCS, 9, self.w.evidence)
        d = self.decided()
        self.assertIn("approval", {f[0] for f in self.findings(d, VADGR, 5)})

    def test_a_design_merged_before_his_approval_is_the_owners_in_an_a_iteration(self):
        self.control(**{"authority/mode.json": self.MODE_A})
        self.approve(VADGR, 5, self.w.head)
        self.approve(DOCS, 9, self.w.evidence)
        design = {"number": 2, "created_at": "2026-12-06T00:00:00Z", "merged_at": "2026-12-07T00:00:00Z",
                  "head": {"ref": "vadgr/4.2/design", "sha": self.w.docs_tip}, "user": {"login": BOT}}
        self.gh.lists[f"repos/{DOCS}/pulls?state=all&sort=created&direction=desc&"] = [design]
        self.gh.lists[f"repos/{DOCS}/pulls/2/reviews?"] = [
            {"user": {"login": OWNER}, "state": "APPROVED", "commit_id": self.w.docs_tip, "submitted_at": "2026-12-08T00:00:00Z"}]
        d = self.decided()
        self.assertIn(["design", "owner", "design #2 of 4.2 merged before the owner approved it"], self.findings(d, VADGR, 5))
        self.assertNotIn("design", {f[0] for f in self.findings(d, DOCS, 9)})
        self.gh.lists[f"repos/{DOCS}/pulls/2/reviews?"][0]["submitted_at"] = "2026-12-06T12:00:00Z"
        d = self.decided()
        self.assertNotIn("design", {f[0] for f in self.findings(d, VADGR, 5)})

    def patch_of_4_1(self, modes: dict):
        """The patch after 0.6.0 on its 4.1 branch, with 4.2 open and a 4.1 design merged with no
        approval, decided with each iteration's mode set to those modes."""
        branch = "vadgr/4.1/patch-vadgr-0.6.1"
        self.keep(self.w.product, branch)
        head = self.w.on(self.w.product, branch, {"src/a.rs": "3\n"}, parents=[self.w.tip])
        self.w.open(self.gh, VADGR, 6, head, branch, self.w.tip)
        design = {"number": 2, "created_at": "2026-12-06T00:00:00Z", "merged_at": "2026-12-07T00:00:00Z",
                  "head": {"ref": "vadgr/4.1/design", "sha": self.w.docs_tip}, "user": {"login": BOT}}
        self.gh.lists[f"repos/{DOCS}/pulls?state=all&sort=created&direction=desc&"] = [design]
        self.gh.lists[f"repos/{DOCS}/pulls/2/reviews?"] = []
        record = self.record()
        with mock.patch.object(compute, "mode_table", return_value=dict(modes)) as table:
            d = decide(record)
        self.assertEqual(table.call_count, 2)        # the record's modes and the schedule
        self.assertEqual(d.mode["open"], "4.2")
        p = self.pull(d, VADGR, 6)
        self.assertEqual((p["kind"], p["mode"]), ("patch", "A"))
        self.assertNotIn("iteration", {f[0] for f in p["findings"]})   # the next one after the tag v0.6.0, read from the record
        self.assertIn(["approval", "wait", f"the owner has not approved {head[:12]}"], p["findings"])
        return p

    def test_a_patch_waits_for_a_merge_that_is_not_released(self):
        merged = {"number": 4, "created_at": "2026-12-06T00:00:00Z", "merged_at": "2026-12-06T00:00:00Z", "merge_commit_sha": self.w.tip,
                  "base": {"ref": "main"}, "head": {"ref": "vadgr/4.2/y", "sha": self.w.tip}, "user": {"login": BOT}, "state": "closed"}
        self.gh.lists[f"repos/{VADGR}/pulls?state=all&sort=created&direction=desc&"] = [merged]
        branch = "vadgr/4.1/patch-vadgr-0.6.1"
        self.keep(self.w.product, branch)
        head = self.w.on(self.w.product, branch, {"src/a.rs": "3\n"}, parents=[self.w.tip])
        self.w.open(self.gh, VADGR, 6, head, branch, self.w.tip)
        self.assertIn(["iteration", "wait", "#4 merged and not released"], self.findings(self.decided(), VADGR, 6))
        merged["merge_commit_sha"] = self.w.c1             # the tag v0.6.0 holds it
        self.assertNotIn("iteration", {f[0] for f in self.findings(self.decided(), VADGR, 6)})

    def test_a_patch_of_a_b_iteration_owes_no_design_approval_while_the_open_iteration_is_a(self):
        p = self.patch_of_4_1({"4.1": "B", "4.2": "A"})
        self.assertNotIn("design", {f[0] for f in p["findings"]})

    def test_a_patch_of_an_a_iteration_whose_design_merged_unapproved_is_the_owners(self):
        p = self.patch_of_4_1({"4.1": "A", "4.2": "A"})
        self.assertIn(["design", "owner", "design #2 of 4.1 merged before the owner approved it"], p["findings"])

    def test_a_mode_that_cannot_be_computed_makes_every_pull_request_a(self):
        record = self.record()
        with mock.patch.object(compute, "read_facts", side_effect=ValueError("a release cannot be read")):
            d = decide(record)
        self.assertEqual({p["mode"] for p in d.pulls}, {"A"})
        self.assertIsNone(d.mode["open"])
        self.assertIn("a release cannot be read", d.mode["why"])
        # The open iteration is not known, so it is not read as false.
        self.assertIn(["iteration", "unread", "no mode can be computed, so every pull request is A: a release cannot be read"],
                      self.findings(d, VADGR, 5))
        self.assertIn(["design", "unread", "the design pull requests cannot be read"], self.findings(d, VADGR, 5))
        self.assertEqual(d.merges, [])

    def test_a_plan_that_cannot_be_read_makes_every_pull_request_a_and_gives_no_brake(self):
        self.keep(self.w.docs, "main")
        tip = self.w.on(self.w.docs, "main", {"PLANS.md": b"\xff\xfe not text"})
        self.gh = self.w.github()
        d = self.decided(tip)
        self.assertEqual({p["mode"] for p in d.pulls}, {"A"})
        self.assertIsNone(d.brake)
        self.assertIn("plan", d.mode["why"])


class LoneEvidenceTests(ComputeCase):
    def merged_row(self, number=5, sha=None, merged="2026-12-17T00:00:00Z", state="closed") -> dict:
        return {"number": number, "state": state, "merged_at": merged, "user": {"login": BOT}, "base": {"ref": "main"},
                "head": {"ref": "vadgr/4.2/x", "sha": sha or self.w.head}, "created_at": "2026-12-15T00:00:00Z",
                "updated_at": "2026-12-17T00:00:00Z", "title": "x", "body": "b"}

    def lone(self, *rows) -> None:
        self.gh.lists[f"repos/{VADGR}/pulls?state=open&base=main&sort=created&direction=asc&"] = []
        self.gh.lists[f"repos/{VADGR}/pulls?state=all&sort=created&direction=desc&"] = list(rows)

    def test_product_merged_on_the_branch_and_the_evidence_passing_merges_alone(self):
        self.lone(self.merged_row())
        d = self.decided()
        self.assertEqual(self.merged(d), [(DOCS, 9, None)])

    def test_product_closed_unmerged_is_refused(self):
        self.lone(self.merged_row(merged=None))
        d = self.decided()
        self.assertIn(["product", "refused", "its product pull request was closed without a merge"], self.findings(d, DOCS, 9))
        self.assertEqual(d.merges, [])

    def test_no_product_pull_request_yet_waits(self):
        self.lone()
        d = self.decided()
        self.assertIn(["product", "wait", "no product pull request on its branch yet"], self.findings(d, DOCS, 9))

    def test_two_merged_rows_on_the_branch_are_unread(self):
        self.lone(self.merged_row(), self.merged_row(number=6, sha=self.w.tip))
        d = self.decided()
        self.assertIn("product", {f[0] for f in self.findings(d, DOCS, 9) if f[1] == "unread"})

    def test_two_qualified_hashes_for_the_items_head_are_unread(self):
        self.lone(self.merged_row())
        extra = line("vadgr-win-01", "cell", {"item": "x", "platform": "linux", "head": self.w.head, "qualified": "6" * 64,
                                              "part": "A", "result": "pass", "definitions": {}, "cells": {}}, 50)
        self.ledger(self.plain_ledger() + [extra])
        d = self.decided()
        self.assertEqual([f for f in self.findings(d, DOCS, 9) if f[0] == "evidence"][0][1], "unread")
        self.assertEqual(d.merges, [])

    def test_the_merged_rows_head_unlike_the_item_records_is_unread(self):
        self.lone(self.merged_row(sha=self.w.tip))
        d = self.decided()
        self.assertIn(["product", "unread", "the merged product head is not the item record's head"], self.findings(d, DOCS, 9))

    def test_an_evidence_pull_request_with_its_product_open_and_failing_is_held_never_merged_alone(self):
        self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"][0]["conclusion"] = "failure"
        d = self.decided()
        self.assertEqual(self.findings(d, DOCS, 9), [["merge", "held", waits(5)]])
        self.assertEqual(d.merges, [])


class UnreadTests(ComputeCase):
    def cut(self, record, *keys) -> Record:
        return Record(record.store, record.run, record.skill, record.rows, {k: ("head", "requests") for k in keys},
                      record.digest)

    def test_a_pull_request_not_fetched_whole_gets_one_finding_and_the_others_are_decided(self):
        record = self.record()
        with mock.patch.object(compute.checks, "tip_held", wraps=checks.tip_held) as spy:
            d = decide(self.cut(record, (VADGR, 5)))
        self.assertEqual(self.findings(d, VADGR, 5), [["fetch", "unread", "not fetched whole: head, requests"]])
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(self.findings(d, DOCS, 9), [["merge", "held", waits(5)]])
        self.assertEqual(d.merges, [])

    def test_a_product_whose_evidence_pull_request_is_not_fetched_whole_is_held(self):
        d = decide(self.cut(self.record(), (DOCS, 9)))
        self.assertEqual(self.findings(d, VADGR, 5), [["merge", "held", "its evidence pull request #9 does not pass"]])
        self.assertEqual(d.merges, [])

    def test_an_exception_of_one_pull_request_is_its_unread_finding_and_the_next_is_read(self):
        record = self.record()
        with mock.patch.object(compute.checks, "tip_held", side_effect=[RuntimeError("boom"), None]):
            d = decide(record)
        self.assertEqual(self.findings(d, DOCS, 9), [["read", "unread", "RuntimeError: boom"]])
        self.assertEqual(self.findings(d, VADGR, 5), [["merge", "held", "its evidence pull request #9 does not pass"]])

    def test_a_file_the_fetch_job_did_not_read_fails_that_pull_request_only(self):
        record = self.record()
        runbook = [r for r in record.rows if r.accept == "raw" and r.path.startswith(f"repos/{VADGR}/git/blobs/")]
        from verify.cells import blob
        from tests.compute_world import RUNBOOK
        wanted = f"repos/{VADGR}/git/blobs/{blob(RUNBOOK.encode())}"
        less = Record(record.store, record.run, record.skill, tuple(r for r in record.rows if r.path != wanted),
                      record.unfetched, record.digest)
        self.assertTrue(any(r.path == wanted for r in runbook))
        d = decide(less)
        self.assertEqual([f[:2] for f in self.findings(d, VADGR, 5)], [["read", "unread"]])
        self.assertIn("NotFetched", self.findings(d, VADGR, 5)[0][2])


class DecisionTests(ComputeCase):
    def test_the_same_record_gives_the_same_bytes_twice_and_load_reads_them(self):
        record = self.record()
        first, second = dump(decide(record)), dump(decide(record))
        self.assertEqual(first, second)
        self.assertEqual(dump(load(first)), first)
        d = load(first)
        self.assertEqual(d.record, record.digest)
        self.assertEqual(d.run, record.run)
        self.assertEqual((d.skill, d.control), (record.skill, self.w.ref(self.w.docs, "control")))

    def test_machine_bases_and_each_merges_check_are_filled_from_the_run(self):
        d = self.decided()
        self.assertEqual(d.machine, BOT)
        self.assertEqual(d.bases, {DOCS: {"branch": "main", "tip": self.w.docs.tip()},
                                   SKILL: {"branch": "main", "tip": self.w.skill_tip},
                                   VADGR: {"branch": "main", "tip": self.w.tip}})
        self.assertEqual(d.records, [])
        self.assertEqual([m["check"] for m in d.merges], [2, 2])
        self.assertEqual(d.merges[0], {"repo": VADGR, "number": 5, "head": self.w.head, "review_app": APP, "check": 2,
                                       "after": None})

    def test_the_check_is_the_newest_review_check_compute_judged(self):
        runs = self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"]
        older = dict(runs[1], id=1, completed_at="2026-12-18T00:00:00Z")
        newer = dict(runs[1], id=9)
        self.gh.checks[f"repos/{VADGR}/commits/{self.w.head}/check-runs?"] = [runs[0], older, newer]
        self.assertEqual([m["check"] for m in self.decided().merges], [9, 2])

    def test_an_idle_run_still_names_the_machine_and_every_base(self):
        self.gh.lists[f"repos/{VADGR}/pulls?state=open&base=main&sort=created&direction=asc&"] = []
        self.gh.lists[f"repos/{DOCS}/pulls?state=open&base=main&sort=created&direction=asc&"] = []
        d = self.decided()
        self.assertEqual((d.pulls, d.merges, d.records, d.machine), ([], [], [], BOT))
        self.assertEqual(set(d.bases), {DOCS, SKILL, VADGR})

    def test_a_record_read_under_no_sha256_is_refused(self):
        record = self.record()
        with self.assertRaises(ValueError):
            decide(Record(record.store, record.run, record.skill, record.rows, record.unfetched))


class CliTests(ComputeCase):
    def call(self, store, digest, out) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--store", str(store), "--record", digest, "--out", str(out)])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_a_decision_prints_its_sha256_and_writes_the_file(self):
        record = self.record()
        out = self.store() / "decision.json"
        code, said, _ = self.call(record.store, record.digest, out)
        self.assertEqual(code, 0)
        data = out.read_bytes()
        self.assertEqual(said.splitlines()[0], f"decision={hashlib.sha256(data).hexdigest()}")
        self.assertEqual(load(data).merges, decide(record).merges)

    def test_an_interpreter_not_the_pinned_one_exits_1_with_no_file(self):
        record = self.record()
        out = self.store() / "decision.json"
        with mock.patch.object(compute, "_interpreter", return_value="3.11"):
            code, said, err = self.call(record.store, record.digest, out)
        self.assertEqual((code, said, out.exists()), (1, "", False))
        self.assertIn("pinned", err)

    def test_a_record_whose_hash_differs_or_an_unknown_record_exits_1_with_no_file(self):
        record = self.record()
        stored = record.store / record.digest
        out = self.store() / "decision.json"
        self.assertEqual(self.call(record.store, "0" * 64, out)[:2], (1, ""))
        self.assertFalse(out.exists())
        stored.write_bytes(stored.read_bytes() + b" ")
        self.assertEqual(self.call(record.store, record.digest, out)[:2], (1, ""))
        self.assertFalse(out.exists())

    def test_a_decision_file_there_before_a_run_that_fails_is_gone(self):
        record = self.record()
        out = self.store() / "decision.json"
        out.write_bytes(b"an older decision")
        self.assertEqual(self.call(record.store, "0" * 64, out)[:2], (1, ""))
        self.assertFalse(out.exists())

    def test_an_out_in_a_missing_folder_exits_1_with_no_file(self):
        record = self.record()
        out = self.store() / "missing" / "decision.json"
        self.assertEqual(self.call(record.store, record.digest, out)[:2], (1, ""))
        self.assertFalse(out.exists())

    def test_a_write_that_fails_part_way_leaves_no_file(self):
        record = self.record()
        out = self.store() / "decision.json"
        real = Path.write_bytes

        def part(path, data):
            real(path, data[:5])
            raise OSError("the disk is full")

        with mock.patch.object(Path, "write_bytes", part):
            code, said, err = self.call(record.store, record.digest, out)
        self.assertEqual((code, said, out.exists()), (1, "", False))
        self.assertIn("cannot be written", err)

    def test_an_out_that_cannot_be_removed_exits_1_before_the_record_is_read(self):
        record = self.record()
        out = self.store() / "decision.json"
        out.mkdir()
        with mock.patch.object(compute, "read", side_effect=AssertionError("read")) as spy:
            code, said, err = self.call(record.store, record.digest, out)
        self.assertEqual((code, said, spy.called), (1, "", False))
        self.assertIn("cannot be removed", err)


class ComputeOutputTests(CliTests):
    """What main prints is what the workflow's job outputs read: the decision, then the decision's skill."""

    def test_a_decision_prints_its_sha256_then_its_skill_and_nothing_else(self):
        record = self.record()
        out = self.store() / "decision.json"
        code, said, _ = self.call(record.store, record.digest, out)
        self.assertEqual(code, 0)
        data = out.read_bytes()
        skill = load(data).skill
        self.assertRegex(skill, r"\A[0-9a-f]{40}\Z")
        self.assertEqual(skill, record.skill)
        self.assertEqual(said, f"decision={hashlib.sha256(data).hexdigest()}\nskill={skill}\n")

    def test_each_exit_1_prints_nothing_on_standard_output(self):
        record = self.record()
        out = self.store() / "decision.json"
        with mock.patch.object(compute, "_interpreter", return_value="3.11"):
            self.assertEqual(self.call(record.store, record.digest, out)[:2], (1, ""))
        self.assertEqual(self.call(record.store, "0" * 64, out)[:2], (1, ""))
        self.assertEqual(self.call(record.store, record.digest, self.store() / "missing" / "decision.json")[:2], (1, ""))
        with mock.patch.object(Path, "write_bytes", side_effect=OSError("the disk is full")):
            self.assertEqual(self.call(record.store, record.digest, out)[:2], (1, ""))
        folder = self.store() / "decision.json"
        folder.mkdir()
        self.assertEqual(self.call(record.store, record.digest, folder)[:2], (1, ""))
        with mock.patch.object(compute, "decide_run", side_effect=ValueError("no decision")):
            self.assertEqual(self.call(record.store, record.digest, out)[:2], (1, ""))


# -- the selection, from values ------------------------------------------------------------------

def entry(repo, number, kind="item", ref=None, role=None, evidence=None, findings=(), order=None, app=APP, head=None):
    role = role or ("docs" if repo == DOCS else "skill" if repo == SKILL else "product")
    pull = Pull(repo, number, head or H[number], ref or f"vadgr/4.2/i{number}", number if order is None else order)
    e = Entry(pull, role, kind, None, "B", evidence, app, [Finding(*f) for f in findings], check=1)
    return e


def bound(product, ev):
    product.evidence = {"commit": ev.pull.head, "pull": ev.pull.number}
    return product


def held(e) -> list:
    return [f.text for f in e.findings if f.kind == "held"]


def merges_of(merges) -> list:
    return [(m["repo"], m["number"], m["after"]) for m in merges]


class SelectionTests(unittest.TestCase):
    def pair(self, n, e_number, ref=None):
        ev = entry(DOCS, e_number, "evidence", ref=ref or f"vadgr/4.2/i{n}", order=e_number - 100)
        product = bound(entry(VADGR, n, ref=ref or f"vadgr/4.2/i{n}", order=n), ev)
        return product, ev

    def test_a_product_and_its_passing_evidence_merge_with_the_evidence_last_after_it(self):
        product, ev = self.pair(5, 109)
        self.assertEqual(merges_of(select([ev, product], DOCS, False, "L4")), [(VADGR, 5, None), (DOCS, 109, 0)])
        self.assertEqual((held(product), held(ev)), ([], []))

    def test_the_evidence_failing_holds_the_product(self):
        product, ev = self.pair(5, 109)
        ev.findings.append(Finding("ci", "wait", "a check still runs"))
        self.assertEqual(select([ev, product], DOCS, False, "L4"), [])
        self.assertEqual(held(product), ["its evidence pull request #109 does not pass"])
        self.assertEqual(held(ev), [])

    def test_an_evidence_pull_request_not_listed_or_on_another_head_holds_the_product(self):
        product, ev = self.pair(5, 109)
        self.assertEqual(select([product], DOCS, False, "L4"), [])
        self.assertEqual(held(product), ["its evidence pull request #109 does not pass"])
        product, ev = self.pair(5, 109)
        product.evidence["commit"] = H[1]
        self.assertEqual(select([ev, product], DOCS, False, "L4"), [])

    def test_of_two_bound_products_the_first_merges_and_the_second_is_held(self):
        p1, e1 = self.pair(5, 109)
        p2, e2 = self.pair(6, 110)
        self.assertEqual(merges_of(select([e1, e2, p1, p2], DOCS, False, "L4")), [(VADGR, 5, None), (DOCS, 109, 0)])
        self.assertEqual(held(p2), [TAKEN])
        self.assertEqual(held(e2), [waits(6)])

    def test_a_lone_evidence_pull_request_takes_the_slot_before_any_pair(self):
        p1, e1 = self.pair(5, 109)
        alone = entry(DOCS, 111, "evidence", ref="vadgr/4.2/gone", order=11 - 100)
        got = select([e1, alone, p1], DOCS, False, "L4")
        self.assertEqual(merges_of(got), [(DOCS, 111, None)])
        self.assertEqual(held(p1), [TAKEN])
        self.assertEqual(held(e1), [waits(5)])

    def test_a_product_whose_evidence_is_at_the_tip_merges_with_no_slot(self):
        product = entry(VADGR, 5, evidence={"commit": H[20], "pull": None})
        design = entry(DOCS, 111, "design", ref="vadgr/4.2/design", order=-1)
        self.assertEqual(merges_of(select([design, product], DOCS, False, "L4")), [(VADGR, 5, None), (DOCS, 111, None)])

    def test_a_design_pull_request_is_held_when_the_slot_is_taken(self):
        product, ev = self.pair(5, 109)
        design = entry(DOCS, 111, "design", ref="vadgr/4.2/design", order=-1)
        other = entry(DOCS, 112, "other", ref="vadgr-win-01/notes", order=0)
        self.assertEqual(merges_of(select([ev, design, other, product], DOCS, False, "L4")), [(VADGR, 5, None), (DOCS, 109, 0)])
        self.assertEqual((held(design), held(other)), ([TAKEN], [TAKEN]))
        design, other = entry(DOCS, 111, "design", order=-1), entry(DOCS, 112, "other", order=0)
        self.assertEqual(merges_of(select([design, other], DOCS, False, "L4")), [(DOCS, 111, None)])
        self.assertEqual(held(other), [TAKEN])

    def test_halt_and_a_ceiling_below_l3_merge_nothing_and_hold_every_passing_pull_request(self):
        for halt, level, want in ((True, "L4", ["HALT"]), (False, "L2", ["the ceiling is L2"]),
                                  (True, "L0", ["HALT", "the ceiling is L0"])):
            with self.subTest(halt=halt, level=level):
                product, ev = self.pair(5, 109)
                failing = entry(SKILL, 3, "other", findings=[("ci", "wait", "x")])
                self.assertEqual(select([ev, failing, product], DOCS, halt, level), [])
                self.assertEqual((held(product), held(ev), held(failing)), (want, want, []))
        product, ev = self.pair(5, 109)
        self.assertEqual(len(select([ev, product], DOCS, False, "L3")), 2)

    def test_merges_outside_the_documents_follow_the_records_order(self):
        skill = entry(SKILL, 3, "other", order=1)
        product = entry(VADGR, 5, evidence={"commit": H[20], "pull": None}, order=2)
        patch = entry(VADGR, 4, "patch", evidence={"commit": H[20], "pull": None}, order=3)
        refused = entry(VADGR, 8, "other", findings=[("branch", "refused", "names no iteration branch")], order=4)
        self.assertEqual(merges_of(select([skill, product, patch, refused], DOCS, False, "L4")),
                         [(SKILL, 3, None), (VADGR, 5, None), (VADGR, 4, None)])

    def test_a_pair_merges_its_product_in_the_records_order_and_its_evidence_last(self):
        skill = entry(SKILL, 3, "other", order=1)
        product, ev = self.pair(5, 109)
        product.pull = Pull(VADGR, 5, H[5], product.pull.ref, 2)
        late = entry(VADGR, 7, evidence={"commit": H[20], "pull": None}, order=3)
        got = select([ev, skill, product, late], DOCS, False, "L4")
        self.assertEqual(merges_of(got), [(SKILL, 3, None), (VADGR, 5, None), (VADGR, 7, None), (DOCS, 109, 1)])
        self.assertEqual(load(dump_of(got, [ev, skill, product, late])).merges, got)

    def test_an_evidence_pull_request_whose_product_fails_is_held_never_merged_alone(self):
        product, ev = self.pair(5, 109)
        product.findings.append(Finding("ci", "refused", "not green: test"))
        self.assertEqual(select([ev, product], DOCS, False, "L4"), [])
        self.assertEqual(held(ev), [waits(5)])

    def test_an_evidence_pull_request_whose_product_merged_names_the_other_products_open_pull_request(self):
        ev = entry(DOCS, 109, "evidence", ref="vadgr/4.2/x")
        other = entry("ORG/cu", 3, ref="vadgr/4.2/x", findings=[("ci", "wait", "x")])
        self.assertEqual(select([ev, other], DOCS, False, "L4"), [])
        self.assertEqual(held(ev), [waits(3, "ORG/cu")])


def dump_of(merges, entries):
    """A decision of those entries and merges, through the schema's own checks."""
    from verify.decision import Decision
    pulls = [compute._pull(e) for e in sorted(entries, key=lambda e: e.pull.order)]
    d = Decision("e" * 64, {"repository": DOCS, "id": 1, "attempt": 1, "sha": H[1], "started": "2026-12-20T00:00:00Z"},
                 H[2], H[3], False, {"level": "L4", "frozen": False, "why": ""}, {"record": "B", "open": "4.2", "why": ""},
                 None, "x", pulls, BOT, {DOCS: {"branch": "main", "tip": H[1]}, SKILL: {"branch": "main", "tip": H[4]},
                                         VADGR: {"branch": "main", "tip": H[5]}}, [], merges)
    return dump(d)


class ReviewCheckTests(unittest.TestCase):
    """The id of the review check the review gate judged: the review app's newest on the head."""

    def run_(self, id_, completed="2026-12-19T00:00:00Z", app=APP, head=H[1], status="completed", name="review"):
        return {"id": id_, "name": name, "app": {"id": app}, "head_sha": head, "status": status,
                "completed_at": completed if status == "completed" else None, "conclusion": "success"}

    def test_the_newest_by_completion_then_id(self):
        runs = [self.run_(3, "2026-12-18T00:00:00Z"), self.run_(5), self.run_(4)]
        self.assertEqual(checks.review_check(runs, APP, H[1]), 5)
        self.assertEqual(checks.review_check([self.run_(7), self.run_(6, "2026-12-20T00:00:00Z")], APP, H[1]), 6)

    def test_other_apps_heads_and_names_are_left_out(self):
        runs = [self.run_(2), self.run_(8, app=APP + 1), self.run_(9, head=H[2]), self.run_(10, name="test")]
        self.assertEqual(checks.review_check(runs, APP, H[1]), 2)

    def test_none_when_the_review_gate_cannot_pass(self):
        self.assertIsNone(checks.review_check([self.run_(2)], None, H[1]))
        self.assertIsNone(checks.review_check([], APP, H[1]))
        self.assertIsNone(checks.review_check([self.run_(2), self.run_(3, status="in_progress")], APP, H[1]))
        self.assertIsNone(checks.review_check([self.run_("2")], APP, H[1]))
        self.assertIsNone(checks.review_check([self.run_(2, completed=None)], APP, H[1]))


class PureTests(unittest.TestCase):
    def test_the_pure_modules_import_only_the_standard_library_verify_and_oracle(self):
        allowed = {"__future__", "argparse", "dataclasses", "hashlib", "json", "re", "sys", "typing", "pathlib",
                   "verify", "oracle"}
        for name in ("pulls.py", "checks.py", "verdict.py", "decision.py", "compute.py", "candidates.py"):
            tree = ast.parse((SKILL_ROOT / "verify" / name).read_text(encoding="utf-8"))
            names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            names |= {m.split(".")[0] for m in modules}
            with self.subTest(name=name):
                self.assertLessEqual(names, allowed)
                self.assertNotIn("verify.api", modules)
                self.assertNotIn("verify.fetch", modules)
                self.assertNotIn("subprocess", names)

    def test_compute_reads_no_file_bytes_but_through_bytes_of(self):
        text = (SKILL_ROOT / "verify" / "compute.py").read_text(encoding="utf-8")
        self.assertNotIn(".data", text)

    def test_the_closure_over_verify_and_oracle_lists_nothing_outside_them_and_refuses_nothing(self):
        from tests.set_one import full_constants
        from verify.closure import Allow, File, closure, roots
        from verify.cells import blob
        files = {}
        for folder in ("verify", "oracle"):
            for path in sorted((SKILL_ROOT / folder).rglob("*.py")):
                data = path.read_bytes()
                files[path.relative_to(SKILL_ROOT).as_posix()] = File("100644", data, blob(data))
        found_roots, refused = roots(files, [], ["verify/", "oracle/"])
        self.assertEqual(refused, [])
        found = closure(files, found_roots, {}, full_constants()["python"], Allow(tools=frozenset({"claude"})))
        self.assertEqual(found.refused, [])
        self.assertTrue(all(p.startswith(("verify/", "oracle/")) for p in found.files))
        self.assertIn("verify/compute.py", found.files)


if __name__ == "__main__":
    unittest.main()
