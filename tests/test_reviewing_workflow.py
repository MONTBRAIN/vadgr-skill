"""The check of the reviewing workflow's file over its own contract: the contract passes, each change
of any key or value is named, and the owner's gates read it as set one with nothing refused."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from tests import reviewing_workflow as W
from tests.support import SKILL_ROOT, discard
from tests.verifying_workflow import ENTRIES as VERIFYING
from verify.cells import blob
from verify.closure import Allow, File, closure, roots
from verify.workflow_yaml import load

PINS = {f"actions/{a}": c * 40 for a, c in (("checkout", "a"), ("setup-python", "b"), ("upload-artifact", "c"),
                                            ("download-artifact", "d"), ("create-github-app-token", "e"))}
TEXT = W.contract(PINS)
CONSTANTS = W.own_constants(PINS)


def leaves(node, where=()):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from leaves(v, where + (k,))
            yield where + (k,)
    elif isinstance(node, list):
        for n, v in enumerate(node):
            yield from leaves(v, where + (n,))
    else:
        yield where


class ContractTests(unittest.TestCase):
    def test_the_contract_passes_with_the_constants_and_with_its_own_pins(self):
        self.assertEqual(W.check({W.PATH: TEXT}, CONSTANTS), [])
        self.assertEqual(W.check({W.PATH: TEXT.encode()}), [])
        self.assertEqual(W.check({W.PATH: "# a comment\n" + TEXT}), [])

    def test_each_key_and_each_value_changed_or_removed_is_named(self):
        doc = load(TEXT)
        places = sorted(set(leaves(doc)), key=str)
        self.assertGreater(len(places), 140)
        for where in places:
            for how in ("change", "remove"):
                changed = copy.deepcopy(doc)
                at = changed
                for k in where[:-1]:
                    at = at[k]
                if how == "remove":
                    del at[where[-1]]
                else:
                    at[where[-1]] = "changed"
                with self.subTest(where=where, how=how):
                    self.assertNotEqual(W._places(doc, changed), [])

    def test_a_more_key_job_or_step_is_named(self):
        for old, new in (("permissions: {}\n", "permissions: {}\nenv:\n  A: b\n"),
                         ("    environment: review\n", "    environment: review\n    continue-on-error: true\n"),
                         ("    environment: review-post\n", "    environment: review-post\n    permissions:\n      contents: write\n"),
                         ("jobs:\n", "jobs:\n  more:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo x\n")):
            self.assertEqual(TEXT.count(old), 1)
            with self.subTest(new=new):
                self.assertNotEqual(W.check({W.PATH: TEXT.replace(old, new)}, CONSTANTS), [])

    def test_another_pin_and_an_unread_file_are_named(self):
        self.assertNotEqual(W.check({W.PATH: TEXT.replace("a" * 40, "f" * 40, 1)}, CONSTANTS), [])
        self.assertNotEqual(W.check({W.PATH: TEXT.replace("a" * 40, "f" * 40, 1)}), [])
        self.assertIn("cannot be read", W.check({W.PATH: "a: &x b\n"})[0])
        self.assertEqual(W.check({}), [f"no {W.PATH}"])

    def test_the_constants_without_one_entry_refuse_the_file(self):
        for key, names in W.ENTRIES.items():
            for name in names:
                short = {**CONSTANTS, key: [v for v in CONSTANTS[key] if v != name]}
                with self.subTest(name=name):
                    self.assertEqual(W.check({W.PATH: TEXT}, short) == [], name == "claude")   # ask.py names it

    def test_no_other_file_may_name_the_reviews_environments(self):
        other = "on: push\njobs:\n  x:\n    runs-on: ubuntu-24.04\n    environment: {}\n    steps:\n      - run: echo x\n"
        for name, bad in (("review", True), ("review-post", True), ("Review", True), ("read", False), ('"${{ github.ref }}"', True)):
            with self.subTest(name=name):
                got = W.check({W.PATH: TEXT, ".github/workflows/x.yml": other.replace("{}", name)}, CONSTANTS)
                self.assertEqual(got != [], bad)

    def test_the_credential_stands_in_one_step_and_each_token_in_its_own_job(self):
        doc = load(TEXT)
        held = {j: json.dumps(job) for j, job in doc["jobs"].items()}
        self.assertEqual([j for j, t in held.items() if "CLAUDE_CODE_OAUTH_TOKEN" in t], ["review"])
        self.assertEqual([j for j, t in held.items() if "GH_TOKEN" in t], ["fetch", "post"])
        self.assertEqual([j for j, t in held.items() if "secrets." in t], ["fetch", "review", "post"])
        self.assertEqual(TEXT.count("secrets.CLAUDE_CODE_OAUTH_TOKEN"), 1)

    def test_the_review_jobs_time_holds_the_call_and_the_fetch_its_units(self):
        from verify import ask, review_fetch
        doc = load(TEXT)
        # A step past its time fails its job, and the validate job runs; a job past its time is cancelled.
        job = doc["jobs"]["review"]
        step, = (s for s in job["steps"] if s.get("id") == "review")
        self.assertGreaterEqual(int(step["timeout-minutes"]) * 60, ask.CALL_S + 5 * 60)
        self.assertGreaterEqual(int(job["timeout-minutes"]), int(step["timeout-minutes"]) + 5)
        self.assertGreater(int(doc["jobs"]["fetch"]["timeout-minutes"]) * 60, review_fetch.UNITS_FOR_S + 2 * 60)


class ClosureTests(unittest.TestCase):
    def test_the_modules_the_file_runs_are_in_the_tree_and_the_closure_refuses_nothing(self):
        files = {}
        for folder in ("verify", "oracle"):
            for path in sorted((SKILL_ROOT / folder).rglob("*.py")):
                data = path.read_bytes()
                files[path.relative_to(SKILL_ROOT).as_posix()] = File("100644", data, blob(data))
        for module in W.ENTRIES["script_modules"] + VERIFYING["script_modules"]:
            self.assertIn(module.replace(".", "/") + ".py", files)
        found, refused = roots(files, [], ["verify/", "oracle/"])
        self.assertEqual(refused, [])
        self.assertEqual(closure(files, found, {}, "3.12", Allow.of(CONSTANTS)).refused, [])
        without = closure(files, found, {}, "3.12", Allow.of({**CONSTANTS, "script_tools": ["gh", "git"]})).refused
        self.assertEqual([path for path, _ in without], ["verify/ask.py"])


class MainTests(unittest.TestCase):
    def test_it_writes_the_file_and_checks_a_folder(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, tmp)
        (tmp / "pins.json").write_text(json.dumps(PINS), encoding="utf-8")
        folder = tmp / ".github" / "workflows"
        folder.mkdir(parents=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(W.main(["--folder", str(tmp)]), 1)
            self.assertEqual(W.main(["--write", str(folder / "review.yml"), "--pins", str(tmp / "pins.json")]), 0)
            self.assertEqual(W.main(["--folder", str(tmp)]), 0)
        self.assertEqual(out.getvalue(), f"no {W.PATH}\n")
        self.assertEqual((folder / "review.yml").read_bytes(), TEXT.encode())


if __name__ == "__main__":
    unittest.main()
