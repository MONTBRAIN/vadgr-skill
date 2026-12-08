"""The live driver's ledger stand-in and its record of a failed run, over the transport stand-in:
a documents repository with no ledger branch gets the fixture's files under the ids git computes,
one with a ledger branch is read as it is, and a failed fetch still leaves its results."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import e2e_fetch as E
from tests.github_from_git import Clone
from tests.support import discard
from tests.test_verify_fetch import ALL, DOCS, HOSTS, LEDGER, NOW, OPEN, SKILL, VADGR, FetchCase, build

from verify import api
from verify import record as record_module
from verify.fetch import fetch
from verify.record import read
from verify.replay import manifest

FILES = {"hosts/vadgr-test-01/records.jsonl": '{"line": 1}\n{"line": 2}\n', "hosts/vadgr-test-02/records.jsonl": '{"line": 3}\n'}


class NoLedgerCase(FetchCase):
    """A world whose documents have no ledger branch."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.w = build(cls.tmp / "world")
        cls.w["clones"][DOCS].run("update-ref", "-d", "refs/heads/ledger")

    def overlay(self, ledger=FILES, files=None) -> "E.Overlay":
        return E.Overlay(DOCS, files or {}, ledger={p: t.encode() for p, t in ledger.items()} if ledger is not None else None)


class StandInTests(NoLedgerCase):
    def test_a_missing_ledger_is_stood_in_with_the_ids_git_computes(self):
        overlay = self.overlay()
        record = read(self.store, fetch(self.env, self.store, NOW, get=overlay))
        self.assertTrue(overlay.ledger_on)
        commit = record.answer(f"repos/{DOCS}/git/ref/heads/ledger").body["object"]["sha"]
        files = manifest(record, DOCS, commit)
        self.assertEqual({p: f.data.decode() for p, f in files.items()}, FILES)
        self.assertEqual(sum(1 for p in self.gh.asked if "/git/blobs/" in p and p.rpartition("/")[2] in
                             {f.blob for f in files.values()}), 0)
        self.assertIn(f"repos/{DOCS}/git/ref/heads/ledger", self.gh.asked)

        git = Clone(self.tmp / "same")
        git.files = FILES
        made = git.commit(message="unused", parents=[], branch="ledger")
        tree = git.run("rev-parse", f"{made}^{{tree}}")
        self.assertEqual(record.answer(f"repos/{DOCS}/git/commits/{commit}").body["tree"]["sha"], tree)
        env = {**os.environ, "GIT_AUTHOR_NAME": E.STAND_IN_NAME, "GIT_AUTHOR_EMAIL": E.STAND_IN_EMAIL,
               "GIT_AUTHOR_DATE": "@0 +0000", "GIT_COMMITTER_NAME": E.STAND_IN_NAME,
               "GIT_COMMITTER_EMAIL": E.STAND_IN_EMAIL, "GIT_COMMITTER_DATE": "@0 +0000"}
        by_git = subprocess.run(["git", "-C", str(git.path), "commit-tree", tree, "-m", E.STAND_IN_MESSAGE],
                                capture_output=True, text=True, check=True, env=env).stdout.strip()
        self.assertEqual(commit, by_git)

    def test_the_stand_in_answers_its_four_paths_and_no_other(self):
        overlay = self.overlay()
        commit, tree, blobs = overlay.stand_in_ids()
        before = overlay(f"repos/{DOCS}/git/commits/{commit}")
        self.assertNotEqual(before.status, 200)
        self.assertFalse(overlay.ledger_on)
        self.assertEqual(overlay(f"repos/{DOCS}/git/ref/heads/ledger").body["object"]["sha"], commit)
        self.assertTrue(overlay.ledger_on)
        self.assertEqual(overlay(f"repos/{DOCS}/git/commits/{commit}").status, 200)
        self.assertEqual(overlay(f"repos/{DOCS}/git/trees/{tree}?recursive=1").status, 200)
        self.assertEqual(overlay(f"repos/{DOCS}/git/blobs/{blobs[0]}", api.RAW).status, 200)
        asked = list(self.gh.asked)
        for path, accept in ((f"repos/{SKILL}/git/commits/{commit}", api.JSON), (f"repos/{SKILL}/git/trees/{tree}?recursive=1", api.JSON),
                             (f"repos/{DOCS}/git/trees/{tree}", api.JSON), (f"repos/{DOCS}/git/blobs/{blobs[0]}", api.JSON),
                             (f"repos/{SKILL}/git/blobs/{blobs[0]}", api.RAW), (f"repos/{DOCS}/git/ref/heads/ledger2", api.JSON)):
            with self.subTest(path=path):
                self.assertNotEqual(overlay(path, accept).status, 200)
        self.assertEqual(len(self.gh.asked) - len(asked), 6)

    def test_no_ledger_in_the_fixture_leaves_the_404(self):
        overlay = self.overlay(ledger=None)
        self.assertEqual(overlay(f"repos/{DOCS}/git/ref/heads/ledger").status, 404)
        self.assertFalse(overlay.ledger_on)


class RealLedgerTests(FetchCase):
    def test_an_existing_ledger_is_read_as_it_is(self):
        overlay = E.Overlay(DOCS, {}, ledger={p: t.encode() for p, t in FILES.items()})
        record = read(self.store, fetch(self.env, self.store, NOW, get=overlay))
        self.assertFalse(overlay.ledger_on)
        commit = record.answer(f"repos/{DOCS}/git/ref/heads/ledger").body["object"]["sha"]
        self.assertEqual(commit, self.w["clones"][DOCS].tip("ledger"))
        files = manifest(record, DOCS, commit)
        self.assertEqual(set(files), set(self.w["clones"][DOCS].run("ls-tree", "-r", "--name-only", commit).splitlines()))
        read_ = {p: LEDGER[p] for p in ("hosts/vadgr-win-01/records.jsonl", "hosts/old-host-01/records.jsonl")}
        self.assertEqual({p: f.data.decode() for p, f in files.items() if f.data is not None}, read_)


class ResultsTests(NoLedgerCase):
    def run_main(self, fixture: dict) -> tuple[int, dict, str]:
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        with contextlib.redirect_stdout(io.StringIO()):
            code = E.main(evidence, {"docs": DOCS, **fixture}, None)
        text = next(evidence.glob("*/results.json")).read_text(encoding="utf-8")
        return code, json.loads(text), text

    def test_a_failed_run_writes_f1_with_its_reason_count_and_time_and_no_login(self):
        settings = json.loads(self.w["clones"][DOCS].run("show", "refs/heads/control:authority/settings.json"))
        login = DOCS.partition("/")[0]
        code, results, text = self.run_main({"files": {"authority/settings.json": {**settings, "owner": login}}})
        self.assertEqual(code, 1)
        first = results["cells"][0]
        self.assertEqual((first["cell"], first["result"]), ("E2E-F1 a real run's size and growth", "fail"))
        self.assertIn("ledger", first["observed"]["reason"])
        self.assertGreater(first["observed"]["requests"], 5)
        self.assertIsInstance(first["observed"]["seconds"], float)
        self.assertNotIn(login, text)
        self.assertEqual(results["stand_ins"], {"owner_files": ["authority/settings.json"], "ledger": False, "pull_author": False})
        self.assertTrue(results["removed"])

    def test_a_run_over_the_stand_in_marks_it(self):
        self.consider()
        code, results, _ = self.run_main({"ledger": FILES})
        self.assertEqual(results["stand_ins"], {"owner_files": [], "ledger": True, "pull_author": False})
        self.assertEqual([c["result"] for c in results["cells"]], ["pass", "not run", "not run", "pass", "pass"])
        self.assertEqual(code, 1)


def local_clone(world: dict):
    """Clones each repository of the world from its folder, as the driver clones from GitHub."""
    def clone(full: str, dest: Path) -> None:
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(world["clones"][full].path), str(dest)],
                       check=True, capture_output=True)
    return clone


class MeasureTests(FetchCase):
    def run_main(self, fixture: dict | None = None, **options) -> tuple[int, dict, str]:
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        with contextlib.redirect_stdout(io.StringIO()):
            code = E.main(evidence, {"docs": DOCS, **(fixture or {})}, None, **options)
        text = next(evidence.glob("*/results.json")).read_text(encoding="utf-8")
        return code, json.loads(text), text

    def test_a_measuring_run_lifts_the_byte_cap_and_judges_f1_by_the_real_one(self):
        self.consider()
        with mock.patch.object(record_module, "BYTES", 1000), mock.patch.object(E, "BYTES", 1000):
            code, results, _ = self.run_main(measure=True)
            self.assertEqual(record_module.BYTES, 1000)
        first = results["cells"][0]
        self.assertTrue(results["measure"])
        self.assertEqual(first["result"], "fail")
        self.assertGreater(first["observed"]["bytes"], 1000)
        self.assertIn("record_sha256", first["observed"])
        self.assertEqual([c["result"] for c in results["cells"][1:]], ["not run", "not run", "pass", "pass"])

    def test_a_run_that_does_not_measure_says_so_and_stops_at_the_cap(self):
        self.consider()
        with mock.patch.object(record_module, "BYTES", 1000):
            _, results, _ = self.run_main()
        self.assertFalse(results["measure"])
        self.assertIn("Over", results["cells"][0]["observed"]["reason"])

    def test_each_request_is_counted_by_its_row_with_bytes_retries_and_time(self):
        self.consider()
        self.gh.faults[f"repos/{SKILL}"] = [(500, {"message": "x"})]
        code, results, text = self.run_main()
        first, table = results["cells"][0]["observed"], results["rows"]
        self.assertEqual(sum(r["requests"] for r in table.values()), first["requests"])
        self.assertEqual(sum(r["bytes"] for r in table.values()), first["bytes"])
        self.assertEqual(table["7 repository"]["retries"], 1)
        self.assertEqual(sum(r["retries"] for r in table.values()), 1)
        for label in ("1 docs repository", "2 docs tip", "3 control ref", "4 commit", "5 tree of a read commit", "6 blob",
                      "8 tip", "9 ledger ref", "10 open pull requests", "11 a considered pull's commits", "12 code owners",
                      "13 rules", "13 check runs", "14 history", "15 tags", "16 releases", "17 closed pull requests",
                      "18 a merged pull's commits", "19 files", "20 pull requests of a commit", "21 tree of a line commit",
                      "22 runs of a tag", "23 candidate runs", "24 first attempt", "25 all pull requests", "26 reviews"):
            self.assertIn(label, table)
            self.assertIsInstance(table[label]["seconds"], float)
        self.assertNotIn("other", table)
        largest = results["largest"]
        self.assertEqual(len(largest), 10)
        self.assertEqual([size for _, size in largest], sorted((size for _, size in largest), reverse=True))
        self.assertTrue(all(label in table for label, _ in largest))
        self.assertNotIn("repos/", json.dumps(results["rows"]) + json.dumps(largest))

    def test_the_considered_pull_requests_are_counted_per_repository_with_no_number(self):
        self.consider()
        self.consider(DOCS, number=8, head=self.w["docs_tip"], login="VADGR-bot")
        self.consider(DOCS, number=9, head=self.w["docs_tip"])
        self.consider(SKILL, number=10, head=self.w["skill"], login="someone")
        _, results, text = self.run_main()
        self.assertEqual(results["considered"], {"docs": 2, "skill": 0, "vadgr": 1})
        self.assertNotIn('"number"', text)

    def test_the_pull_requests_rows_are_counted_per_considered_pull_request_by_ordinal(self):
        self.consider()
        self.consider(DOCS, number=8, head=self.w["docs_tip"])
        self.consider(DOCS, number=9, head=self.w["docs_tip"])
        _, results, text = self.run_main()
        per = results["per_pull"]
        self.assertEqual(sorted(per), ["docs pull 1", "docs pull 2", "vadgr pull 1"])
        for name, rows in per.items():
            self.assertIn("11 a considered pull's commits", rows, name)
            self.assertEqual(rows["total"]["requests"], sum(r["requests"] for k, r in rows.items() if k != "total"))
        self.assertIn("12 code owners", per["docs pull 1"])
        self.assertNotIn("12 code owners", per["docs pull 2"])
        self.assertIn("6 blob", per["vadgr pull 1"])
        self.assertTrue(set().union(*per.values()) <= {"4 commit", "5 tree of a read commit", "6 blob",
                                                        "11 a considered pull's commits", "12 code owners", "13 rules",
                                                        "13 check runs", "13 closed pull requests of every repository",
                                                        "13 releases of every repository", "13 tags of every repository",
                                                        "total"})
        blobs = sum(rows.get("6 blob", {}).get("bytes", 0) for rows in per.values())
        self.assertLess(blobs, results["rows"]["6 blob"]["bytes"])
        self.assertGreater(blobs, 0)
        self.assertNotIn('"8"', text)

    def test_one_named_pull_request_is_given_the_synthetic_machine_account_and_no_other(self):
        machine = "vadgr-machine-e2e"
        for number in (5, 6, 7):
            self.consider(number=number, login="someone-real")
        self.consider(SKILL, number=6, head=self.w["skill"], login="someone-real")
        self.gh.lists[f"repos/{VADGR}/{ALL}"] = [{"number": 6, "user": {"login": "someone-real"}, "head": {"ref": "x"},
                                                  "created_at": "2026-12-01T00:00:00Z"}]
        overlay = E.Overlay(DOCS, {"hosts.json": json.dumps({**HOSTS, "machine_account": machine}).encode()},
                            pull={"repo": VADGR, "number": 6})
        record = read(self.store, fetch(self.env, self.store, NOW, get=overlay))
        self.assertTrue(overlay.pull_author)
        asked = set(self.gh.asked)
        self.assertIn(f"repos/{VADGR}/pulls/6/commits?per_page=100&page=1", asked)
        for full, number in ((VADGR, 5), (VADGR, 7), (SKILL, 6)):
            self.assertNotIn(f"repos/{full}/pulls/{number}/commits?per_page=100&page=1", asked)
        logins = {r["number"]: r["user"]["login"] for r in record.answer(f"repos/{VADGR}/{OPEN}per_page=100&page=1").body}
        self.assertEqual(logins, {5: "someone-real", 6: machine, 7: "someone-real"})
        self.assertEqual(record.answer(f"repos/{SKILL}/{OPEN}per_page=100&page=1").body[0]["user"]["login"], "someone-real")
        self.assertEqual(record.answer(f"repos/{VADGR}/{ALL}per_page=100&page=1").body[0]["user"]["login"], "someone-real")

    def test_the_results_mark_the_rewritten_author(self):
        self.consider(login="someone-real")
        machine = json.dumps({**HOSTS, "machine_account": "vadgr-machine-e2e"})
        _, results, text = self.run_main({"files": {"hosts.json": machine}, "pull": {"repo": VADGR, "number": 5}})
        self.assertTrue(results["stand_ins"]["pull_author"])
        self.assertEqual(results["cells"][0]["result"], "pass")
        self.consider(number=8)
        _, results, _ = self.run_main()
        self.assertFalse(results["stand_ins"]["pull_author"])

    def test_a_built_home_runs_f2_and_f4_and_is_removed_with_the_store(self):
        self.consider()
        made = []

        def clone(full, dest):
            made.append(Path(dest))
            local_clone(self.w)(full, dest)
        code, results, text = self.run_main(build_home=True, clone=clone, host_api=api)
        self.assertEqual(sorted(p.name for p in made), ["docs", "skill", "vadgr"])
        self.assertTrue(all(not p.exists() for p in made))
        cells = {c["cell"][:6]: c for c in results["cells"]}
        self.assertEqual({k: c["result"] for k, c in cells.items()},
                         {"E2E-F1": "pass", "E2E-F2": "pass", "E2E-F3": "pass", "E2E-F4": "pass", "E2E-F5": "pass"})
        self.assertGreater(cells["E2E-F4"]["observed"]["plain"], 3)
        self.assertEqual(cells["E2E-F4"]["observed"]["differ"], {"plain": 0, "overlaid": 0})
        self.assertTrue(results["removed"])
        self.assertEqual(code, 0)


class Extra(E.Overlay):
    """An overlay that also slips one entry the fixture never named into the control tree."""

    def __call__(self, path, accept=api.JSON, most=api.MOST):
        answer = super().__call__(path, accept, most)
        if self.control_tree and path == f"repos/{self.docs}/git/trees/{self.control_tree}?recursive=1":
            sha = E.git_blob(b"slipped in\n")
            answer = api.Answer(200, {**answer.body, "tree": answer.body["tree"] + [
                {"path": "zz-extra.txt", "mode": "100644", "type": "blob", "sha": sha, "size": 11}]}, answer.said)
        return answer


class TreeCompareTests(FetchCase):
    FILES = {"hosts.json": json.dumps(HOSTS, indent=2).encode(),          # the world's map, other bytes
             "authority/new.json": b'{"added": true}\n'}

    def compared(self, overlay) -> dict:
        self.consider()
        record = read(self.store, fetch(self.env, self.store, NOW, get=overlay))
        home = Path(tempfile.mkdtemp())
        self.addCleanup(discard, home)
        for full in (DOCS, SKILL, VADGR):
            local_clone(self.w)(full, home / "repos" / full.rpartition("/")[2])
        return E.compare_trees(record, home, overlay)

    def test_an_overlaid_tree_equals_git_with_the_overlay_entries_replaced_or_added(self):
        got = self.compared(E.Overlay(DOCS, self.FILES))
        self.assertEqual((got["overlaid"], got["overlaid_paths"], got["differ"]), (1, 2, {"plain": 0, "overlaid": 0}))
        self.assertGreater(got["plain"], 2)

    def test_one_difference_outside_the_overlay_still_fails(self):
        got = self.compared(Extra(DOCS, self.FILES))
        self.assertEqual(got["overlaid"], 1)
        self.assertEqual(got["differ"], {"plain": 0, "overlaid": 1})

    def test_with_no_overlay_every_tree_is_compared_plainly(self):
        got = self.compared(E.Overlay(DOCS, {}))
        self.assertEqual((got["overlaid"], got["overlaid_paths"], got["differ"]), (0, 0, {"plain": 0, "overlaid": 0}))


class PaceTests(unittest.TestCase):
    def github(self, left: int, reset: float):
        """A token's budget that each request spends and a sleep past the reset refills."""
        state = {"left": left, "reset": reset, "now": reset - 600.0, "waits": []}

        def sleep(seconds):
            state["waits"].append(seconds)
            state["now"] += seconds
            if state["now"] >= state["reset"]:
                state["left"], state["reset"] = 5000, state["reset"] + 3600
        return state, (lambda: (state["left"], state["reset"])), sleep, (lambda: state["now"])

    def test_the_budget_never_crosses_zero_and_the_wait_lasts_until_the_reset(self):
        state, budget, sleep, clock = self.github(150, 1000.0)
        pacer = E.Pacer(budget, sleep=sleep, clock=clock)
        lowest = state["left"]
        for _ in range(60):
            pacer.before()
            state["left"] -= 1
            lowest = min(lowest, state["left"])
        self.assertEqual(state["waits"], [605.0])
        self.assertEqual((pacer.pauses, pacer.made), (1, 60))
        self.assertGreaterEqual(lowest, 99)

    def test_a_budget_above_the_floor_never_waits_and_is_read_again_now_and_then(self):
        state, budget, sleep, clock = self.github(5000, 1000.0)
        reads = []
        pacer = E.Pacer(lambda: reads.append(1) or budget(), sleep=sleep, clock=clock)
        for _ in range(600):
            pacer.before()
            state["left"] -= 1
        self.assertEqual((state["waits"], pacer.pauses), ([], 0))
        self.assertEqual(len(reads), 3)

    def test_no_budget_reader_never_waits(self):
        pacer = E.Pacer()
        for _ in range(10):
            pacer.before()
        self.assertEqual((pacer.made, pacer.pauses, pacer.paused), (10, 0, 0.0))


class PausedRunTests(FetchCase):
    def test_the_pauses_are_timed_apart_from_every_time_figure(self):
        self.consider()
        pacer = E.Pacer(None, margin=0.3)
        pacer.budget = lambda: (120 - pacer.made, time.time()) if pacer.pauses == 0 else (5000, time.time() + 3600)
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        with contextlib.redirect_stdout(io.StringIO()):
            E.main(evidence, {"docs": DOCS}, None, pacer=pacer)
        results = json.loads(next(evidence.glob("*/results.json")).read_text(encoding="utf-8"))
        first = results["cells"][0]["observed"]
        self.assertEqual(results["pauses"]["count"], 1)
        self.assertGreaterEqual(results["pauses"]["seconds"], 0.2)
        self.assertGreaterEqual(first["seconds_with_pauses"] - first["seconds"], 0.2)
        self.assertLessEqual(sum(r["seconds"] for r in results["rows"].values()), first["seconds"] + 0.1)
        self.assertGreater(pacer.made, first["requests"])


if __name__ == "__main__":
    unittest.main()
