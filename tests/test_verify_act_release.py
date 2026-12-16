"""The act job's release path and CI re-runs over the write stand-in: each step's re-reads, its
write and the read that proves it, the order of a run, and what an unknown write stops. The release
entries are put into a real decision of the world, on the skill repository, which no merge of the
world touches, so each test sees its own step alone."""

import subprocess
import unittest
from dataclasses import replace
from unittest import mock

from tests.compute_world import DOCS, SKILL, VADGR, owner_files
from tests.test_verify_act import ActCase, MOVED_IN_RUN, STOPPED
from verify import act as A
from verify import api
from verify.candidates import WORKFLOW
from verify.decision import dump, load

HEX = "a" * 64
OTHER_HEX = "b" * 64
ASSET = "vadgr-0.7.0-x64.zip"
V = "v0.7.0"


class ReleaseActCase(ActCase):
    def setUp(self):
        super().setUp()
        state = mock.patch.object(api, "_allowed", None)    # each test starts and ends with no limit
        state.start()
        self.addCleanup(state.stop)
        self.keep(self.w.skill, "main")
        self.tip = self.w.skill.tip("main")
        self.addCleanup(self.untag, V)

    def untag(self, name: str) -> None:
        subprocess.run(["git", "-C", str(self.w.skill.path), "tag", "-d", name], capture_output=True, timeout=600)

    def entry(self, step: str, path: str = "candidate", runs: dict | None = None, assets: list | None = None,
              state: str = "a step to make", version: str | None = V) -> dict:
        if assets is None:
            assets = [[ASSET, HEX]] if path == "candidate" and step in ("tag", "publish") else []
        return {"repo": SKILL, "path": path, "commit": self.tip, "version": version, "pull": 4, "step": step,
                "state": state, "runs": runs or {"x64": None, "arm64": None}, "assets": assets}

    def deciding(self, *releases: dict, reruns: tuple = (), d=None):
        d = d or self.decided()
        return load(dump(replace(d, releases=list(releases), reruns=list(reruns))))

    def keyed(self, run_id: int, architecture: str, **changes) -> dict:
        row = {"id": run_id, "path": WORKFLOW, "event": "workflow_dispatch", "head_sha": self.tip, "run_number": run_id,
               "display_title": f"candidate {self.tip} {architecture}", "run_attempt": 1, "status": "completed",
               "conclusion": "success", **changes}
        self.gh.fixture[f"repos/{SKILL}/actions/runs/{run_id}"] = row
        return row

    def both_keyed(self, **changes) -> dict:
        self.keyed(51, "x64", **changes)
        self.keyed(52, "arm64")
        return {"x64": 51, "arm64": 52}

    def draft(self, release: int = 77, assets: list | None = None, **changes) -> dict:
        if assets is None:
            assets = [{"name": ASSET, "digest": f"sha256:{HEX}", "state": "uploaded"}]
        row = {"id": release, "tag_name": V, "draft": True, "assets": assets, **changes}
        self.gh.lists.setdefault(f"repos/{SKILL}/releases?", []).append(row)
        return row

    def tagged_tip(self, commit: str | None = None) -> None:
        self.w.skill.tag(V, commit or self.tip)

    def mine(self, lines) -> list:
        return [(line.what, line.text) for line in lines if line.repo == SKILL]

    def release_writes(self) -> list:
        return [(method, path) for method, path in self.gh.writes() if path.startswith(f"repos/{SKILL}/")]

    def failing_pull(self) -> tuple:
        """The skill pull request, open and not merged in the decision, with its failed CI run."""
        head = self.skill_pull()
        d = self.decided()
        merges = [{**m, "after": None if m["after"] is None else m["after"] - 1} for m in d.merges if m["repo"] != SKILL]
        d = replace(d, merges=merges)
        self.gh.fixture[f"repos/{SKILL}/actions/runs/61"] = {"id": 61, "run_attempt": 1, "head_sha": head,
                                                            "status": "completed", "conclusion": "failure"}
        return d, {"repo": SKILL, "number": 3, "head": head, "run": 61, "attempt": 1}


# -- each step, made and proved ------------------------------------------------------------------------

class ReleaseStepActTests(ReleaseActCase):
    def test_a_dispatch_step_dispatches_each_architecture_with_no_keyed_run_on_the_default_branch(self):
        d = self.deciding(self.entry("dispatch"))
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("dispatched", SKILL, None), ("dispatched", SKILL, None),
                                            ("merged", DOCS, 9)])
        self.assertEqual(self.gh.dispatched, [(SKILL, {"ref": "main", "inputs": {"architecture": "x64"}}),
                                              (SKILL, {"ref": "main", "inputs": {"architecture": "arm64"}})])

    def test_a_dispatch_step_with_one_keyed_run_dispatches_the_other_architecture_alone(self):
        self.keyed(51, "x64")
        d = self.deciding(self.entry("dispatch", runs={"x64": 51, "arm64": None}))
        self.assertEqual(self.mine(self.acted(d)), [("dispatched", f"the candidate for arm64 on {self.tip[:12]}")])
        self.assertEqual([sent["inputs"] for _, sent in self.gh.dispatched], [{"architecture": "arm64"}])

    def test_a_tag_step_of_a_candidate_tags_the_tip_after_reading_both_keyed_runs(self):
        d = self.deciding(self.entry("tag", runs=self.both_keyed()))
        self.assertEqual(self.mine(self.acted(d)), [("tagged", f"{V} on {self.tip[:12]}")])
        self.assertEqual(self.w.skill.run("rev-parse", f"refs/tags/{V}").strip(), self.tip)
        asked = [path for method, path in self.gh.log if method == "GET"]
        self.assertIn(f"repos/{SKILL}/actions/runs/51", asked)
        self.assertIn(f"repos/{SKILL}/actions/runs/52", asked)

    def test_a_tag_step_of_a_product_with_no_candidate_workflow_reads_no_run(self):
        d = self.deciding(self.entry("tag", path="tag"))
        self.assertEqual(self.mine(self.acted(d)), [("tagged", f"{V} on {self.tip[:12]}")])
        self.assertFalse([p for _, p in self.gh.log if "/actions/" in p])

    def test_a_publish_step_publishes_the_one_draft_and_reads_its_assets_again(self):
        self.tagged_tip()
        self.draft()
        d = self.deciding(self.entry("publish", runs=self.both_keyed()))
        self.assertEqual(self.mine(self.acted(d)), [("published", f"{V} with 1 assets")])
        self.assertEqual(self.release_writes(), [("PATCH", f"repos/{SKILL}/releases/77")])
        n = self.gh.log.index(("PATCH", f"repos/{SKILL}/releases/77"))
        self.assertEqual(self.gh.log[n + 1:n + 3], [("GET", f"repos/{SKILL}/releases/77"),
                                                    ("GET", f"repos/{SKILL}/releases/77/assets?per_page=100&page=1")])

    def test_a_rerun_re_runs_the_failed_run_and_proves_its_next_attempt(self):
        d, rerun = self.failing_pull()
        d = self.deciding(reruns=(rerun,), d=d)
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("rerun", SKILL, 3), ("merged", DOCS, 9)])
        self.assertEqual(self.gh.fixture[f"repos/{SKILL}/actions/runs/61"]["run_attempt"], 2)
        self.assertEqual(self.release_writes(), [("POST", f"repos/{SKILL}/actions/runs/61/rerun-failed-jobs")])

    def test_each_state_with_no_step_gives_its_word_and_no_write_and_stops_nothing(self):
        for state, what, code in (("not a candidate: an owner merge", "nothing", 0), ("no release: HALT is set", "skipped", 0),
                                  ("waiting: the candidate runs", "waiting", 0), ("released", "released", 0),
                                  ("refused: the candidate failed", "refused", 1), ("unread: ValueError: x", "unread", 1)):
            with self.subTest(state=state):
                self.reset()
                self.gh = self.w.github(type(self.gh))
                d = self.deciding(self.entry("none", state=state, version=None))
                lines = self.acted(d)
                self.assertEqual(self.said(lines), [("merged", VADGR, 5), (what, SKILL, None), ("merged", DOCS, 9)])
                self.assertEqual(lines[1].text, state)
                self.assertEqual(self.release_writes(), [])
                self.reset()
                self.gh = self.w.github(type(self.gh))
                self.assertEqual(self.call_main(dump(self.deciding(self.entry("none", state=state, version=None))))[0], code)

    def test_the_compute_jobs_release_line_comes_between_the_product_merges_and_the_documents_merge(self):
        d = self.decided(releases=True)
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("nothing", VADGR, None), ("merged", DOCS, 9)])
        self.assertTrue(lines[1].text.startswith("not a candidate: "), lines[1].text)


# -- the order of a run ----------------------------------------------------------------------------------

class ReleaseOrderTests(ReleaseActCase):
    def test_the_re_runs_then_the_release_steps_come_after_the_product_merges_and_before_the_documents_merge(self):
        d, rerun = self.failing_pull()
        d = self.deciding(self.entry("tag", path="tag"), reruns=(rerun,), d=d)
        lines = self.acted(d)
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("rerun", SKILL, 3), ("tagged", SKILL, None),
                                            ("merged", DOCS, 9)])
        self.assertEqual(self.gh.writes(), [("PUT", self.put(VADGR, 5)),
                                            ("POST", f"repos/{SKILL}/actions/runs/61/rerun-failed-jobs"),
                                            ("POST", f"repos/{SKILL}/git/refs"), ("PUT", self.put(DOCS, 9))])

    def test_a_repository_merged_in_the_run_takes_no_release_step(self):
        d = self.decided()
        entry = {**self.entry("tag", path="tag"), "repo": VADGR, "commit": d.bases[VADGR]["tip"]}
        lines = self.acted(self.deciding(entry, d=d))
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("skipped", VADGR, None), ("merged", DOCS, 9)])
        self.assertEqual(lines[1].text, f"the tip of {VADGR} moved in this run")
        self.assertEqual([w for w in self.gh.writes() if w[0] == "POST"], [])

    def test_an_unknown_tag_stops_every_later_write(self):
        self.gh.release_script["tag"] = ("status", 500)
        lines = self.acted(self.deciding(self.entry("tag", path="tag")))
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("unknown", SKILL, None), ("skipped", DOCS, 9)])
        self.assertEqual(lines[2].text, STOPPED)
        self.assertEqual(self.merges(), [self.put(VADGR, 5)])

    def test_an_unknown_dispatch_stops_the_other_architecture_and_the_documents_merge(self):
        self.gh.release_script["dispatch"] = ("status", 500)
        lines = self.acted(self.deciding(self.entry("dispatch")))
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("unknown", SKILL, None), ("skipped", SKILL, None),
                                            ("skipped", DOCS, 9)])
        self.assertEqual([lines[2].text, lines[3].text], [STOPPED, STOPPED])
        self.assertEqual(len(self.gh.dispatched), 0)

    def test_a_refused_or_unread_release_line_stops_no_later_write(self):
        d, rerun = self.failing_pull()
        refused = {**self.entry("none", state="refused: the candidate failed", version=None)}
        lines = self.acted(self.deciding(refused, reruns=(rerun,), d=d))
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("rerun", SKILL, 3), ("refused", SKILL, None),
                                            ("merged", DOCS, 9)])


# -- the re-reads before each write -----------------------------------------------------------------------

class ReleaseRereadTests(ReleaseActCase):
    def test_a_tip_that_moved_after_the_fetch_skips_the_dispatch(self):
        d = self.deciding(self.entry("dispatch"))
        self.move(self.w.skill, "main", "late")
        self.assertEqual(self.mine(self.acted(d)), [("skipped", f"the tip of {SKILL} moved after the fetch")] * 2)
        self.assertEqual(self.gh.dispatched, [])

    def test_a_keyed_run_listed_again_skips_the_dispatch_of_its_architecture(self):
        d = self.deciding(self.entry("dispatch"))
        self.gh.runs[f"repos/{SKILL}/actions/workflows/candidate.yml/runs?head_sha={self.tip}&"] = [self.keyed(70, "x64")]
        self.assertEqual(self.mine(self.acted(d)), [("skipped", f"a keyed run on {self.tip[:12]} for x64 exists"),
                                                    ("dispatched", f"the candidate for arm64 on {self.tip[:12]}")])
        self.assertEqual([sent["inputs"]["architecture"] for _, sent in self.gh.dispatched], ["arm64"])

    def test_a_tip_that_moved_after_the_fetch_skips_the_tag_before_any_run_or_tag_is_read(self):
        for path in ("candidate", "tag"):
            with self.subTest(path=path):
                self.untag(V)
                self.gh = self.w.github(type(self.gh))
                d = self.deciding(self.entry("tag", path=path, runs=self.both_keyed() if path == "candidate" else None))
                self.move(self.w.skill, "main", f"late-{path}")
                self.assertEqual(self.mine(self.acted(d)), [("skipped", f"the tip of {SKILL} moved after the fetch")])
                self.assertEqual(self.release_writes(), [])
                asked = [p for m, p in self.gh.log if m == "GET"]
                self.assertFalse([p for p in asked if "/actions/runs/" in p or "/git/ref/tags/" in p], asked)
                self.reset()
                self.w.put_back(self.w.skill, "main", self.tip)

    def test_each_change_of_a_keyed_run_skips_the_tag(self):
        for change in ({"head_sha": "c" * 40}, {"display_title": f"candidate {self.tip} arm64"}, {"path": ".github/workflows/x.yml"},
                       {"run_attempt": 2}, {"conclusion": "failure"}):
            with self.subTest(change=change):
                d = self.deciding(self.entry("tag", runs=self.both_keyed(**change)))
                self.assertEqual([w for w, _ in self.mine(self.acted(d))], ["skipped"])
                self.assertEqual(self.release_writes(), [])
                self.reset()

    def test_a_tag_that_exists_skips_the_tag(self):
        self.tagged_tip()
        d = self.deciding(self.entry("tag", path="tag"))
        self.assertEqual(self.mine(self.acted(d)), [("skipped", f"{V} exists")])
        self.assertEqual(self.release_writes(), [])

    def test_a_tag_missing_or_on_another_commit_skips_the_publish(self):
        for commit in (None, self.w.skill_head):
            with self.subTest(commit=commit):
                self.untag(V)
                if commit:
                    self.tagged_tip(commit)
                self.gh = self.w.github(type(self.gh))
                self.draft()
                d = self.deciding(self.entry("publish", runs=self.both_keyed()))
                self.assertEqual(self.mine(self.acted(d)), [("skipped", f"{V} is not on {self.tip[:12]}")])
                self.assertEqual(self.release_writes(), [])
                self.reset()

    def test_an_annotated_tag_is_unread_and_names_the_cure(self):
        self.tagged_tip()
        self.draft()
        self.gh.faults[f"repos/{SKILL}/git/ref/tags/{V}"] = [(200, {"ref": f"refs/tags/{V}", "object": {"type": "tag", "sha": "b" * 40}})]
        lines = self.acted(self.deciding(self.entry("publish", runs=self.both_keyed())))
        self.assertIn(("unread", SKILL, None), self.said(lines))
        self.assertTrue(any("annotated" in one.text for one in lines), lines)
        self.assertEqual(self.release_writes(), [])

    def test_no_draft_or_two_drafts_skip_the_publish(self):
        self.tagged_tip()
        for drafts, why in ((0, f"0 drafts of {V}"), (2, f"2 drafts of {V}")):
            with self.subTest(drafts=drafts):
                self.gh = self.w.github(type(self.gh))
                self.draft(release=80, draft=False)
                for n in range(drafts):
                    self.draft(release=77 + n)
                d = self.deciding(self.entry("publish", runs=self.both_keyed()))
                self.assertEqual(self.mine(self.acted(d)), [("skipped", why)])
                self.assertEqual(self.release_writes(), [])
                self.reset()

    def test_each_change_of_the_failed_run_or_the_head_skips_the_rerun(self):
        for name in ("attempt", "head", "passed", "pull head"):
            with self.subTest(change=name):
                self.gh = self.w.github(type(self.gh))
                d, rerun = self.failing_pull()
                run = self.gh.fixture[f"repos/{SKILL}/actions/runs/61"]
                if name == "attempt":
                    run["run_attempt"] = 2
                elif name == "head":
                    run["head_sha"] = "c" * 40
                elif name == "passed":
                    run["conclusion"] = "success"
                else:
                    self.gh.pulls[(SKILL, 3)] = {**self.gh.pull(SKILL, 3), "head": {"ref": "vadgr-win-01/better", "sha": "c" * 40}}
                lines = self.acted(self.deciding(reruns=(rerun,), d=d))
                self.assertEqual(self.said(lines)[1], ("skipped", SKILL, 3))
                self.assertEqual(self.release_writes(), [])
                self.reset()

    def test_the_control_ref_and_the_guard_are_read_before_each_release_write_and_rerun(self):
        control, docs, tip = (("GET", f"repos/{DOCS}/git/ref/heads/control"), ("GET", f"repos/{DOCS}"),
                              ("GET", f"repos/{DOCS}/git/ref/heads/main"))
        for step in ("dispatch", "tag", "publish", "rerun"):
            with self.subTest(step=step):
                self.untag(V)
                self.gh = self.w.github(type(self.gh))
                if step == "rerun":
                    d, rerun = self.failing_pull()
                    d = self.deciding(reruns=(rerun,), d=d)
                else:
                    runs = self.both_keyed() if step != "dispatch" else None
                    if step == "publish":
                        self.tagged_tip()
                        self.draft()
                    d = self.deciding(self.entry(step, runs=runs))
                self.acted(d)
                writes = [n for n, (method, path) in enumerate(self.gh.log) if method != "GET" and path.startswith(f"repos/{SKILL}/")]
                self.assertTrue(writes)
                for n in writes:
                    self.assertEqual(self.gh.log[n - 3:n], [control, docs, tip])
                self.reset()

    def test_the_control_ref_moving_after_a_merge_skips_the_release_step(self):
        self.gh.after = lambda method, path: self.w.control(owner_files(HALT="stop\n")) if path == self.put(VADGR, 5) else None
        lines = self.acted(self.deciding(self.entry("tag", path="tag")))
        self.assertEqual(self.mine(lines), [("skipped", MOVED_IN_RUN)])
        self.assertEqual(self.release_writes(), [])

    def test_a_re_read_that_cannot_be_read_is_unread_and_the_run_goes_on(self):
        self.gh.faults[f"repos/{SKILL}/git/ref/tags/{V}"] = [(500, {"message": "x"})]
        lines = self.acted(self.deciding(self.entry("tag", path="tag")))
        self.assertEqual(self.said(lines), [("merged", VADGR, 5), ("unread", SKILL, None), ("merged", DOCS, 9)])
        self.assertEqual(self.release_writes(), [])


# -- the assets of a publish ------------------------------------------------------------------------------

class PublishAssetTests(ReleaseActCase):
    def test_a_missing_extra_wrong_null_or_not_uploaded_asset_skips_the_publish(self):
        good = {"name": ASSET, "digest": f"sha256:{HEX}", "state": "uploaded"}
        cases = {"missing": ([], f"{ASSET} is missing"),
                 "extra": ([good, {**good, "name": "x.zip"}], "x.zip is not in the decision"),
                 "wrong": ([{**good, "digest": f"sha256:{OTHER_HEX}"}], f"{ASSET} has the digest sha256:{OTHER_HEX}"),
                 "null": ([{**good, "digest": None}], f"{ASSET} has the digest None"),
                 "not uploaded": ([{**good, "state": "starter"}], f"{ASSET} is not uploaded")}
        self.tagged_tip()
        for name, (assets, why) in cases.items():
            with self.subTest(case=name):
                self.gh = self.w.github(type(self.gh))
                self.draft(assets=assets)
                d = self.deciding(self.entry("publish", runs=self.both_keyed()))
                self.assertEqual(self.mine(self.acted(d)), [("skipped", f"the draft's assets differ: {why}")])
                self.assertEqual(self.release_writes(), [])
                self.reset()

    def test_assets_that_differ_after_the_publish_give_failed_and_exit_1(self):
        self.tagged_tip()
        row = self.draft()

        def changed(method, path):
            if method == "PATCH":
                row["assets"] = [{**row["assets"][0], "digest": f"sha256:{OTHER_HEX}"}]

        self.gh.after = changed
        d = self.deciding(self.entry("publish", runs=self.both_keyed()))
        self.assertEqual(self.mine(self.acted(d)),
                         [("failed", f"{V} is published and its assets differ: {ASSET} has the digest sha256:{OTHER_HEX}")])
        self.assertIn("failed", A.FAILED)


# -- the unknown-write tables ---------------------------------------------------------------------------------

class ReleaseUnknownTests(ReleaseActCase):
    def outcome(self, kind: str, how, entry: dict | None = None, after=None, d=None, reruns: tuple = ()) -> list:
        self.gh.release_script[kind] = how
        self.gh.after = after
        lines = self.acted(self.deciding(*([entry] if entry else []), reruns=reruns, d=d))
        return [w for w, _ in self.mine(lines)]

    def test_the_dispatch_table(self):
        for how, want in ((("status", 422), ["refused", "dispatched"]), (("status", 500), ["unknown", "skipped"]),
                          (("answer", 200), ["unknown", "skipped"]), ("lose before", ["unknown", "skipped"]),
                          ("lose after", ["unknown", "skipped"])):
            with self.subTest(how=how):
                self.gh = self.w.github(type(self.gh))
                self.assertEqual(self.outcome("dispatch", how, self.entry("dispatch")), want)
                self.reset()

    def test_the_tag_table(self):
        moved = lambda method, path: self.tagged_tip(self.w.skill_head) if method == "POST" else None
        for how, after, want in ((("status", 422), None, "refused"), (("status", 500), None, "unknown"),
                                 ("lose before", None, "unknown"), ("lose after", None, "tagged"),
                                 (("status", 422), moved, "unknown")):
            with self.subTest(how=how, moved=after is not None):
                self.untag(V)
                self.gh = self.w.github(type(self.gh))
                self.assertEqual(self.outcome("tag", how, self.entry("tag", path="tag"), after), [want])
                self.reset()

    def test_the_publish_table(self):
        self.tagged_tip()
        for how, change, want in ((("status", 403), None, "refused"), (("status", 500), None, "unknown"),
                                  ("lose before", None, "unknown"), ("lose after", None, "published"),
                                  (("status", 422), {"draft": False, "tag_name": "v0.7.1"}, "unknown")):
            with self.subTest(how=how, change=change):
                self.gh = self.w.github(type(self.gh))
                row = self.draft()
                after = (lambda method, path, row=row, change=change: row.update(change) if method == "PATCH" else None) if change else None
                self.assertEqual(self.outcome("publish", how, self.entry("publish", runs=self.both_keyed()), after), [want])
                self.reset()

    def test_the_rerun_table(self):
        for how, bump, want in ((("status", 403), 0, "refused"), (("status", 500), 0, "unknown"),
                                ("lose before", 0, "unknown"), ("lose after", 0, "rerun"), (("status", 409), 2, "unknown")):
            with self.subTest(how=how, bump=bump):
                self.gh = self.w.github(type(self.gh))
                d, rerun = self.failing_pull()
                run = self.gh.fixture[f"repos/{SKILL}/actions/runs/61"]
                after = (lambda method, path, run=run: run.update(run_attempt=run["run_attempt"] + 2)
                         if method == "POST" else None) if bump else None
                self.assertEqual(self.outcome("rerun", how, after=after, d=d, reruns=(rerun,)), [want])
                self.reset()


if __name__ == "__main__":
    unittest.main()
