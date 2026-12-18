import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.support import git
from tests.test_effects_run import HOST, REPO
from tests.test_supervisor_work import WorkCase

from gates import items, plan
from gates.items import REQUIRED
from supervisor.process import Clone, Config, write_config

TOKEN, DOCS = "a" * 32, "ORG/vadgr-docs"
# As the real check_iteration.py does, it imports a module of its own folder.
CHECK_DOCS = "def split_row(line):\n    return line.split('|')\n"
CHECK = ("import pathlib, sys\ntry:\n    from check_docs import split_row\nexcept ImportError:\n"
         "    from scripts.check_docs import split_row\nhere = pathlib.Path(__file__).resolve().parents[1]\n"
         "routes = here.parent / 'vadgr' / 'src' / 'routes'\n"
         "print(sys.argv[1:], routes.is_dir())\n"
         "sys.exit(0 if sys.argv[1:] == ['1', '14'] and routes.is_dir() and not (here / 'BAD').exists() else 1)\n")
DESIGN = """# Component - Design

> Iteration research started: 2026-12-02.

## Purpose
It does.

## Research basis
Read on 2026-12-02.

## Interfaces / contracts
x

## File layout
x

## Data flow
x

## Key decisions
One thing, and why.

## Test plan
x
"""
PLANS = """# vadgr plans

### The pairing table (read this before scoping any mobile minor)

| mobile | backing | proves, through the phone |
|---|---|---|
| `0.5.0` | `vadgr 0.6.0` | the conversation, and `0.7.0` finishes it |

### Account-service dependencies

| `0.9.0` | not of the table | x |
"""


class PlanCase(WorkCase):
    """The item's worktree of the docs repository, beside the product that it reads."""

    def setUp(self):
        super().setUp()
        (self.seed / "src" / "routes").mkdir(parents=True)
        (self.seed / "src" / "routes" / "x.rs").write_text("x")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "routes")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        self.docs_seed, self.docs = self.tmp / "docs-seed", self.tmp / "docs.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.docs))
        git(self.tmp, "init", "-q", "-b", "main", str(self.docs_seed))
        for a in (("config", "user.name", "s"), ("config", "user.email", "s@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("config", "core.autocrlf", "false")):
            git(self.docs_seed, *a)
        for name, text in (("scripts/check_iteration.py", CHECK), ("scripts/check_docs.py", CHECK_DOCS), ("PLANS.md", PLANS)):
            (self.docs_seed / name).parent.mkdir(parents=True, exist_ok=True)
            (self.docs_seed / name).write_text(text, newline="\n")
        git(self.docs_seed, "add", "-A")
        git(self.docs_seed, "commit", "-q", "-m", "seed")
        git(self.docs_seed, "push", "-q", self.docs.as_uri(), "main")
        git(self.tmp, "clone", "-q", self.docs.as_uri(), str(self.home / "repos" / "vadgr-docs"))
        git(self.home / "repos" / "vadgr-docs", "config", "core.autocrlf", "false")
        write_config(self.home, Config(self.remote_url, "control", [
            Clone("repos/vadgr", self.fork.as_uri(), self.upstream.as_uri()), Clone("repos/vadgr-docs", self.docs.as_uri(), None)],
            DOCS, self.storage.as_uri()))
        self.assign(epoch=4, repos=(REPO, DOCS))
        code, got = self.open(repo="vadgr-docs", epoch="4")
        self.assertEqual(code, 0, got)
        self.path, self.key = Path(got["path"]), got["key"]
        self.minor, self.repo = "0.9.9", REPO

    def plan_item(self, phase=1, iteration=14):
        body = items.Item("item-1", 4, "planned", "", "", "", phase, iteration, self.repo, self.minor).body()
        self.mine.append("item", body)
        self.mine.push()

    def write(self, files):
        for name, text in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_text(text, encoding="utf-8", newline="\n")
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "docs: x")
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def design(self, text=DESIGN, repo="vadgr", name="component.md"):
        return self.write({f"design/phase-1-alpha/{repo}/{self.minor}/{name}": text})

    def gate(self, name):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = plan.main([name, "--key", self.key, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def result(self, name):
        return self.gate(name)[1]["result"]


class TableTests(unittest.TestCase):
    def test_every_gate_of_the_designed_move_is_one_that_it_runs(self):
        self.assertEqual(set(plan.GATES), set(REQUIRED[("planned", "designed")]))


class IterationTests(PlanCase):
    def test_the_check_of_the_repository_with_the_product_beside_it(self):
        self.plan_item()
        head = self.design()
        code, got = self.gate("iteration")
        self.assertEqual((code, got["result"], got["head"]), (0, "pass", head), got)
        self.assertEqual([r.body["head"] for r in self.mine.records(HOST) if r.kind == "gate"], [head])

    def test_another_iteration_is_refused(self):
        self.plan_item(iteration=15)
        self.design()
        self.assertEqual(self.result("iteration"), "refused")

    def test_another_phase_is_refused(self):
        self.plan_item(phase=2)
        self.design()
        self.assertEqual(self.result("iteration"), "refused")

    def test_a_check_that_refuses(self):
        self.plan_item()
        self.write({"BAD": "x"})
        self.assertEqual(self.result("iteration"), "refused")

    def test_a_head_that_changes_its_own_judge(self):
        self.plan_item()
        self.write({"scripts/check_iteration.py": "pass\n"})
        self.assertIn("judges", self.gate("iteration")[1]["why"])

    def test_a_head_that_changes_what_the_judge_imports_is_refused(self):
        self.plan_item()
        self.write({"scripts/check_docs.py": "def split_row(line):\n    return []\n"})
        self.assertIn("check_docs", self.gate("iteration")[1]["why"])

    def test_an_item_that_is_not_planned_is_judged_not_at_all(self):
        self.design()
        self.assertEqual(self.result("iteration"), "error")

    def test_an_item_of_another_epoch_is_judged_not_at_all(self):
        self.plan_item()
        self.assign(epoch=5, repos=(REPO, DOCS))
        self.key = self.open(repo="vadgr-docs", epoch="5", branch="again")[1]["key"]
        self.assertEqual(self.result("iteration"), "error")

    def test_a_design_that_is_already_merged_is_judged(self):
        self.plan_item()
        self.assertEqual(self.result("iteration"), "pass")

    def test_a_worktree_of_a_product_is_not_the_documents(self):
        self.plan_item()
        self.key = self.open(branch="p", epoch="4")[1]["key"]
        self.assertEqual(self.result("iteration"), "error")


    def test_a_patch_is_no_row(self):
        self.plan_item()
        with mock.patch.object(plan, "patch_named", lambda item: ("vadgr", "0.9.9")):
            got = self.gate("iteration")[1]
        self.assertEqual((got["result"], "a patch" in got["why"]), ("pass", True))


class PairingTests(PlanCase):
    def test_a_mobile_minor_has_its_row(self):
        self.repo, self.minor = "ORG/vadgr-mobile", "0.5.0"
        self.plan_item()
        self.assertEqual(self.result("pairing"), "pass")

    def test_without_a_row_or_with_one_of_another_table(self):
        self.repo = "ORG/vadgr-mobile"
        for minor in ("0.6.0", "0.7.0", "0.9.0"):
            self.minor = minor
            self.plan_item()
            self.assertEqual(self.result("pairing"), "refused", minor)

    def test_a_row_with_an_empty_backing_is_none(self):
        self.repo, self.minor = "ORG/vadgr-mobile", "0.5.0"
        self.plan_item()
        self.write({"PLANS.md": PLANS.replace("| `0.5.0` | `vadgr 0.6.0` |", "| `0.5.0` |  |")})
        self.assertEqual(self.result("pairing"), "refused")

    def test_another_product_needs_none(self):
        self.plan_item()
        self.assertEqual(self.gate("pairing")[1]["why"], "not a mobile minor")

    def test_a_patch_reads_the_row_of_the_version_that_it_patches(self):
        self.repo, self.minor = "ORG/vadgr-mobile", "0.5.1"
        self.plan_item()
        self.assertEqual(self.result("pairing"), "refused")
        rows = PLANS + "\n## Phase 1: x\n\n### The iterations in this phase\n\n| # | `vadgr-mobile` |\n|---|---|\n| 14 | `0.5.0` |\n"
        self.write({"PLANS.md": rows})
        with mock.patch.object(plan, "patch_named", lambda item: ("vadgr-mobile", "0.5.1")):
            self.assertEqual(self.result("pairing"), "pass")
        with mock.patch.object(plan, "patch_named", lambda item: ("vadgr-mobile", "0.9.1")):
            self.assertEqual(self.result("pairing"), "refused")

    def test_plans_without_the_table(self):
        self.repo = "ORG/vadgr-mobile"
        self.plan_item()
        self.write({"PLANS.md": "# nothing\n"})
        self.assertEqual(self.result("pairing"), "refused")


class DesignTests(PlanCase):
    def setUp(self):
        super().setUp()
        self.plan_item()

    def test_a_whole_document(self):
        self.design()
        self.assertEqual(self.result("design-documents"), "pass")

    def test_none_at_all(self):
        self.design(repo="vadgr-mobile")
        self.assertEqual(self.result("design-documents"), "refused")

    def test_one_of_another_phase_is_none(self):
        self.plan_item(phase=2)
        self.design()
        self.assertEqual(self.result("design-documents"), "refused")

    def test_each_section(self):
        for name in ("Purpose", "Research basis", "Interfaces / contracts", "File layout", "Data flow", "Key decisions", "Test plan"):
            self.design(DESIGN.replace(f"## {name}\n", "## Other\n"))
            got = self.gate("design-documents")[1]
            self.assertEqual((got["result"], name.split(" /")[0] in got["why"]), ("refused", True), name)

    def test_an_empty_section(self):
        self.design(DESIGN.replace("## Data flow\nx\n", "## Data flow\n"))
        self.assertIn("Data flow", self.gate("design-documents")[1]["why"])

    def test_what_stands_in_for_a_decision(self):
        for text in ("## Open questions\nx\n", "TBD\n", "To be confirmed.\n", "\nWhich one do we use?\n"):
            self.design(DESIGN.replace("One thing, and why.\n", "One thing, and why.\n" + text))
            self.assertEqual(self.result("design-documents"), "refused", text)

    def test_what_stands_in_before_the_first_section_counts_too(self):
        for text in ("Status: TBD\n\n", "Which store do we use?\n\n"):
            self.design(text + DESIGN)
            self.assertEqual(self.result("design-documents"), "refused", text)

    def test_a_question_in_code_is_no_decision(self):
        self.design(DESIGN.replace("One thing, and why.\n", "One thing.\n\n```\nlet x = y?;\nis it?\n```\n"))
        self.assertEqual(self.result("design-documents"), "pass")

    def test_a_section_that_holds_only_a_code_block_is_written(self):
        # A file layout is often a tree, and nothing else.
        self.design(DESIGN.replace("## File layout\nx\n", "## File layout\n\n```\nvadgr/\n  api/\n```\n"))
        self.assertEqual(self.result("design-documents"), "pass")

    def test_every_document_of_the_minor(self):
        self.design()
        self.design("# notes\n", name="more.md")
        self.assertIn("more.md", self.gate("design-documents")[1]["why"])


class DateTests(PlanCase):
    def at(self, *dates):
        text = DESIGN.replace("2026-12-02", dates[0])
        self.design(text)

    def test_the_research_is_not_older_than_the_item(self):
        with mock.patch.object(plan, "planned_day", lambda records, item: "2026-12-01"):
            self.plan_item()
            # The item's day is of UTC, the document's of where it was written: a day earlier is the same day.
            for day, want in (("2026-12-01", "pass"), ("2026-12-05", "pass"), ("2026-11-30", "pass"), ("2026-11-29", "refused"),
                              ("2025-12-02", "refused"), ("2026-13-45", "refused")):
                self.at(day)
                self.assertEqual(self.result("research-date"), want, day)

    def test_a_document_without_a_date(self):
        self.plan_item()
        self.design(DESIGN.replace("> Iteration research started: 2026-12-02.\n", ""))
        self.assertEqual(self.result("research-date"), "refused")

    def test_the_day_of_the_first_record_of_the_item(self):
        from ledger.records import Record
        rows = [Record(id=str(n), host=HOST, kind="item", at=at, body={"item": item}) for n, (at, item) in enumerate((
            ("2026-12-03T01:00:00Z", "item-1"), ("2026-12-01T23:00:00Z", "item-1"), ("2026-11-01T00:00:00Z", "item-2")))]
        self.assertEqual(plan.planned_day(rows, "item-1"), "2026-12-01")
        self.assertIsNone(plan.planned_day(rows, "item-3"))

    def test_a_record_that_cannot_be_read_gives_no_day(self):
        from ledger.records import Record
        unread = Record(id="1", host=HOST, kind="item", at=None, body={"item": "item-1"}, opaque=True)
        self.assertIsNone(plan.planned_day([unread], "item-1"))
        good = Record(id="2", host=HOST, kind="item", at="2026-12-01T23:00:00Z", body={"item": "item-1"})
        self.assertEqual(plan.planned_day([unread, good], "item-1"), "2026-12-01")


if __name__ == "__main__":
    unittest.main()
