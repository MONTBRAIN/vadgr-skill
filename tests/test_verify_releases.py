"""The compute job's release path: which tip is a candidate, the checks before any release write,
the one step of each product, the merges a release in progress holds, and the CI re-runs. Over a
record the fetch job wrote from clones the test builds, as the compute tests do."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.compute_world import (DOCS, OWNER, PATCHES, PLAN, REPOSITORIES, SETTINGS, VADGR, World, check_run, item_body, line,
                                 owner_files)
from tests.github_from_git import Clone
from tests.set_one import full_constants
from tests.support import discard
from tests.test_verify_compute import ComputeCase
from oracle.brake import OFF, Brake
from verify import compute
from verify.compute import decide
from verify.decision import dump, load
from verify.verdict import dump as dump_verdict, read as read_verdict
from verify.record import Record

WF = "name: {0}\non: {1}\npermissions:\n  contents: read\njobs:\n  one:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
CI = {".github/workflows/ci.yml": WF.format("ci", "pull_request")}
CANDIDATE = {**CI, ".github/workflows/candidate.yml": WF.format("candidate", "workflow_dispatch")}
CANDIDATES = f"repos/{VADGR}/actions/workflows/candidate.yml/runs?created=%3E%3D2026-12-05&"
X64, ARM = "release." + "1" * 64 + ".vadgr-x64.msi", "release." + "2" * 64 + ".vadgr-arm64.msi"
PAIRS = [["vadgr-arm64.msi", "2" * 64], ["vadgr-x64.msi", "1" * 64]]
CU, MOBILE = "ORG/vadgr-computer-use", "ORG/vadgr-mobile"


class ReleaseCase(ComputeCase):
    """The product's tip holds a CI workflow and no candidate workflow, so it releases by its tag."""

    TIP_FILES = CI

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = World(cls.tmp / "world", cls.TIP_FILES)

    @property
    def tip(self) -> str:
        return self.w.tip

    def held(self, version: str = "v0.7.0") -> list:
        return [["merge", "held", f"the release of {version} on {self.tip[:12]} is not finished"]]

    def same_tree_head(self, ref: str) -> str:
        """A head on that branch whose tree is the tip's, as a squash merge of it gives."""
        self.keep(self.w.product, ref)
        return self.w.on(self.w.product, ref, {"src/a.rs": "1\n"}, parents=[self.w.c1])

    def merged_tip(self, number: int = 4, ref: str = "vadgr/4.2/y", by: dict | None = None, head: str | None = None,
               rows: int = 1, **changes) -> dict:
        """The tip's pull request as rows 20 and 29 give it: merged into the default branch by the
        release app, with the tip as its merge commit."""
        head = head or self.same_tree_head(ref)
        row = {"number": number, "merged_at": "2026-12-06T00:00:00Z", "merged_by": by or {"login": "release[bot]", "type": "Bot"},
               "merge_commit_sha": self.tip, "base": {"ref": "main"}, "head": {"ref": ref, "sha": head}, **changes}
        self.gh.fixture[f"repos/{VADGR}/commits/{self.tip}/pulls"] = [{**row, "number": number + n} for n in range(rows)]
        for n in range(rows):
            self.gh.fixture[f"repos/{VADGR}/pulls/{number + n}"] = {**row, "number": number + n}
        return row

    def item(self, name: str = "y", **changes) -> None:
        self.ledger(self.plain_ledger() + [line("vadgr-win-01", "item", {**item_body(self.tip, state="merged", name=name),
                                                                         **changes}, 40)])

    def candidate(self) -> None:
        self.merged_tip()
        self.item()

    def release(self, d, repo: str = VADGR) -> dict:
        return next(r for r in d.releases if r["repo"] == repo)

    def tag(self, name: str = "v0.7.0", commit: str | None = None) -> None:
        self.w.product.tag(name, commit or self.tip)
        self.addCleanup(self.w.product.run, "tag", "-d", name)

    def published(self, name: str = "v0.7.0", draft: bool = False) -> None:
        key = f"repos/{VADGR}/releases?"
        self.gh.lists[key] = self.gh.lists[key] + [{"tag_name": name, "draft": draft, "prerelease": False,
                                                    "published_at": "2026-12-19T00:00:00Z", "body": "notes"}]

    def tag_runs(self, *runs: dict, name: str = "v0.7.0") -> None:
        self.gh.runs[f"repos/{VADGR}/actions/runs?branch={name}&"] = list(runs)

    @staticmethod
    def run_(id_: int, status: str = "completed", conclusion: str | None = "success", **changes) -> dict:
        return {"id": id_, "run_number": id_, "run_attempt": 1, "status": status, "conclusion": conclusion,
                "path": ".github/workflows/release.yml", "event": "push", "head_sha": "9" * 40, **changes}

    def ceiling(self, level: str = "L4", frozen: bool = False) -> None:
        self.control(**{"authority/ceiling.json": json.dumps({"schema": 1, "ceiling": level, "frozen": frozen})})

    def brake_on(self) -> None:
        self.ledger(self.plain_ledger() + [line("vadgr-win-01", "item", item_body(self.tip, state="merged", name="y"), 40),
                                           line("vadgr-win-01", "brake", {"state": "on", "tripped_at": "2026-12-19T00:00:00Z",
                                                                          "lifts_after": None, "minors": [], "lease": [1, 1]}, 41)])

    def continuity(self, readable: bool = True) -> None:
        record = (line("vadgr-win-01", "continuity", {"since": "2026-12-18T00:00:00Z"}, 42) if readable
                  else json.dumps({"kind": "continuity", "host": "vadgr-win-01"}))
        self.ledger(self.plain_ledger() + [line("vadgr-win-01", "item", item_body(self.tip, state="merged", name="y"), 40),
                                           record])

    def without(self, *paths: str):
        """The decision of a record that lacks those answers."""
        record = self.record()
        rows = tuple(r for r in record.rows if r.path not in paths)
        self.assertLess(len(rows), len(record.rows))
        return decide(Record(record.store, record.run, record.skill, rows, record.unfetched, record.digest))


class CandidateCase(ReleaseCase):
    """The product's tip holds the candidate workflow too."""

    TIP_FILES = CANDIDATE

    def keyed(self, run: int, number: int, architecture: str = "x64", **changes) -> dict:
        return {"id": run, "run_number": number, "run_attempt": 1, "head_sha": self.tip, "status": "completed",
                "conclusion": "success", "created_at": "2026-12-08T00:00:00Z", "path": ".github/workflows/candidate.yml",
                "event": "workflow_dispatch", "display_title": f"candidate {self.tip} {architecture}", **changes}

    def runs(self, *runs: dict) -> None:
        self.gh.runs[CANDIDATES] = list(runs)

    def artifacts(self, run: int, *names: str) -> None:
        self.gh.fixture[f"repos/{VADGR}/actions/runs/{run}/artifacts?per_page=100&page=1"] = {
            "total_count": len(names), "artifacts": [{"id": n + 1, "name": name, "expired": False} for n, name in enumerate(names)]}

    def passed(self, x64: tuple = (X64,), arm: tuple = (ARM,)) -> None:
        self.runs(self.keyed(50, 3, "x64"), self.keyed(51, 4, "arm64"))
        self.artifacts(50, *x64)
        self.artifacts(51, *arm)


# -- the keyed run ------------------------------------------------------------------------------

class KeyedRunTests(CandidateCase):
    def test_a_run_is_keyed_only_with_its_path_event_head_and_title_with_its_architecture(self):
        other = self.w.c1
        cases = {"another head": {"head_sha": other}, "another title": {"display_title": f"candidate {other} x64"},
                 "the other architecture's title": {"display_title": f"candidate {self.tip} arm64"},
                 "another workflow": {"path": ".github/workflows/ci.yml"}, "a push": {"event": "push"}}
        self.candidate()
        for name, change in cases.items():
            with self.subTest(case=name):
                self.runs(self.keyed(60, 3, "x64", **change), self.keyed(51, 4, "arm64"))
                self.artifacts(51, ARM)
                entry = self.release(self.decided())
                arm64 = 60 if name == "the other architecture's title" else 51     # the first arm64 run by number
                self.assertEqual((entry["step"], entry["runs"]), ("dispatch", {"x64": None, "arm64": arm64}))

    def test_a_run_on_a_moved_tip_is_not_accepted_for_the_tip(self):
        self.candidate()
        moved = self.w.head
        self.runs(self.keyed(60, 3, "x64", head_sha=moved, display_title=f"candidate {moved} x64"),
                  self.keyed(61, 4, "arm64", head_sha=moved, display_title=f"candidate {moved} arm64"))
        entry = self.release(self.decided())
        self.assertEqual((entry["step"], entry["runs"], entry["commit"]), ("dispatch", {"x64": None, "arm64": None}, self.tip))

    def test_the_first_by_run_number_not_cancelled_or_skipped_decides_and_a_later_one_is_ignored(self):
        self.candidate()
        self.runs(self.keyed(53, 9, "x64", conclusion="failure"), self.keyed(49, 1, "x64", conclusion="cancelled"),
                  self.keyed(48, 2, "x64", conclusion="skipped"), self.keyed(50, 3, "x64"), self.keyed(51, 4, "arm64"),
                  self.keyed(54, 10, "arm64", status="in_progress", conclusion=None))
        self.artifacts(50, X64)
        self.artifacts(51, ARM)
        entry = self.release(self.decided())
        self.assertEqual((entry["step"], entry["runs"], entry["assets"]), ("tag", {"x64": 50, "arm64": 51}, PAIRS))


# -- the candidate commit -----------------------------------------------------------------------

class CandidateTests(ReleaseCase):
    def not_a_candidate(self, d) -> str:
        entry = self.release(d)
        self.assertEqual(entry["step"], "none")
        self.assertTrue(entry["state"].startswith("not a candidate"), entry["state"])
        self.assertEqual(entry["assets"], [])
        return entry["state"]

    def test_a_merge_by_the_release_app_of_an_item_whose_tree_is_the_heads_is_released_at_its_version(self):
        self.candidate()
        entry = self.release(self.decided())
        self.assertEqual(entry, {"repo": VADGR, "path": "tag", "commit": self.tip, "version": "v0.7.0", "pull": 4,
                                 "step": "tag", "state": entry["state"], "runs": {"x64": None, "arm64": None}, "assets": []})

    def test_an_owner_merge_gives_no_release(self):
        self.merged_tip(by={"login": OWNER, "type": "User"})
        self.item()
        self.assertIn("owner", self.not_a_candidate(self.decided()))

    def test_a_merge_by_a_user_that_is_not_a_bot_gives_no_release(self):
        self.merged_tip(by={"login": "someone", "type": "User"})
        self.item()
        self.not_a_candidate(self.decided())

    def test_two_pull_requests_of_the_tip_give_no_release(self):
        self.merged_tip(rows=2)
        self.item()
        self.not_a_candidate(self.decided())

    def test_a_pull_request_not_merged_into_the_default_branch_on_the_tip_gives_no_release(self):
        for name, change in {"another base": {"base": {"ref": "other"}}, "another merge commit": {"merge_commit_sha": self.w.c1},
                             "not merged": {"merged_at": None}}.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.merged_tip(**change)
                self.item()
                self.not_a_candidate(self.decided())

    def test_a_branch_of_kind_other_gives_no_release(self):
        self.merged_tip(ref="feature/y")
        self.item()
        self.not_a_candidate(self.decided())

    def test_a_tree_that_differs_from_the_heads_gives_no_release(self):
        self.keep(self.w.product, "vadgr/4.2/y")
        head = self.w.on(self.w.product, "vadgr/4.2/y", {"src/a.rs": "9\n"}, parents=[self.w.c1])
        self.merged_tip(head=head)
        self.item()
        self.assertIn("tree", self.not_a_candidate(self.decided()))

    def test_no_version_gives_no_release(self):
        cases = {"no record": None, "another repository": {"repo": "ORG/other"}, "another iteration": {"iteration": 1},
                 "a minor not in the column": {"minor": "0.8.0"}}
        for name, change in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.merged_tip()
                if change is None:
                    self.ledger(self.plain_ledger())
                else:
                    self.item(**change)
                self.assertIn("no version", self.not_a_candidate(self.decided()))

    def test_an_unreadable_item_record_gives_no_version(self):
        self.merged_tip()
        self.ledger(self.plain_ledger() + [line("vadgr-win-01", "item", {"item": "y", "epoch": "one"}, 40)])
        self.assertIn("no version", self.not_a_candidate(self.decided()))

    def test_a_minor_twice_in_the_column_gives_no_version(self):
        self.keep(self.w.docs, "main")
        self.w.on(self.w.docs, "main", {"PLANS.md": PLAN.replace("| 2 | `0.7.0` |", "| 2 | `0.7.0`, `0.7.0` |")},
                  parents=[self.w.docs.tip()])
        self.candidate()
        self.assertIn("no version", self.not_a_candidate(self.decided()))

    def test_a_tag_of_the_version_on_another_commit_or_a_higher_tag_gives_no_release(self):
        for name, tag in (("the version elsewhere", "v0.7.0"), ("a higher tag", "v0.8.0")):
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.candidate()
                self.w.product.tag(tag, self.w.c1)
                try:
                    self.not_a_candidate(self.decided())
                finally:
                    self.w.product.run("tag", "-d", tag)

    def test_a_patch_whose_name_is_of_another_form_gives_no_version(self):
        for ref in ("vadgr/4.2/patch-vadgr-01.6.1", "vadgr/4.2/patch-vadgr-0.06.1", "vadgr/4.2/patch-vadgr-0.6.01", "vadgr/4.2/patch-0.6.1"):
            with self.subTest(ref=ref):
                self.gh = self.w.github()
                self.merged_tip(ref=ref)
                d = self.decided()
                entry = self.release(d)
                self.assertEqual((entry["step"], entry["state"], entry["version"]),
                                 ("none", "not a candidate: no version", None))
                self.assertEqual(load(dump(d)), d)

    def test_a_tip_with_no_pull_request_is_read_as_no_candidate_and_holds_nothing(self):
        d = self.decided()
        self.not_a_candidate(d)
        self.assertEqual(self.findings(d, VADGR, 5), [])


# -- a patch ------------------------------------------------------------------------------------

class PatchReleaseTests(ReleaseCase):
    BRAKED = Brake("on", "2026-12-18T00:00:00Z", "2026-12-25T00:00:00Z", ("vadgr 0.6.0",))

    def patch(self, found: str | None = "`A1`", name: str = "patch-vadgr-0.6.1", version: str = "0.6.1") -> None:
        """The tip is the merge of that patch, and the log has its row with what found it."""
        self.merged_tip(ref=f"vadgr/4.2/{name}")
        if found is not None:
            self.logged(f"| `{version}` | `vadgr` | 4 | {found} | x |\n")

    def logged(self, rows: str) -> None:
        self.keep(self.w.docs, "main")
        self.w.on(self.w.docs, "main", {"general/PATCHES.md": PATCHES + rows}, parents=[self.w.docs.tip()])

    def under(self, computed: Brake = BRAKED, ledger: tuple | None = None, entry: bool = True):
        """The release entry with that brake computed by the job and those minors in the ledger's."""
        if ledger is not None:
            self.ledger(self.plain_ledger() + [line("vadgr-win-01", "brake", {"state": "on", "tripped_at": "2026-12-19T00:00:00Z",
                                                                              "lifts_after": None, "minors": list(ledger), "lease": [1, 1]}, 41)])
        record = self.record()
        with mock.patch.object(compute, "brake", return_value=computed):
            d = decide(record)
        self.assertEqual(load(dump(d)), d)
        return self.release(d) if entry else d

    def test_it_is_released_at_the_version_of_its_name(self):
        self.patch()
        entry = self.release(self.decided())
        self.assertEqual((entry["step"], entry["version"], entry["pull"]), ("tag", "v0.6.1", 4))

    def test_it_waits_for_its_row_of_the_log_and_holds_its_repository(self):
        for name, found, rows in (("no row", None, ""), ("another version", None, "| `0.6.2` | `vadgr` | 4 | `A1` | x |\n"),
                                  ("another repository", None, "| `0.6.1` | `vadgr-mobile` | 4 | `A1` | x |\n"),
                                  ("nothing found it", None, "| `0.6.1` | `vadgr` | 4 | | x |\n")):
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.patch(found)
                self.logged(rows)
                d = self.decided()
                entry = self.release(d)
                self.assertEqual((entry["step"], entry["state"], entry["version"]),
                                 ("none", "waiting: general/PATCHES.md has no row of vadgr 0.6.1", "v0.6.1"))
                self.assertIn(["merge", "held", f"the release of v0.6.1 on {self.tip[:12]} is not finished"], self.findings(d, VADGR, 5))

    def test_one_that_may_not_be_released_holds_its_repository(self):
        cases = {"L3": lambda: self.ceiling("L3"), "a freeze": lambda: self.ceiling("L4", frozen=True), "continuity unread": self.continuity}
        for name, make in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.patch()
                make()
                d = self.decided()
                self.assertEqual(self.release(d)["step"], "none")
                self.assertIn(["merge", "held", f"the release of v0.6.1 on {self.tip[:12]} is not finished"], self.findings(d, VADGR, 5))

    def test_a_version_that_the_plan_took_since_is_not_released_as_a_patch(self):
        self.patch()
        self.keep(self.w.docs, "main")
        self.w.on(self.w.docs, "main", {"PLANS.md": PLAN.replace("| 2 | `0.7.0` |", "| 2 | `0.6.1`, `0.7.0` |")}, parents=[self.w.docs.tip()])
        d = self.decided()
        self.assertEqual((self.release(d)["step"], "the plan names v0.6.1" in self.release(d)["state"]), ("none", True), self.release(d))
        self.assertNotIn("the release of", " ".join(f[2] for f in self.findings(d, VADGR, 5)))

    def test_one_that_has_its_tag_is_finished_whatever_the_plan_names_since(self):
        self.patch()
        self.tag("v0.6.1")
        self.keep(self.w.docs, "main")
        self.w.on(self.w.docs, "main", {"PLANS.md": PLAN.replace("| 2 | `0.7.0` |", "| 2 | `0.6.1`, `0.7.0` |")}, parents=[self.w.docs.tip()])
        entry = self.release(self.decided())
        self.assertEqual((entry["version"], "the plan names" in entry["state"]), ("v0.6.1", False), entry)

    def test_one_under_a_later_merge_holds_nothing(self):
        self.patch()
        self.merged_tip(by={"login": OWNER, "type": "User"}, ref="vadgr-win-01/x")
        self.assertNotIn("release", " ".join(f[2] for f in self.findings(self.decided(), VADGR, 5)))

    def test_the_brake_lets_a_patch_of_its_line_through(self):
        self.patch()
        self.assertEqual(self.under()["step"], "tag")
        self.assertEqual(self.under(ledger=("vadgr 0.9.0",))["step"], "tag")

    def test_the_brake_stops_every_other_release(self):
        def other(*minors):
            return Brake("on", self.BRAKED.tripped_at, self.BRAKED.lifts_after, minors)
        cases = {"another line": lambda: (self.patch(), self.under(other("vadgr 0.5.9")))[1],
                 "another repository": lambda: (self.patch(), self.under(other("vadgr-mobile 0.6.0")))[1],
                 "the version itself": lambda: (self.patch(), self.under(other("vadgr 0.6.1")))[1],
                 "a line that only the ledger names": lambda: (self.patch(), self.under(OFF, ledger=("vadgr 0.6.0",)))[1],
                 "a planned row": lambda: (self.patch("planned work"), self.under())[1],
                 "a planned row in capitals": lambda: (self.patch("`Planned`: the next minor"), self.under())[1],
                 "a minor": lambda: (self.candidate(), self.under(other("vadgr 0.7.0", "vadgr 0.6.0")))[1]}
        for name, make in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.ledger(self.plain_ledger())
                entry = make()
                self.assertEqual((entry["step"], entry["state"]), ("none", "no release: the brake is on"))

    def test_no_brake_lets_a_patch_past_the_other_checks(self):
        cases = {"HALT": lambda: self.control(HALT="stop\n"), "a freeze": lambda: self.ceiling("L4", frozen=True), "L3": lambda: self.ceiling("L3")}
        for name, make in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.patch()
                make()
                self.assertEqual(self.under()["step"], "none")

    def test_with_no_brake_read_a_patch_is_not_released(self):
        self.patch()
        record = self.record()
        with mock.patch.object(compute, "oracle_compute", side_effect=ValueError("x")):
            self.assertEqual(self.release(decide(record))["state"], "no release: the brake cannot be read")


# -- the checks before any release write --------------------------------------------------------

class ReleaseCheckTests(ReleaseCase):
    def no_release(self, d) -> dict:
        entry = self.release(d)
        self.assertEqual(entry["step"], "none")
        return entry

    def test_no_ceiling_record_is_l4_and_releases_and_no_continuity_record_is_none(self):
        self.candidate()
        d = self.decided()
        self.assertEqual((d.ceiling["level"], d.continuity), ("L4", "none"))
        self.assertEqual(self.release(d)["step"], "tag")

    def test_halt_l3_a_freeze_and_an_unreadable_ceiling_give_no_release(self):
        cases = {"HALT": lambda: self.control(HALT="stop\n"), "L3": lambda: self.ceiling("L3"),
                 "a freeze": lambda: self.ceiling("L4", frozen=True),
                 "an unreadable ceiling": lambda: self.control(**{"authority/ceiling.json": "not json"})}
        for name, make in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.candidate()
                make()
                self.no_release(self.decided())

    def test_a_brake_that_cannot_be_read_gives_no_release(self):
        self.candidate()
        with mock.patch.object(compute, "_brake", return_value=(None, "the plan cannot be read")):
            d = self.decided()
        self.assertIsNone(d.brake)
        self.no_release(d)

    def test_a_brake_on_gives_no_release(self):
        self.merged_tip()
        self.brake_on()
        d = self.decided()
        self.assertEqual(d.brake["state"], "on")
        self.no_release(d)

    def test_a_continuity_record_readable_or_not_gives_no_release(self):
        for readable in (True, False):
            with self.subTest(readable=readable):
                self.gh = self.w.github()
                self.merged_tip()
                self.continuity(readable)
                d = self.decided()
                self.assertEqual(d.continuity, "unread")
                self.no_release(d)


# -- the step of each product -------------------------------------------------------------------

class TagStepTests(ReleaseCase):
    def step(self) -> tuple[str, str]:
        entry = self.release(self.decided())
        return entry["step"], entry["state"]

    def test_no_tag_is_the_tag_step(self):
        self.candidate()
        self.assertEqual(self.step()[0], "tag")

    def test_a_tag_with_no_run_on_it_waits(self):
        self.candidate()
        self.tag()
        self.assertEqual(self.step(), ("none", "waiting: no run on v0.7.0 since the tag"))

    def test_a_tag_whose_release_run_still_runs_waits(self):
        self.candidate()
        self.tag()
        self.tag_runs(self.run_(80, status="in_progress", conclusion=None), self.run_(81, conclusion="failure"))
        self.assertEqual(self.step(), ("none", "waiting: the release workflow runs"))

    def test_a_tag_whose_runs_all_failed_is_refused(self):
        self.candidate()
        self.tag()
        self.tag_runs(self.run_(80, conclusion="failure"), self.run_(81, conclusion="cancelled"))
        self.assertEqual(self.step(), ("none", "refused: the release workflow failed"))

    def test_a_tag_whose_run_passed_with_no_release_published_waits(self):
        self.candidate()
        self.tag()
        self.tag_runs(self.run_(80), self.run_(81, conclusion="failure"))
        self.published(draft=True)
        self.assertEqual(self.step(), ("none", "waiting: a run on v0.7.0 passed and no release is published"))

    def test_a_tag_with_its_release_published_is_released(self):
        self.candidate()
        self.tag()
        self.tag_runs(self.run_(80))
        self.published()
        self.assertEqual(self.step(), ("none", "released"))


class CandidateStepTests(CandidateCase):
    def entry(self) -> dict:
        return self.release(self.decided())

    def test_no_keyed_run_dispatches_both_architectures_and_one_dispatches_the_other(self):
        self.candidate()
        entry = self.entry()
        self.assertEqual((entry["path"], entry["step"], entry["runs"], entry["assets"]),
                         ("candidate", "dispatch", {"x64": None, "arm64": None}, []))
        self.runs(self.keyed(50, 3, "x64", status="in_progress", conclusion=None))
        entry = self.entry()
        self.assertEqual((entry["step"], entry["runs"]), ("dispatch", {"x64": 50, "arm64": None}))

    def test_a_first_keyed_run_not_completed_waits(self):
        self.candidate()
        self.runs(self.keyed(50, 3, "x64", status="in_progress", conclusion=None), self.keyed(51, 4, "arm64"))
        self.assertEqual((self.entry()["step"], self.entry()["state"]), ("none", "waiting: the candidate runs"))

    def test_a_first_keyed_run_that_failed_or_passed_on_a_second_attempt_is_refused(self):
        for name, change in {"failed": {"conclusion": "failure"}, "attempt 2": {"run_attempt": 2}}.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.candidate()
                self.runs(self.keyed(50, 3, "x64", **change), self.keyed(51, 4, "arm64"))
                self.gh.fixture[f"repos/{VADGR}/actions/runs/50/attempts/1"] = self.keyed(50, 3, "x64", conclusion="failure")
                self.artifacts(50, X64)
                self.artifacts(51, ARM)
                entry = self.entry()
                self.assertEqual((entry["step"], entry["state"]), ("none", "refused: the candidate failed"))

    def test_both_passed_with_assets_and_no_tag_is_the_tag_step_with_the_sorted_pairs(self):
        self.candidate()
        self.passed()
        entry = self.entry()
        self.assertEqual((entry["step"], entry["runs"], entry["assets"]), ("tag", {"x64": 50, "arm64": 51}, PAIRS))

    def test_the_tag_on_the_tip_with_no_published_release_is_the_publish_step(self):
        self.candidate()
        self.passed()
        self.tag()
        self.published(draft=True)
        entry = self.entry()
        self.assertEqual((entry["step"], entry["assets"]), ("publish", PAIRS))

    def test_the_tag_with_its_release_published_is_released(self):
        self.candidate()
        self.passed()
        self.tag()
        self.published()
        entry = self.entry()
        self.assertEqual((entry["step"], entry["state"], entry["assets"]), ("none", "released", []))


class AssetTests(CandidateCase):
    def state(self) -> tuple[str, str, list]:
        entry = self.release(self.decided())
        return entry["step"], entry["state"], entry["assets"]

    def test_no_release_artifact_is_refused(self):
        self.candidate()
        self.passed(x64=("logs",), arm=())
        self.assertEqual(self.state(), ("none", "refused: the candidate gave no asset", []))

    def test_a_release_artifact_whose_name_cannot_be_read_is_refused(self):
        for name in ("release." + "1" * 63 + ".a.msi", "release." + "A" * 64 + ".a.msi", "release." + "1" * 64 + ".-a",
                     "release." + "1" * 64 + "." + "a" * 201, "release.x"):
            with self.subTest(name=name):
                self.gh = self.w.github()
                self.candidate()
                self.passed(x64=(X64, name))
                self.assertEqual(self.state(), ("none", "refused: the candidate gave an artifact whose name cannot be read", []))

    def test_one_asset_name_with_two_hashes_is_refused_and_one_hash_twice_is_one_asset(self):
        self.candidate()
        self.passed(x64=(X64, "release." + "3" * 64 + ".vadgr-arm64.msi"))
        self.assertEqual(self.state(), ("none", "refused: two hashes for vadgr-arm64.msi", []))
        self.passed(x64=(X64, ARM))
        self.assertEqual(self.state(), ("tag", self.state()[1], PAIRS))


# -- the merges a release holds -----------------------------------------------------------------

class StarveTests(ReleaseCase):
    def test_a_passing_product_pull_request_is_held_while_every_release_check_passes(self):
        self.candidate()
        d = self.decided()
        self.assertEqual(self.release(d)["step"], "tag")
        self.assertEqual(self.findings(d, VADGR, 5), self.held())
        self.assertEqual(d.merges, [])

    def test_it_is_held_once_the_tag_exists_even_under_l3(self):
        self.candidate()
        self.tag()
        for name, make in {"L4": lambda: None, "L3": lambda: self.ceiling("L3")}.items():
            with self.subTest(case=name):
                make()
                self.assertEqual(self.findings(self.decided(), VADGR, 5), self.held())

    def test_it_merges_once_the_release_is_released_or_refused(self):
        """A patch release, so that its release leaves the item's iteration open."""
        for name, conclusion in (("released", "success"), ("refused", "failure")):
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.merged_tip(ref="vadgr/4.2/patch-vadgr-0.6.1")
                self.w.product.tag("v0.6.1", self.tip)
                try:
                    self.tag_runs(self.run_(80, conclusion=conclusion), name="v0.6.1")
                    if conclusion == "success":
                        self.published("v0.6.1")
                    d = self.decided()
                finally:
                    self.w.product.run("tag", "-d", "v0.6.1")
                self.assertEqual(self.release(d)["state"], {"success": "released", "failure": "refused: the release workflow failed"}[conclusion])
                self.assertEqual(self.findings(d, VADGR, 5), [])
                self.assertIn((VADGR, 5, None), self.merged(d))

    def test_with_no_tag_it_merges_under_l3_a_freeze_a_brake_on_or_null_and_continuity_unread(self):
        cases = {"L3": lambda: self.ceiling("L3"), "a freeze": lambda: self.ceiling("L4", frozen=True),
                 "a brake on": self.brake_on, "continuity unread": self.continuity}
        for name, make in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github()
                self.merged_tip()
                self.item()
                make()
                d = self.decided()
                self.assertEqual(self.release(d)["step"], "none")
                self.assertEqual(self.findings(d, VADGR, 5), [])
        self.gh = self.w.github()
        self.candidate()
        with mock.patch.object(compute, "_brake", return_value=(None, "the plan cannot be read")):
            d = self.decided()
        self.assertEqual(self.findings(d, VADGR, 5), [])

    def test_a_tip_that_is_no_candidate_holds_nothing(self):
        self.merged_tip(by={"login": OWNER, "type": "User"})
        self.item()
        self.assertEqual(self.findings(self.decided(), VADGR, 5), [])

    def test_a_release_that_cannot_be_read_holds_its_products_merges(self):
        head = self.merged_tip()["head"]["sha"]
        self.item()
        d = self.without(f"repos/{VADGR}/git/commits/{head}")
        entry = self.release(d)
        self.assertEqual(entry["step"], "none")
        self.assertTrue(entry["state"].startswith("unread: "), entry["state"])
        self.assertEqual(self.findings(d, VADGR, 5), [["merge", "held", f"the release of {VADGR} cannot be read"]])

    def test_a_missing_pull_request_of_a_tip_on_the_line_is_unread(self):
        self.candidate()
        d = self.without(f"repos/{VADGR}/commits/{self.tip}/pulls")
        self.assertTrue(self.release(d)["state"].startswith("unread: "))
        self.assertEqual(self.findings(d, VADGR, 5), [["merge", "held", f"the release of {VADGR} cannot be read"]])


class CandidateStarveTests(CandidateCase):
    def test_under_l3_a_keyed_run_holds_the_merges_and_none_lets_them_through(self):
        self.candidate()
        self.ceiling("L3")
        d = self.decided()
        self.assertEqual(self.findings(d, VADGR, 5), [])
        self.runs(self.keyed(50, 3, "x64", status="in_progress", conclusion=None))
        d = self.decided()
        self.assertEqual(self.release(d)["step"], "none")
        self.assertEqual(self.findings(d, VADGR, 5), self.held())


# -- three products -----------------------------------------------------------------------------

class ProductsTests(ReleaseCase):
    """Three products: the plain one, one whose tip is a patch merge with its tag and no run yet, and
    one whose tip is older than the oracle's start."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.clones = {}
        for full, when in ((CU, "2026-12-07T00:00:00Z"), (MOBILE, "2026-11-01T00:00:00Z")):
            clone = Clone(cls.tmp / full.split("/")[1])
            clone.files = {"README.md": full + "\n"}
            clone.commit(message="first", when=when)
            cls.clones[full] = clone
        cu = cls.clones[CU]
        kept = dict(cu.files)
        cls.cu_head = cu.commit({}, "patch", "2026-12-06T00:00:00Z", parents=[], branch="vadgr/4.2/patch-vadgr-computer-use-0.1.1")
        cu.files = kept
        cu.tag("v0.1.1", cu.tip("main"))

    def setUp(self):
        super().setUp()
        repos = {**REPOSITORIES, "vadgr-computer-use": CU, "vadgr-mobile": MOBILE}
        self.control(**{"constants.json": json.dumps(full_constants(repositories=repos)),
                        "authority/settings.json": json.dumps({**SETTINGS, "products": [VADGR, CU, MOBILE]})})
        for full, clone in self.clones.items():
            self.gh.repos[full] = (clone.path, "main")
        cu_tip = self.clones[CU].tip("main")
        row = {"number": 2, "merged_at": "2026-12-07T00:00:00Z", "merged_by": {"login": "release[bot]", "type": "Bot"},
               "merge_commit_sha": cu_tip, "base": {"ref": "main"}, "head": {"ref": "vadgr/4.2/patch-vadgr-computer-use-0.1.1", "sha": self.cu_head}}
        self.gh.fixture[f"repos/{CU}/commits/{cu_tip}/pulls"] = [row]
        self.gh.fixture[f"repos/{CU}/pulls/2"] = row

    def test_one_entry_for_each_product_in_the_constants_order_and_a_waiting_product_holds_no_other(self):
        d = self.decided()
        self.assertEqual([r["repo"] for r in d.releases], [VADGR, CU, MOBILE])
        cu = self.release(d, CU)
        self.assertEqual((cu["step"], cu["state"], cu["version"]), ("none", "waiting: no run on v0.1.1 since the tag", "v0.1.1"))
        self.assertTrue(self.release(d, MOBILE)["state"].startswith("not a candidate"))
        self.assertTrue(self.release(d, VADGR)["state"].startswith("not a candidate"))
        self.assertEqual(self.findings(d, VADGR, 5), [])
        self.assertIn((VADGR, 5, None), self.merged(d))


# -- the CI re-runs -----------------------------------------------------------------------------

class RerunCapTests(ReleaseCase):
    def failing(self, *runs: dict, more: tuple = ()) -> None:
        """Pull request #5 with its test check failed, and those runs on its head."""
        path = f"repos/{VADGR}/commits/{self.w.head}/check-runs?"
        self.gh.checks[path] = [check_run("test", 1, self.w.head, "failure"), *more, *self.gh.checks[path][1:]]
        self.gh.runs[f"repos/{VADGR}/actions/runs?head_sha={self.w.head}&"] = list(runs)

    def ci(self, id_: int, attempt: int = 1, conclusion: str = "failure", workflow: str = "ci", **changes) -> dict:
        return {"id": id_, "run_number": id_, "run_attempt": attempt, "status": "completed", "conclusion": conclusion,
                "path": f".github/workflows/{workflow}.yml", "event": "pull_request", "head_sha": self.w.head, **changes}

    def test_a_failed_run_of_a_head_below_the_cap_is_run_again_once_and_the_lowest_id_first(self):
        self.failing(self.ci(72), self.ci(70, conclusion="timed_out"), self.ci(71, conclusion="success"))
        d = self.decided()
        self.assertEqual(self.gates(d, VADGR, 5), {("ci", "refused")})
        self.assertEqual(d.reruns, [{"repo": VADGR, "number": 5, "head": self.w.head, "run": 70, "attempt": 1}])

    def test_the_count_is_the_sum_of_attempts_less_one_over_every_run_of_the_head(self):
        self.failing(self.ci(70, attempt=2), self.ci(71, conclusion="success"))
        self.assertEqual(self.decided().reruns, [{"repo": VADGR, "number": 5, "head": self.w.head, "run": 70, "attempt": 2}])
        self.failing(self.ci(70, attempt=2), self.ci(71, attempt=2, conclusion="success", workflow="other"))
        self.assertEqual(self.decided().reruns, [])
        self.failing(self.ci(70, attempt=3))
        self.assertEqual(self.decided().reruns, [])

    def test_a_run_of_a_workflow_the_default_branch_does_not_define_is_not_run_again(self):
        self.failing(self.ci(70, workflow="other"), self.ci(71, status="in_progress", conclusion=None))
        self.assertEqual(self.decided().reruns, [])

    def test_a_finding_of_another_gate_gives_no_re_run(self):
        self.failing(self.ci(70))
        self.ledger([])
        d = self.decided()
        self.assertIn(("ci", "refused"), self.gates(d, VADGR, 5))
        self.assertGreater(len(self.gates(d, VADGR, 5)), 1)
        self.assertEqual(d.reruns, [])

    def test_a_refused_review_beside_the_refused_ci_row_gives_no_re_run_and_the_ci_row_alone_gives_one(self):
        self.failing(self.ci(70))
        self.assertEqual(self.gates(self.decided(), VADGR, 5), {("ci", "refused")})
        self.assertEqual(len(self.decided().reruns), 1)
        path = f"repos/{VADGR}/commits/{self.w.head}/check-runs?"
        review = next(c for c in self.gh.checks[path] if c["name"] == "review")
        failed = read_verdict(review["output"]["summary"])._replace(verdict="fail", on=("diff",))
        self.gh.checks[path] = [c for c in self.gh.checks[path] if c is not review] + [
            {**review, "conclusion": "failure", "output": {**review["output"], "summary": dump_verdict(failed)}}]
        d = self.decided()
        self.assertIn(("ci", "refused"), self.gates(d, VADGR, 5))
        self.assertTrue(any(gate != "ci" and kind == "refused" for gate, kind in self.gates(d, VADGR, 5)), self.gates(d, VADGR, 5))
        self.assertFalse(any(kind in ("wait", "unread") for _, kind in self.gates(d, VADGR, 5)))
        self.assertEqual(d.reruns, [])

    def test_a_ci_wait_gives_no_re_run(self):
        self.failing(self.ci(70))
        path = f"repos/{VADGR}/commits/{self.w.head}/check-runs?"
        self.gh.checks[path] = [check_run("test", 1, self.w.head, status="in_progress"), *self.gh.checks[path][1:]]
        d = self.decided()
        self.assertEqual(self.gates(d, VADGR, 5), {("ci", "wait")})
        self.assertEqual(d.reruns, [])

    def test_re_runs_need_halt_absent_and_a_ceiling_of_l1(self):
        self.failing(self.ci(70))
        for name, make, expected in (("L1", lambda: self.ceiling("L1"), 1), ("L0", lambda: self.ceiling("L0"), 0),
                                     ("HALT", lambda: self.control(HALT="stop\n"), 0)):
            with self.subTest(case=name):
                make()
                self.assertEqual(len(self.decided().reruns), expected)


# -- a run with no pull request considered -----------------------------------------------------

class IdleReleaseTests(ReleaseCase):
    def test_with_no_pull_request_the_brake_and_the_releases_are_still_decided(self):
        self.candidate()
        for full in (DOCS, VADGR):
            self.gh.lists.pop(f"repos/{full}/pulls?state=open&base=main&sort=created&direction=asc&", None)
        d = self.decided()
        self.assertEqual((d.pulls, d.merges, d.reruns, d.mode["open"]), ([], [], [], None))
        self.assertEqual(d.brake["state"], "off")
        self.assertEqual(self.release(d)["step"], "tag")


if __name__ == "__main__":
    unittest.main()
