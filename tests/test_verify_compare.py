"""What a pull request's head loses of its base, and who decides each finding."""

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_verify_parts import BOOK as PARTS

from verify.cells import blob
from verify.closure import File
from verify.compare import compare, lines, main

PIN = f"{sys.version_info[0]}.{sys.version_info[1]}"
CI = ".github/workflows/ci.yml"
REL = ".github/workflows/release.yml"
OLD = ".github/workflows/old.yml"
BOOK = "E2E/1.0.0/e2e.md"

CI_TEXT = """on: push
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: echo test
  lint:
    runs-on: ubuntu-24.04
    needs: test
    steps:
      - run: echo lint
"""
REL_TEXT = """on: workflow_dispatch
permissions:
  contents: write
jobs:
  b:
    runs-on: ubuntu-24.04
    steps:
""" + "      - uses: actions/setup-python@" + "a" * 40 + "\n" + """        with:
          python-version: '{pin}'
      - run: python verify/a.py
"""
RUNBOOK = """# Runbook

| id | action | Expected | WSL |
|---|---|---|---|
| A1 | run it | it prints ok. | pass |
| A2 | stop it | it stops. | pass |
"""
AGENTS = "# Rules\n\none\ntwo\n\nthree\n"
REL_TEXT = REL_TEXT.replace("{pin}", PIN)
TREE = {CI: CI_TEXT, REL: REL_TEXT, "verify/a.py": "from verify import b\n", "verify/b.py": "", "verify/__init__.py": "", ".github/CODEOWNERS": "* @owner\n",
        "AGENTS.md": AGENTS, BOOK: RUNBOOK, "README.md": "hello\n"}

PLAN = """# Plan

## Where each repo is now

| Status | `r` |
|---|---|
| Released | `1.0.0` |
| Phase | 1 |

## Phase 0: First

### The iterations in this phase

| # | iteration | `r` | how it ends |
|---|---|---|---|
| 1 | a | `1.0.0` | x |

# Part 2: the rulings

R1 first.
R2 second.

# Part 3: more

free text
"""
PROGRESS = "# Progress\n\n| repo | released | what |\n|---|---|---|\n| r | `1.0.0` | x |\n"
DOCS = {"PLANS.md": PLAN, "PROGRESS.md": PROGRESS, ".github/CODEOWNERS": "* @owner\n", "AGENTS.md": AGENTS}


def constants(**more):
    out = {"expression_allow": [], "action_allow": {"actions/setup-python": "a" * 40}, "set_two_environments": [],
           "set_one_workflows": {"r": [REL]}, "python": PIN, "set_one_code": {"r": ["verify/"]},
           "repositories": {"r": "o/r", "docs": "o/docs"}, "gate_repository": "r",
           "policy_documents": {"r": ["AGENTS.md"], "docs": ["AGENTS.md"]},
           "decision_register": {"repo": "docs", "path": "PLANS.md", "heading": "# Part 2: the rulings"},
           "plan": {"repo": "docs", "plans": "PLANS.md", "progress": "PROGRESS.md"},
           "workflow_migration": {"r": []}}
    out.update(more)
    return out


class FakeFacts:
    def __init__(self, required=(), ran=(), released=None, newest=None, merged=()):
        self._required, self._ran = list(required), set(ran)
        self._released, self._newest, self._merged = released or {}, newest or {}, set(merged)

    def required(self, repo, branch):
        return self._required

    def ran(self, repo, sha):
        return self._ran

    def released(self, repo, version):
        return version in self._released.get(repo, ())

    def newest(self, repo):
        return self._newest.get(repo)

    def merged(self, full, number):
        return (full, number) in self._merged


def files(spec: dict) -> dict:
    return {p: v if isinstance(v, File) else file_of("100644", v.encode("utf-8") if isinstance(v, str) else v)
            for p, v in spec.items()}


def file_of(mode: str, data: bytes) -> File:
    return File(mode, data, blob(data))


def changed(tree: dict, **edits) -> dict:
    out = dict(tree)
    for path, value in edits.items():
        if value is None:
            out.pop(path, None)
        else:
            out[path] = value
    return out


def at(path):
    """Keyword-free edits: a mapping from path to new text, None to delete."""
    return path


def run(head_edits=None, base=None, repo="r", facts=None, consts=None, errors=None):
    base = dict(base or TREE)
    head = dict(base)
    for path, value in (head_edits or {}).items():
        if value is None:
            head.pop(path, None)
        else:
            head[path] = value
    return compare(repo, files(base), files(head), facts or FakeFacts(), "main", "abc", consts or constants(),
                   "owner", errors)


def kinds(result):
    return {k: getattr(result, k) for k in ("lost", "refused", "owner", "waived") if getattr(result, k)}


class BaselineTests(unittest.TestCase):
    def test_a_tree_against_itself_finds_nothing(self):
        self.assertEqual(kinds(run()), {})
        self.assertEqual(kinds(run(base=DOCS, repo="docs", facts=FakeFacts(released={"r": {"1.0.0"}}))), {})


class WorkflowLossTests(unittest.TestCase):
    def lost(self, text):
        return [x for x in run({CI: text}).lost if x[0] == "workflow"]

    def test_each_weakening_is_lost(self):
        cases = {
            "a job removed": CI_TEXT.replace("  lint:\n    runs-on: ubuntu-24.04\n    needs: test\n    steps:\n      - run: echo lint\n", ""),
            "a step removed": CI_TEXT.replace("      - run: echo lint\n", "      - run: echo other\n"),
            "a needs removed": CI_TEXT.replace("    needs: test\n", ""),
            "continue on error": CI_TEXT.replace("    needs: test\n", "    needs: test\n    continue-on-error: true\n"),
            "a condition": CI_TEXT.replace("    needs: test\n", "    needs: test\n    if: false\n"),
            "a filter widened": CI_TEXT.replace("on: push\n", "on:\n  push:\n    branches: ['*']\n"),
            "unreadable": CI_TEXT + "  bad: [\n",
        }
        for name, text in cases.items():
            self.assertTrue(self.lost(text), name)
        self.assertTrue([x for x in run({CI: None}).lost if x[0] == "workflow"])

    def test_additions_lose_nothing(self):
        more = CI_TEXT + "  docs:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo docs\n"
        self.assertEqual(self.lost(more), [])
        self.assertEqual([x for x in run({".github/workflows/new.yml": CI_TEXT}).lost if x[0] == "workflow"], [])

    def test_a_workflow_named_in_capitals_is_read_as_one(self):
        # Whether GitHub runs it is not known, so it keeps the rules of one that does run.
        wide = CI_TEXT.replace("  contents: read\n", "  contents: write\n")
        self.assertNotEqual(wide, CI_TEXT)
        for name in ("new.yml", "NEW.YML", "new.Yaml"):
            path = f".github/workflows/{name}"
            self.assertTrue([why for at, why in run({path: wide}).refused if at == path], name)

    def test_a_differing_workflow_whose_base_the_subset_refuses_is_the_owners(self):
        base = changed(TREE, **{CI: CI_TEXT + "  bad: [\n"})
        got = run({CI: CI_TEXT}, base=base)
        self.assertIn([CI, "base: line 14: a flow sequence must close on its line"], got.owner)

    def test_a_job_removed_from_a_base_file_that_a_rule_refuses_is_lost(self):
        wide = CI_TEXT.replace("  contents: read\n", "  contents: write\n")
        base = changed(TREE, **{CI: wide})
        got = run({CI: wide.replace("    needs: test\n", "")}, base=base)
        self.assertTrue([x for x in got.lost if x[0] == "workflow"])


class RefusalCountTests(unittest.TestCase):
    BAD = CI_TEXT.replace("permissions:\n  contents: read\n", "")

    def test_a_refused_file_that_differs_counts(self):
        self.assertTrue(any(r[0] == CI for r in run({CI: self.BAD}).refused))

    def test_an_untouched_refused_file_waits_while_an_entry_is_unspent(self):
        base = changed(TREE, **{OLD: self.BAD})
        unspent = constants(workflow_migration={"r": [OLD]})
        got = run({"README.md": "changed\n"}, base=base, consts=unspent)
        self.assertTrue(any(w[0] == OLD for w in got.waived))
        self.assertFalse(any(r[0] == OLD for r in got.refused))
        spent = constants(workflow_migration={"r": [".github/workflows/gone.yml"]})
        got = run({"README.md": "changed\n"}, base=base, consts=spent)
        self.assertTrue(any(r[0] == OLD for r in got.refused))
        self.assertTrue(any(r[0] == OLD for r in run({OLD: self.BAD + "\n"}, base=base, consts=unspent).refused))
        other = constants(workflow_migration={"r": [], "x": [OLD]})
        self.assertTrue(any(r[0] == OLD for r in run({"README.md": "x\n"}, base=base, consts=other).refused))


class RequiredTests(unittest.TestCase):
    def test_a_required_context_kept_by_any_run_and_lost_with_none(self):
        need = [("suite", 15368), ("scan", None)]
        kept = FakeFacts(required=need, ran={("suite", 15368), ("scan", 9)})
        self.assertEqual([x for x in run(facts=kept).lost if x[0] == "required"], [])
        none = FakeFacts(required=need, ran={("suite", 1)})
        self.assertEqual(sorted(x for x in run(facts=none).lost if x[0] == "required"),
                         [["required", "scan", None], ["required", "suite", 15368]])

    def test_no_rule_gives_no_identifier(self):
        self.assertEqual([x for x in run(facts=FakeFacts(required=[], ran=set())).lost if x[0] == "required"], [])


class SetOneTests(unittest.TestCase):
    def owners(self, edits, base=None):
        return [o for o in run(edits, base=base).owner if o[1] == "changes a set one path"]

    def test_each_set_one_path_that_differs_is_the_owners(self):
        self.assertEqual(self.owners({"verify/b.py": "x = 1\n"}), [["verify/b.py", "changes a set one path"]])
        self.assertEqual(self.owners({REL: REL_TEXT + "\n"}), [[REL, "changes a set one path"]])
        self.assertEqual(self.owners({".github/CODEOWNERS": "* @owner\n# more\n"}), [[".github/CODEOWNERS", "changes a set one path"]])
        self.assertEqual(self.owners({"verify/b.py": file_of("100755", b"")}), [["verify/b.py", "changes a set one path"]])
        self.assertEqual(self.owners({"verify/c.py": "", "verify/a.py": "from verify import b, c\n"}),
                         [["verify/a.py", "changes a set one path"], ["verify/c.py", "changes a set one path"]])

    def test_a_path_of_the_base_closure_only_is_the_owners(self):
        got = self.owners({"verify/a.py": "from verify import __init__\n", "verify/b.py": None})
        self.assertIn(["verify/b.py", "changes a set one path"], got)

    def test_a_set_two_path_and_an_unchanged_one_print_nothing(self):
        self.assertEqual(self.owners({"README.md": "x\n"}), [])
        self.assertEqual(self.owners({}), [])

    def test_a_refusal_of_the_base_is_the_owners_and_one_of_the_head_the_changes(self):
        base = changed(TREE, **{"verify/a.py": "from verify import b\nimport subprocess\nsubprocess.run(['x', 'y'])\n"})
        got = run({"README.md": "x\n"}, base=base)
        self.assertTrue(any(o[0] == "verify/a.py" and o[1].startswith("base: ") for o in got.owner))
        self.assertFalse(any(r[0] == "verify/a.py" for r in got.refused))
        got = run({"verify/a.py": "from verify import b\nimport subprocess\nsubprocess.run(['x', 'y'])\n"})
        self.assertTrue(any(r[0] == "verify/a.py" for r in got.refused))
        self.assertIn(["verify/a.py", "changes a set one path"], got.owner)


class RunbookTests(unittest.TestCase):
    def lost(self, edits, base=None):
        return run(edits, base=base).lost

    def test_each_loss_of_a_runbook(self):
        self.assertIn(["cell", BOOK, "A2", 1], self.lost({BOOK: RUNBOOK.replace("| A2 | stop it | it stops. | pass |\n", "")}))
        self.assertIn(["cell", BOOK, "A1", 1, "expected"], self.lost({BOOK: RUNBOOK.replace("it prints ok.", "it prints.")}))
        self.assertIn(["cell", BOOK, "A1", 1], self.lost({BOOK: None}))
        self.assertIn(["cell", BOOK, "A1", 1], self.lost({BOOK: None, "E2E/1.0.1/e2e.md": RUNBOOK}))

    def test_a_new_runbook_and_a_new_cell_lose_nothing(self):
        self.assertEqual(self.lost({"E2E/2.0.0/e2e.md": RUNBOOK}), [])
        self.assertEqual(self.lost({BOOK: RUNBOOK + "| A3 | more | it more. | pass |\n"}), [])

    def test_a_touched_runbook_must_read_in_full(self):
        got = run({BOOK: RUNBOOK + "\nExpected: a stray paragraph.\n"})
        self.assertTrue(any(r[0] == BOOK for r in got.refused))
        self.assertEqual(run({"README.md": "x\n"}).refused, [])
        loose = changed(TREE, **{BOOK: RUNBOOK + "\nExpected: a stray paragraph.\n"})
        self.assertEqual(run({"README.md": "x\n"}, base=loose).refused, [])

    def test_an_unreadable_runbook(self):
        got = run({BOOK: RUNBOOK + "```\n"})
        self.assertIn([BOOK, "a code fence does not close"], got.refused)
        self.assertIn(["cell", BOOK, "A1", 1], got.lost)
        got = run({BOOK: RUNBOOK}, base=changed(TREE, **{BOOK: RUNBOOK + "```\n"}))
        self.assertIn([BOOK, "base: a code fence does not close"], got.owner)

    def test_a_cell_of_the_gates_that_is_there_twice_is_refused(self):
        old = PARTS[PARTS.index("| # | Pre"):PARTS.index("Measured:")]
        head = PARTS.replace("it is there", "anything at all").replace("## Part A: the install", old + "## Part A: the install")
        got = run({BOOK: head}, base=changed(TREE, **{BOOK: PARTS}))
        self.assertIn([BOOK, "cell A1 is there 2 times, and was there 1"], got.refused)

    def test_the_repair_of_a_runbook_that_the_gates_could_not_read_is_the_owners(self):
        """What its cells owed before is not known, so the change could take any of it away."""
        broken = PARTS + "\n| a | b |\nno table\n"
        of = lambda got: [why for path, why in got.owner if path == BOOK]
        got = of(run({BOOK: PARTS}, base=changed(TREE, **{BOOK: broken})))
        self.assertEqual((len(got), got[0].startswith("base: ")), (1, True), got)
        self.assertEqual(of(run({BOOK: broken + "more\n"}, base=changed(TREE, **{BOOK: broken}))), [])
        self.assertEqual(of(run({BOOK: PARTS + "more\n"}, base=changed(TREE, **{BOOK: PARTS}))), [])
        self.assertEqual(of(run({BOOK: PARTS}, base={path: text for path, text in TREE.items() if path != BOOK})), [])

    def test_a_path_that_is_no_runbook_is_not_read(self):
        self.assertEqual(self.lost({"E2E/notes.md": "x", "E2E/1.0/e2e.md": RUNBOOK}), [])


class LinesTests(unittest.TestCase):
    def test_lines_added_lose_nothing_and_a_change_loses_the_first_line_not_kept(self):
        self.assertEqual(run({"AGENTS.md": "<!--\n" + AGENTS + "-->\nmore\n"}).lost, [])
        self.assertEqual(run({"AGENTS.md": AGENTS.replace("two", "TWO")}).lost, [["line", "AGENTS.md", 4, "two"]])
        self.assertEqual(run({"AGENTS.md": AGENTS.replace("two\n\n", "two\n")}).lost, [["line", "AGENTS.md", 5, ""]])
        self.assertEqual(run({"AGENTS.md": None}).lost, [["line", "AGENTS.md", 1, "# Rules"]])
        self.assertEqual(run({"AGENTS.md": AGENTS.replace("\n", "\r\n")}).lost, [])
        self.assertEqual(run({"AGENTS.md": AGENTS.rstrip("\n")}).lost, [])

    def test_a_document_that_is_not_utf8(self):
        got = run({"AGENTS.md": b"\xff"})
        self.assertTrue(any(r[0] == "AGENTS.md" for r in got.refused))
        self.assertEqual(got.lost, [["line", "AGENTS.md", 1, "# Rules"]])
        got = run({"AGENTS.md": AGENTS}, base=changed(TREE, **{"AGENTS.md": b"\xff"}))
        self.assertTrue(any(o[0] == "AGENTS.md" and o[1].startswith("base: ") for o in got.owner))

    def test_the_decision_register_part(self):
        facts = FakeFacts(released={"r": {"1.0.0"}})
        docs = dict(base=DOCS, repo="docs", facts=facts)
        self.assertEqual(run({"PLANS.md": PLAN.replace("free text", "other text")}, **docs).lost, [])
        self.assertEqual(run({"PLANS.md": PLAN.replace("R2 second.", "R2 changed.")}, **docs).lost,
                         [["line", "PLANS.md", 21, "R2 second."]])
        self.assertEqual(run({"PLANS.md": PLAN.replace("# Part 2: the rulings\n", "# Part 2: renamed\n")}, **docs).lost,
                         [["line", "PLANS.md", 18, "# Part 2: the rulings"]])
        renamed = run({"PLANS.md": PLAN.replace("# Part 2: the rulings\n", "# Part 2: renamed\n")}, **docs)
        self.assertEqual(renamed.refused, [])
        self.assertEqual(run({"PLANS.md": PLAN.replace("R2 second.", "R2 changed.")}, base=changed(TREE, **{"PLANS.md": PLAN})).lost, [])
        new = run({"PLANS.md": PLAN}, base=changed(DOCS, **{"PLANS.md": None}), repo="docs", facts=facts)
        self.assertEqual(kinds(new), {})
        twice = run({"PLANS.md": PLAN + "\n# Part 2: the rulings\n"}, **docs)
        self.assertTrue(any(r[0] == "PLANS.md" and "2 times" in r[1] for r in twice.refused))
        missing = run({"PLANS.md": PLAN}, base=changed(DOCS, **{"PLANS.md": PLAN.replace("# Part 2: the rulings", "# Part 2")}),
                      repo="docs", facts=facts)
        self.assertTrue(any(o[0] == "PLANS.md" and o[1].startswith("base: ") for o in missing.owner))


class NotFetchedTests(unittest.TestCase):
    """A file whose bytes were not fetched fails the reading of the comparison; it is never compared as
    text or turned into a finding."""

    def test_a_file_the_comparison_reads_with_no_data_raises_not_fetched(self):
        from verify.record import NotFetched
        unread = File("100644", None, "0" * 40)
        for path, base, repo in ((CI, TREE, "r"), ("AGENTS.md", TREE, "r"), (BOOK, TREE, "r"),
                                 ("PLANS.md", DOCS, "docs"), ("PROGRESS.md", DOCS, "docs")):
            for side in ("base", "head"):
                out = io.StringIO()
                with self.subTest(path=path, side=side), contextlib.redirect_stdout(out), \
                        self.assertRaises(NotFetched):
                    if side == "head":
                        run({path: unread}, base=base, repo=repo)
                    else:
                        run({path: base[path]}, base=changed(base, **{path: unread}), repo=repo)
                self.assertEqual(out.getvalue(), "", f"{path} {side}")

    def test_a_set_one_workflow_that_runs_an_evidence_script_raises_and_prints_nothing(self):
        from verify.record import NotFetched
        edits = {REL: REL_TEXT.replace("python verify/a.py", "python e2e_evidence/1/run.py"),
                 "e2e_evidence/1/run.py": File("100644", None, "0" * 40)}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(NotFetched):
            run(edits)
        self.assertEqual(out.getvalue(), "")

    def test_an_unread_file_that_no_reader_needs_raises_nothing(self):
        one, other = File("100644", None, "1" * 40), File("100644", None, "2" * 40)
        tree = changed(TREE, **{"data/x.bin": one})
        self.assertEqual(kinds(run(base=tree)), {})
        self.assertEqual(kinds(run({"data/x.bin": other}, base=tree)), {})


class PlanThroughCompareTests(unittest.TestCase):
    def test_the_plan_and_the_tracker_of_the_documents(self):
        facts = FakeFacts(released={"r": {"1.0.0", "1.1.0"}}, newest={"r": "1.1.0"})
        got = run({"PLANS.md": PLAN.replace("| 1 | a | `1.0.0` | x |", "| 1 | a | `1.0.0`, `1.0.1` | x |")},
                  base=DOCS, repo="docs", facts=facts)
        self.assertEqual([x[:3] for x in got.lost], [["plan", 0, 3]])
        got = run({"PROGRESS.md": PROGRESS + "| r | `2.0.0` | y |\n"}, base=DOCS, repo="docs", facts=facts)
        self.assertEqual(got.refused, [["PROGRESS.md", "line 6: r 2.0.0 is not released"]])
        self.assertEqual(run({"PLANS.md": PLAN.replace("| 1 | a | `1.0.0` | x |", "| 1 | b | `1.0.0` | x |")},
                             base=DOCS, repo="r", facts=facts).lost, [])


class GateTests(unittest.TestCase):
    ITEMS = "gates/items.py"

    def test_a_gate_script_deleted_or_unreadable_loses_its_identifiers(self):
        from verify.registries import TABLE
        self.assertIn(self.ITEMS, TABLE)
        source = Path(__file__).resolve().parents[1].joinpath(self.ITEMS).read_text(encoding="utf-8")
        base = changed(TREE, **{self.ITEMS: source})
        self.assertEqual(kinds(run(base=base)).get("lost"), None)
        self.assertTrue(all(x[0] == "gate" for x in run({self.ITEMS: None}, base=base).lost))
        self.assertTrue(run({self.ITEMS: None}, base=base).lost)
        got = run({self.ITEMS: "REQUIRED = 1\nREQUIRED = 2\n"}, base=base)
        self.assertTrue(any(r[0] == self.ITEMS for r in got.refused))
        self.assertTrue(got.lost)
        got = run(base=changed(base, **{self.ITEMS: "x = (\n"}))
        self.assertTrue(any(o[0] == self.ITEMS and o[1].startswith("base: ") for o in got.owner))
        self.assertEqual(run({self.ITEMS: None}, base=base, consts=constants(gate_repository="other")).lost, [])


DEEP = "on: push\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo x\n" + \
    "".join("  " * (i + 1) + f"k{i}:\n" for i in range(400)) + "  " * 401 + "v: 1\n"


class SideAndInputTests(unittest.TestCase):
    def test_a_pull_request_number_of_18_digits_is_read_and_of_19_is_not(self):
        n18, n19 = "1" * 18, "1" * 19
        facts = FakeFacts(released={"r": {"1.0.0"}}, merged={("o/r", int(n18)), ("o/r", int(n19))})
        url = "https://github.com/o/r/pull/"
        self.assertEqual(run({"PROGRESS.md": PROGRESS + url + n18 + "\n"}, base=DOCS, repo="docs", facts=facts).refused, [])
        self.assertEqual(run({"PROGRESS.md": PROGRESS + url + n19 + "\n"}, base=DOCS, repo="docs", facts=facts).refused,
                         [["PROGRESS.md", f"line 6: {url}{n19} is not merged"]])

    def test_a_long_number_in_a_head_document_is_no_number(self):
        facts = FakeFacts(released={"r": {"1.0.0"}})
        url = "https://github.com/o/r/pull/" + "9" * 4301
        got = run({"PROGRESS.md": PROGRESS + url + "\n"}, base=DOCS, repo="docs", facts=facts)
        self.assertEqual(got.refused, [["PROGRESS.md", f"line 6: {url} is not merged"]])
        long_phase = PLAN + "\n## Phase " + "9" * 4301 + ": x\n\n### The iterations in this phase\n\n| # | x |\n|---|---|\n| " + "9" * 4301 + " | y |\n"
        self.assertEqual(kinds(run({"PLANS.md": long_phase}, base=DOCS, repo="docs", facts=facts)), {})
        self.assertEqual(kinds(run(base=changed(DOCS, **{"PLANS.md": long_phase}), repo="docs", facts=facts)), {})

    def test_a_workflow_nested_too_deep_is_refused_on_either_side(self):
        got = run({".github/workflows/n.yml": DEEP})
        self.assertTrue(any(r[0] == ".github/workflows/n.yml" for r in got.refused))
        got = run({"README.md": "x\n"}, base=changed(TREE, **{".github/workflows/n.yml": DEEP}))
        self.assertTrue(any(r[0] == ".github/workflows/n.yml" for r in got.refused + got.waived))

    def test_a_base_code_owners_refusal_of_a_new_path_is_the_owners(self):
        base = changed(TREE, **{".github/CODEOWNERS": "/verify/ @owner\n/.github/ @owner\n"})
        got = run({"lib/c.py": "", "verify/a.py": "from verify import b\nfrom lib import c\n", "lib/__init__.py": ""}, base=base)
        self.assertIn(["lib/c.py", "base: not the owner's on the base"], got.owner)
        self.assertFalse(any(r[0] == "lib/c.py" and r[1].endswith("on the base") for r in got.refused))

    def test_the_closure_refusals_of_each_side(self):
        got = run({"README.md": "x\n"}, base=changed(TREE, **{".github/CODEOWNERS": None}))
        self.assertTrue(any(o[0] == ".github/CODEOWNERS" and o[1].startswith("base: no code owners file") for o in got.owner))
        got = run({".github/CODEOWNERS": "/docs/ @owner\n"})
        self.assertIn(["verify/a.py", "not the owner's on the head"], got.refused)
        got = run(errors=["a code owners error"])
        self.assertTrue(got.owner)
        self.assertEqual(kinds(run(errors=None)), {})

    def test_the_sets_of_the_head_are_read_from_the_base(self):
        got = run({CI: CI_TEXT.replace("  contents: read\n", "  contents: write\n")})
        self.assertTrue(any(r[0] == CI for r in got.refused))
        self.assertNotIn([CI, "changes a set one path"], got.owner)

    def test_an_entry_whose_base_file_passes_is_spent(self):
        bad = CI_TEXT.replace("permissions:\n  contents: read\n", "")
        base = changed(TREE, **{OLD: CI_TEXT, ".github/workflows/x.yml": bad})
        got = run({"README.md": "x\n"}, base=base, consts=constants(workflow_migration={"r": [OLD]}))
        self.assertTrue(any(r[0] == ".github/workflows/x.yml" for r in got.refused))
        self.assertEqual(got.waived, [])

    def test_a_deleted_workflow_whose_base_is_unreadable_is_the_owners(self):
        base = changed(TREE, **{CI: CI_TEXT + "  bad: [\n"})
        self.assertIn([CI, "base: line 14: a flow sequence must close on its line"], run({CI: None}, base=base).owner)

    def test_the_plan_and_the_tracker_that_cannot_be_read(self):
        facts = FakeFacts(released={"r": {"1.0.0"}})
        got = run({"PLANS.md": b"\xff"}, base=DOCS, repo="docs", facts=facts)
        self.assertTrue(any(r[0] == "PLANS.md" for r in got.refused))
        self.assertFalse(any(o[0] == "PLANS.md" for o in got.owner))
        for base_text in (b"\xff", "# Plan\n"):
            got = run({"PLANS.md": PLAN}, base=changed(DOCS, **{"PLANS.md": base_text}), repo="docs", facts=facts)
            self.assertTrue(any(o[0] == "PLANS.md" and o[1].startswith("base: ") for o in got.owner), base_text)
            self.assertFalse(any(r[0] == "PLANS.md" for r in got.refused), base_text)

    def test_runbooks_new_and_with_an_unreadable_base(self):
        loose = RUNBOOK + "\nExpected: a stray paragraph.\n"
        self.assertTrue(any(r[0] == "E2E/3.0.0/e2e.md" for r in run({"E2E/3.0.0/e2e.md": loose}).refused))
        got = run({BOOK: loose}, base=changed(TREE, **{BOOK: RUNBOOK + "```\n"}))
        self.assertIn([BOOK, "base: a code fence does not close"], got.owner)
        self.assertFalse(any(r[0] == BOOK for r in got.refused))



class AttributionTests(unittest.TestCase):
    def test_a_closure_refusal_whose_head_path_ends_like_the_base_is_the_changes(self):
        step = REL_TEXT.replace("      - run: python verify/a.py\n", '      - run: python "verify/On the base"\n')
        got = run({"verify/on the base": "", REL: step})
        self.assertTrue(any(r[0] == REL and "differs in case" in r[1] for r in got.refused))
        self.assertFalse(any(o[1].startswith("base: ") and "differs in case" in o[1] for o in got.owner))

    def test_a_pull_request_number_in_other_digits_is_no_number(self):
        facts = FakeFacts(released={"r": {"1.0.0"}})
        got = run({"PROGRESS.md": PROGRESS + "https://github.com/o/r/pull/\u0665\n"}, base=DOCS, repo="docs", facts=facts)
        self.assertEqual(got.refused, [])
        got = run({"PROGRESS.md": PROGRESS + "https://github.com/o/r/pull/5\n"}, base=DOCS, repo="docs", facts=facts)
        self.assertEqual(got.refused, [["PROGRESS.md", "line 6: https://github.com/o/r/pull/5 is not merged"]])

    def test_a_code_owners_refusal_of_both_sides_is_the_base_only(self):
        base = changed(TREE, **{".github/CODEOWNERS": "* @other\n"})
        got = run({"README.md": "x\n"}, base=base)
        self.assertEqual(got.refused, [])
        self.assertTrue(any(o[0] == ".github/CODEOWNERS" and o[1].startswith("base: line 1:") for o in got.owner))


class CliTests(unittest.TestCase):
    def invoke(self, head_edits=None, answers=None, pin=PIN, store_edit=None, base=None, consts=None, errors=None):
        with tempfile.TemporaryDirectory() as folder:
            work, store = Path(folder), Path(folder) / "store"
            store.mkdir()
            head = changed(base or TREE, **(head_edits or {}))
            for name, tree in (("head.json", head), ("base.json", base or TREE)):
                manifest = {}
                for path, f in files(tree).items():
                    digest = hashlib.sha256(f.data).hexdigest()
                    (store / digest).write_bytes(f.data)
                    manifest[path] = {"mode": f.mode, "sha256": digest}
                (work / name).write_text(json.dumps(manifest), encoding="utf-8")
            if store_edit:
                digest = hashlib.sha256(store_edit.encode("utf-8")).hexdigest()
                (store / digest).write_bytes(b"other")
            (work / "constants.json").write_text(json.dumps(consts or constants(python=pin)), encoding="utf-8")
            (work / "errors.json").write_text(json.dumps(errors), encoding="utf-8")
            if answers is None:
                answers = {"repos/o/r/rules/branches/main": {"status": 200, "body": []},
                           "repos/o/r/commits/abc/check-runs?per_page=100&page=1": {"status": 200, "body": {"check_runs": []}}}
            (work / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["--repo", "r", "--branch", "main", "--head", "abc", "--manifest", str(work / "head.json"),
                             "--base-manifest", str(work / "base.json"), "--store", str(store),
                             "--constants", str(work / "constants.json"), "--login", "owner",
                             "--base-errors", str(work / "errors.json"), "--answers", str(work / "answers.json")])
        return code, out.getvalue().splitlines()

    def test_the_exit_codes_and_the_lines(self):
        self.assertEqual(self.invoke(), (0, []))
        code, printed = self.invoke({"AGENTS.md": None})
        self.assertEqual(code, 1)
        self.assertEqual(printed, ['lost ["line","AGENTS.md",1,"# Rules"]'])
        self.assertEqual(self.invoke({"verify/b.py": "x = 1\n"})[0], 1)
        bad = CI_TEXT.replace("permissions:\n  contents: read\n", "")
        code, printed = self.invoke({"README.md": "x\n"}, base=changed(TREE, **{OLD: bad}),
                                    consts=constants(workflow_migration={"r": [OLD]}))
        self.assertEqual(code, 0)
        self.assertTrue(printed and all(line.startswith("waived ") for line in printed))

    def test_exit_2_for_an_answer_not_stored_a_store_file_changed_and_another_interpreter(self):
        self.assertEqual(self.invoke(answers={})[0], 2)
        self.assertEqual(self.invoke(pin="2.7")[0], 2)
        self.assertEqual(self.invoke(store_edit=TREE["README.md"])[0], 2)

    def test_exit_1_with_only_a_refused_line_and_the_errors_object_unwrapped(self):
        code, printed = self.invoke({CI: CI_TEXT.replace("permissions:\n  contents: read\n", "")})
        self.assertEqual(code, 1)
        self.assertTrue(printed and all(line.startswith("refused ") for line in printed))
        entry = [{"line": 3, "kind": "Unknown owner"}]
        self.assertEqual(self.invoke(errors={"errors": entry}), self.invoke(errors=entry))
        self.assertEqual(self.invoke(errors={"errors": entry})[0], 1)

    def test_a_value_with_a_backslash_escape_forges_no_line(self):
        code, printed = self.invoke({"AGENTS.md": AGENTS.replace("two", "two\\nlost [\"x\"]")})
        self.assertEqual(len(printed), 1)

    def test_a_value_with_a_line_break_forges_no_line(self):
        code, printed = self.invoke({"AGENTS.md": AGENTS.replace("two", "two lost [\"x\"]")})
        self.assertEqual(len(printed), 1)
        self.assertTrue(printed[0].startswith("lost "))
        self.assertNotIn(" ", printed[0])

    def test_lines_are_sorted_kind_and_json(self):
        from verify.compare import Result
        got = lines(Result(lost=[["b"], ["a"]], waived=[["p", "w"]], owner=[["o", "x"]]))
        self.assertEqual(got, ['lost ["a"]', 'lost ["b"]', 'owner ["o","x"]', 'waived ["p","w"]'])


if __name__ == "__main__":
    unittest.main()
