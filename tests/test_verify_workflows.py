import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from verify.workflows import Rules, lines, read, tree

SKILL = Path(__file__).resolve().parents[1]
CHECKOUT = "a" * 40
PYTHON = "b" * 40
CONSTANTS = {
    "expression_allow": ["github.repository", "github.run_id", "github.run_attempt", "runner.temp", "runner.os"],
    "action_allow": {"actions/checkout": CHECKOUT, "actions/setup-python": PYTHON},
    "set_two_environments": [],
    "set_one_workflows": {"r": [".github/workflows/verify.yml"]},
}
RULES = Rules.of(CONSTANTS)
CI = ".github/workflows/ci.yml"
ONE = ".github/workflows/verify.yml"

CLEAN = """on: push
permissions:
  contents: read
jobs:
  b:
    runs-on: ubuntu-latest
    steps:
      - run: make
"""


def wf(text, path=CI, base=None):
    return read("r", path, text, base, RULES)


def job(steps, extra="", path=ONE, top="permissions:\n  contents: read\n"):
    body = "".join(f"      {line}\n" for line in steps)
    return wf(f"on: push\n{top}jobs:\n  j:\n    runs-on: ubuntu-latest\n{extra}    steps:\n{body}", path)


def run_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class Refusals:
    def has(self, w, key, word):
        self.assertTrue(any(r.startswith(f"{key}: ") and word in r for r in w.refused), (key, word, w.refused))

    def clean(self, w):
        self.assertEqual(w.refused, ())


class RulesTests(unittest.TestCase):
    def test_rules_read_the_constants(self):
        self.assertEqual(RULES.expressions, frozenset(CONSTANTS["expression_allow"]))
        self.assertEqual(RULES.actions, {"actions/checkout": CHECKOUT, "actions/setup-python": PYTHON})
        self.assertEqual(RULES.environments, frozenset())
        self.assertEqual(RULES.set_one, {"r": frozenset([ONE])})

    def test_a_missing_constant_or_a_pin_that_is_not_a_commit_is_refused(self):
        for key in CONSTANTS:
            with self.subTest(key=key), self.assertRaises(ValueError):
                Rules.of({k: v for k, v in CONSTANTS.items() if k != key})
        for pin in ("v4", "A" * 40, "a" * 39):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                Rules.of({**CONSTANTS, "action_allow": {"actions/checkout": pin}})


class SetTests(unittest.TestCase, Refusals):
    def test_a_listed_file_is_set_one(self):
        w = wf(CLEAN, ONE)
        self.assertEqual((w.set, w.why), (1, "listed"))
        self.assertIn(ident("set", 1, "listed", path=ONE), w.facts)

    def test_a_base_with_a_write_scope_makes_set_one_whatever_the_head(self):
        base = CLEAN.replace("contents: read", "contents: write")
        self.assertEqual((wf(CLEAN, base=base).set, wf(CLEAN, base=base).why), (1, "base-writes"))
        self.clean(wf(CLEAN, base=base))

    def test_write_all_and_a_jobs_write_are_writes(self):
        self.assertEqual(wf(CLEAN, base=CLEAN.replace("permissions:\n  contents: read", "permissions: write-all")).why, "base-writes")
        jobs_write = CLEAN.replace("    runs-on", "    permissions:\n      id-token: write\n    runs-on")
        self.assertEqual(wf(CLEAN, base=jobs_write).why, "base-writes")

    def test_a_base_environment_as_a_string_or_a_mapping(self):
        self.assertEqual(wf(CLEAN, base=CLEAN.replace("    runs-on", "    environment: prod\n    runs-on")).why, "base-environment")
        self.assertEqual(wf(CLEAN, base=CLEAN.replace("    runs-on", "    environment:\n      name: prod\n    runs-on")).why, "base-environment")

    def test_a_level_that_is_not_read_or_none_counts_as_a_write(self):
        self.assertEqual(wf(CLEAN, base=CLEAN.replace("contents: read", "contents: admin")).why, "base-writes")

    def test_writes_are_named_before_an_environment(self):
        base = CLEAN.replace("contents: read", "contents: write").replace("    runs-on", "    environment: prod\n    runs-on")
        self.assertEqual(wf(CLEAN, base=base).why, "base-writes")

    def test_a_base_the_subset_refuses_is_set_one(self):
        self.assertEqual((wf(CLEAN, base="a: &x y\n").set, wf(CLEAN, base="a: &x y\n").why), (1, "base-unreadable"))

    def test_a_new_file_and_a_read_base_are_set_two(self):
        self.assertEqual((wf(CLEAN).set, wf(CLEAN).why), (2, "-"))
        self.assertEqual(wf(CLEAN, base=CLEAN).set, 2)
        self.assertIn(ident("set", 2, "-"), wf(CLEAN).facts)

    def test_a_set_two_file_that_gains_a_write_is_refused(self):
        w = wf(CLEAN.replace("contents: read", "checks: write"), base=CLEAN)
        self.assertEqual(w.set, 2)
        self.has(w, "permissions", "write")


class SetTwoTests(unittest.TestCase, Refusals):
    def test_the_allowed_triggers_in_every_form(self):
        for on in ("push", "[push, pull_request]", "\n  schedule:\n    - cron: '0 0 * * *'\n  workflow_dispatch:\n  push:\n    branches: [master]"):
            with self.subTest(on=on):
                self.clean(wf(CLEAN.replace("on: push", f"on: {on}")))

    def test_each_refused_trigger_in_every_form(self):
        for event in ("pull_request_target", "workflow_run", "issue_comment", "repository_dispatch", "release"):
            for on in (event, f"[push, {event}]", f"\n  push:\n  {event}:\n    types: [created]"):
                with self.subTest(on=on):
                    self.has(wf(CLEAN.replace("on: push", f"on: {on}")), "on", event)

    def test_a_write_permission(self):
        self.has(wf(CLEAN.replace("contents: read", "statuses: write")), "permissions", "write")
        self.has(wf(CLEAN.replace("permissions:\n  contents: read", "permissions: write-all")), "permissions", "write")
        jobs_write = CLEAN.replace("    runs-on", "    permissions:\n      id-token: write\n    runs-on")
        self.has(wf(jobs_write), "jobs.b.permissions", "write")

    def test_a_permission_level_or_string_outside_the_three(self):
        self.has(wf(CLEAN.replace("contents: read", "contents: admin")), "permissions", "level")
        self.has(wf(CLEAN.replace("permissions:\n  contents: read", "permissions: ${{ x }}")), "permissions", "level")

    def test_read_all_and_an_empty_block_pass(self):
        self.clean(wf(CLEAN.replace("permissions:\n  contents: read", "permissions: read-all")))
        self.clean(wf(CLEAN.replace("permissions:\n  contents: read", "permissions: {}")))

    def test_an_environment(self):
        self.has(wf(CLEAN.replace("    runs-on", "    environment: prod\n    runs-on")), "jobs.b.environment", "prod")
        self.has(wf(CLEAN.replace("    runs-on", "    environment:\n      name: prod\n    runs-on")), "jobs.b.environment", "prod")

    def test_an_environment_on_the_list_passes(self):
        rules = Rules.of({**CONSTANTS, "set_two_environments": ["preview"]})
        self.assertEqual(read("r", CI, CLEAN.replace("    runs-on", "    environment: preview\n    runs-on"), None, rules).refused, ())

    def test_no_permissions_block(self):
        bare = CLEAN.replace("permissions:\n  contents: read\n", "")
        self.has(wf(bare), "jobs.b", "no permissions block")

    def test_a_block_in_only_some_jobs(self):
        two = "on: push\njobs:\n  a:\n    permissions: {}\n    runs-on: x\n    steps:\n      - run: y\n  b:\n    runs-on: x\n    steps:\n      - run: y\n"
        w = wf(two)
        self.has(w, "jobs.b", "no permissions block")
        self.assertFalse(any(r.startswith("jobs.a") for r in w.refused))

    def test_a_block_in_every_job(self):
        every = CLEAN.replace("permissions:\n  contents: read\n", "").replace("    runs-on", "    permissions:\n      contents: read\n    runs-on")
        self.clean(wf(every))

    def test_an_external_reusable_workflow_in_set_two(self):
        ext = "on: push\npermissions: {}\njobs:\n  c:\n    uses: o/r/.github/workflows/w.yml@main\n    secrets: inherit\n"
        self.has(wf(ext), "jobs.c.uses", "reusable workflow")

    def test_a_local_reusable_workflow_in_set_two(self):
        caller = "on: push\npermissions: {}\njobs:\n  c:\n    uses: ./.github/workflows/callee.yml\n"
        self.has(wf(caller), "jobs.c.uses", "reusable workflow")

    def test_an_expression_in_run_passes_in_set_two(self):
        self.clean(job(["- run: echo ${{ github.event.comment.body }}"], path=CI))


class SetOneTests(unittest.TestCase, Refusals):
    def test_an_allowed_expression(self):
        self.clean(job(["- run: echo ${{ github.run_id }} ${{runner.temp}}"]))

    def test_an_event_expression_in_run_shell_and_script(self):
        self.has(job(["- run: echo ${{ github.event.comment.body }}"]), "jobs.j.steps[0].run", "github.event.comment.body")
        self.has(job(["- run: x", "  shell: ${{ github.head_ref }}"]), "jobs.j.steps[0].shell", "github.head_ref")
        self.has(job(["- uses: ./act", "  with:", "    script: ${{ github.head_ref }}"]), "jobs.j.steps[0].with.script", "github.head_ref")

    def test_many_open_expressions_are_read_in_a_moment(self):
        import time
        start = time.monotonic()
        self.has(job(["- run: echo " + "${{" * 100_000]), "jobs.j.steps[0].run", "does not close")
        self.has(job(["- run: echo " + "${{x}}" * 100_000]), "jobs.j.steps[0].run", "expression x")
        self.assertLess(time.monotonic() - start, 5)

    def test_an_expression_that_does_not_close(self):
        self.has(job(["- run: echo ${{ ${{ github.run_id }}"]), "jobs.j.steps[0].run", "does not close")
        self.has(job(["- run: echo ${{ github.run_id"]), "jobs.j.steps[0].run", "does not close")

    def test_two_names_in_one_expression(self):
        self.has(job(["- run: echo ${{ github.run_id && github.repository }}"]), "jobs.j.steps[0].run", "allow-list")

    def test_an_expression_in_env_passes(self):
        self.clean(job(["- run: echo \"$BODY\"", "  env:", "    BODY: ${{ github.event.comment.body }}"]))

    def test_an_action_at_its_commit_passes(self):
        self.clean(job([f"- uses: actions/checkout@{CHECKOUT}"]))

    def test_an_action_by_tag_at_another_commit_without_a_ref_or_not_listed(self):
        for uses in ("actions/checkout@v4", f"actions/checkout@{PYTHON}", "actions/checkout", f"other/act@{CHECKOUT}"):
            with self.subTest(uses=uses):
                self.has(job([f"- uses: {uses}"]), "jobs.j.steps[0].uses", "allow-list")

    def test_a_local_action_and_a_local_reusable_workflow(self):
        self.clean(job(["- uses: ./.github/actions/x"]))
        local = f"on: push\npermissions: {{}}\njobs:\n  c:\n    uses: ./.github/workflows/reuse.yml\n"
        self.clean(wf(local, ONE))

    def test_an_external_reusable_workflow(self):
        ext = f"on: push\npermissions: {{}}\njobs:\n  c:\n    uses: o/r/.github/workflows/x.yml@{CHECKOUT}\n"
        self.has(wf(ext, ONE), "jobs.c.uses", "local")

    def test_a_docker_action(self):
        self.has(job(["- uses: docker://alpine:3"]), "jobs.j.steps[0].uses", "a docker action")

    def test_a_cache(self):
        self.has(job([f"- uses: actions/setup-python@{PYTHON}", "  with:", "    cache: pip"]), "jobs.j.steps[0].with.cache", "a cache is not allowed")
        self.has(job([f"- uses: actions/cache@{CHECKOUT}"]), "jobs.j.steps[0].uses", "a cache is not allowed")
        self.has(job([f"- uses: actions/cache/restore@{CHECKOUT}"]), "jobs.j.steps[0].uses", "a cache is not allowed")

    def test_a_jdk_file(self):
        for given, key in (("jdkFile: jdk.tar.gz", "jdkFile"), ("jdk-file: jdk.tar.gz", "jdk-file"),
                           ("distribution: jdkfile", "distribution"),
                           ("JDKFILE: jdk.tar.gz", "JDKFILE"), ("distribution: JdkFile", "distribution"),
                           ("Distribution: jdkfile", "Distribution")):
            with self.subTest(given=given):
                self.has(job([f"- uses: actions/checkout@{CHECKOUT}", "  with:", f"    {given}"]),
                         f"jobs.j.steps[0].with.{key}", "installs a file of the workspace as the JDK")

    def test_a_named_distribution_passes(self):
        self.clean(job([f"- uses: actions/checkout@{CHECKOUT}", "  with:", "    distribution: temurin", "    java-version: 17.0.20+8"]))

    def test_a_with_key_in_another_case(self):
        # GitHub hands an action its inputs with case ignored: Cache and Script are cache and script.
        self.has(job([f"- uses: actions/setup-python@{PYTHON}", "  with:", "    Cache: pip"]), "jobs.j.steps[0].with.Cache", "a cache is not allowed")
        self.has(job(["- uses: ./act", "  with:", "    Script: ${{ github.head_ref }}"]), "jobs.j.steps[0].with.Script", "github.head_ref")
        self.clean(job(["- uses: ./act", "  with:", "    Script:"]))

    def test_a_with_key_outside_ascii(self):
        # Python's case functions and the runner's differ outside ASCII: the long s upper-cases to S.
        self.has(job(["- uses: ./act", "  with:", "    ſcript: x"]), "jobs.j.steps[0].with.ſcript", "outside ASCII")

    def test_a_default_shell_with_an_event_expression(self):
        top = "on: push\npermissions: {}\ndefaults:\n  run:\n    shell: bash -c \"${{ github.event.pull_request.title }}\" {0}\njobs:\n  j:\n    runs-on: x\n    steps:\n      - run: x\n"
        self.has(wf(top, ONE), "defaults.run.shell", "github.event.pull_request.title")
        self.has(job(["- run: x"], extra="    defaults:\n      run:\n        shell: ${{ github.head_ref }} {0}\n"), "jobs.j.defaults.run.shell", "github.head_ref")

    def test_a_container_or_a_service(self):
        self.has(job(["- run: x"], extra="    container: alpine:3\n"), "jobs.j.container", "a container")
        self.has(job(["- run: x"], extra="    services:\n      db:\n        image: postgres\n"), "jobs.j.services", "a container")

    def test_set_one_keeps_the_set_two_rules_away(self):
        self.clean(wf(CLEAN.replace("on: push", "on: issue_comment").replace("contents: read", "contents: write"), ONE))


class ShapeTests(unittest.TestCase, Refusals):
    def test_each_wrong_shape_names_its_key(self):
        cases = {
            "permissions: {}\njobs:\n  b:\n    runs-on: x\n    steps: []\n": ("on", "missing"),
            "on:\npermissions: {}\njobs:\n  b:\n    runs-on: x\n    steps: []\n": ("on", "empty"),
            "on: push\npermissions: {}\n": ("jobs", "missing"),
            "on: push\npermissions: {}\njobs:\n  - b\n": ("jobs", "mapping"),
            "on: push\npermissions: {}\njobs: {}\n": ("jobs", "empty"),
            "on: push\npermissions: {}\njobs:\n  b: x\n": ("jobs.b", "mapping"),
            "on: push\npermissions: {}\njobs:\n  b:\n    runs-on: x\n": ("jobs.b", "steps"),
            "on: push\npermissions: {}\njobs:\n  b:\n    runs-on: x\n    steps:\n      a: b\n": ("jobs.b.steps", "list"),
            "on: push\npermissions: {}\njobs:\n  b:\n    runs-on: x\n    steps:\n      - x\n": ("jobs.b.steps[0]", "mapping"),
            "on:\n  - [push]\npermissions: {}\njobs:\n  b:\n    runs-on: x\n    steps: []\n": ("on", "event"),
        }
        for text, (key, word) in cases.items():
            with self.subTest(key=key, word=word):
                w = wf(text)
                self.has(w, key, word)
                self.assertEqual(w.checks, frozenset())

    def test_a_key_github_does_not_read_is_refused(self):
        cases = {
            CLEAN + "bogus: 1\n": ("bogus", "not a key"),
            CLEAN.replace("    runs-on", "    bogus: 1\n    runs-on"): ("jobs.b.bogus", "not a key"),
            CLEAN.replace("      - run: make", "      - run: make\n        bogus: 1"): ("jobs.b.steps[0].bogus", "not a key"),
            CLEAN.replace("  b:", "  'b c':"): ("jobs.b c", "job id"),
            CLEAN.replace("  b:", "  1b:"): ("jobs.1b", "job id"),
            CLEAN.replace("      - run: make", "      - run: make\n        id: 'a b'"): ("jobs.b.steps[0].id", "step id"),
        }
        for text, (key, word) in cases.items():
            with self.subTest(key=key):
                w = wf(text)
                self.has(w, key, word)
                self.assertEqual(w.checks, frozenset())

    def test_other_files_github_refuses_to_run(self):
        cases = {
            CLEAN.replace("    runs-on", "    needs: [missing]\n    runs-on"): ("jobs.b.needs", "no job missing"),
            CLEAN.replace("    runs-on: ubuntu-latest\n", ""): ("jobs.b", "runs-on"),
            CLEAN.replace("    runs-on", "    uses: ./.github/workflows/x.yml\n    runs-on"): ("jobs.b", "both"),
            CLEAN.replace("      - run: make", "      - run: make\n        uses: ./x"): ("jobs.b.steps[0]", "run or uses"),
            CLEAN.replace("      - run: make", "      - name: nothing"): ("jobs.b.steps[0]", "run or uses"),
            CLEAN.replace("      - run: make", "      - id: a\n        run: x\n      - id: a\n        run: y"): ("jobs.b.steps[1].id", "second step"),
        }
        for text, (key, word) in cases.items():
            with self.subTest(key=key, word=word):
                w = wf(text)
                self.has(w, key, word)
                self.assertEqual(w.checks, frozenset())

    def test_each_field_of_the_wrong_shape(self):
        job_fields = {
            "    if: [a]\n": "jobs.b.if", "    needs: {}\n": "jobs.b.needs", "    environment: [a]\n": "jobs.b.environment",
            "    strategy: a\n": "jobs.b.strategy", "    strategy:\n      matrix: [a]\n": "jobs.b.strategy.matrix",
            "    defaults: a\n": "jobs.b.defaults", "    defaults:\n      run:\n        shell: [a]\n": "jobs.b.defaults.run.shell",
        }
        for extra, key in job_fields.items():
            with self.subTest(key=key):
                self.has(wf(CLEAN.replace("    runs-on", extra + "    runs-on")), key, "must be")
        for extra, key in {"        name: [a]\n": "jobs.b.steps[0].name", "        with: a\n": "jobs.b.steps[0].with",
                           "        with:\n          script: [a]\n": "jobs.b.steps[0].with.script",
                           "        with:\n          Script: [a]\n": "jobs.b.steps[0].with.Script"}.items():
            with self.subTest(key=key):
                self.has(wf(CLEAN.replace("      - run: make\n", "      - run: make\n" + extra)), key, "must be")

    def test_two_with_keys_that_differ_only_in_case(self):
        # Both reach the action as one input, so which value it reads is not the file's to say.
        for path in (CI, ONE):
            with self.subTest(path=path):
                w = wf(CLEAN.replace("      - run: make\n", "      - uses: ./act\n        with:\n          cache: a\n          Cache: b\n"), path)
                self.has(w, "jobs.b.steps[0].with", "differ only in case")
                self.assertEqual(w.checks, frozenset())
        # Only ASCII folds: the Kelvin sign lower-cases to k in Python, but it is not the runner's k.
        self.clean(wf(CLEAN.replace("      - run: make\n", "      - uses: ./act\n        with:\n          token: a\n          toKen: b\n")))

    def test_a_subset_refusal_keeps_its_line_and_no_checks(self):
        w = wf("on: push\na: &x y\n")
        self.assertEqual(w.refused, ("line 2: an anchor is outside the subset",))
        self.assertEqual(w.checks, frozenset())


FULL = """name: ci
on:
  push:
    branches: [master]
  pull_request:
permissions:
  contents: read
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Lint
        run: make lint
  test:
    needs: [lint]
    if: ${{ github.event_name == 'push' }}
    runs-on: ${{ matrix.os }}
    continue-on-error: false
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest]
        py: ["3.12"]
        include:
          - os: macos-15
            py: "3.12"
        exclude:
          - os: windows-latest
            py: "3.12"
    steps:
      - id: t
        run: make test
        continue-on-error: true
      - run: echo one
        if: always()
      - run: echo one
      - name: Lint
        run: a
      - name: Lint
        run: b
  call:
    uses: ./.github/workflows/reuse.yml
"""


def ident(*parts, path=CI):
    return json.dumps([path, *parts], sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def steps_of(*steps, path=CI):
    """A set two file with one job whose steps are given as YAML lines."""
    body = "".join(f"      {line}\n" for line in steps)
    return wf(f"on: push\npermissions: {{}}\njobs:\n  j:\n    runs-on: x\n    steps:\n{body}", path)


class CheckTests(unittest.TestCase):
    def test_every_identifier_of_a_full_file(self):
        h = run_hash("echo one")
        co, lint, t = ["uses", "actions/checkout", 1], ["name", "Lint", 1], ["id", "t", 1]
        one, two, lint2 = ["run", h, 1], ["run", h, 2], ["name", "Lint", 2]
        expected = [
            ("workflow",), ("on", "push", {"branches": ["master"]}), ("on", "pull_request", {}),
            ("job", "lint"), ("job", "lint", "fails-run"), ("job", "lint", "if", None), ("job", "lint", "runs-on", "ubuntu-latest"),
            ("step", "lint", co), ("step", "lint", co, "fails-job"), ("step", "lint", co, "if", None),
            ("step", "lint", co, "uses", "actions/checkout"),
            ("step", "lint", lint), ("step", "lint", lint, "fails-job"), ("step", "lint", lint, "if", None),
            ("job", "test"), ("job", "test", "fails-run"), ("job", "test", "if", "${{ github.event_name == 'push' }}"),
            ("job", "test", "needs", "lint"), ("job", "test", "runs-on", "${{ matrix.os }}"),
            ("job", "test", "matrix", "os", "ubuntu-latest"), ("job", "test", "matrix", "os", "windows-latest"),
            ("job", "test", "matrix", "py", "3.12"), ("job", "test", "matrix-include", {"os": "macos-15", "py": "3.12"}),
            ("job", "test", "matrix-exclude", [{"os": "windows-latest", "py": "3.12"}]),
            ("step", "test", t), ("step", "test", t, "if", None),
            ("step", "test", one), ("step", "test", one, "fails-job"), ("step", "test", one, "if", "always()"),
            ("step", "test", two), ("step", "test", two, "fails-job"), ("step", "test", two, "if", None),
            ("step", "test", lint), ("step", "test", lint, "fails-job"), ("step", "test", lint, "if", None),
            ("step", "test", lint2), ("step", "test", lint2, "fails-job"), ("step", "test", lint2, "if", None),
            ("job", "call"), ("job", "call", "fails-run"), ("job", "call", "if", None), ("job", "call", "uses", "./.github/workflows/reuse.yml"),
        ]
        expected += [("defaults-shell", None)] + [("job", j, "defaults-shell", None) for j in ("lint", "test", "call")]
        expected += [(*e, "shell", None) for e in list(expected) if e[0] == "step" and len(e) == 3]
        self.assertEqual(wf(FULL).checks, frozenset(ident(*e) for e in expected))

    def test_an_event_as_a_string_a_list_and_a_schedule(self):
        self.assertIn(ident("on", "push", {}), wf(CLEAN).checks)
        two = wf(CLEAN.replace("on: push", "on: [push, workflow_dispatch]")).checks
        self.assertTrue({ident("on", "push", {}), ident("on", "workflow_dispatch", {})} <= two)
        cron = wf(CLEAN.replace("on: push", "on:\n  schedule:\n    - cron: '0 0 * * *'")).checks
        self.assertIn(ident("on", "schedule", [{"cron": "0 0 * * *"}]), cron)

    def test_a_condition_is_kept_exactly(self):
        w = steps_of("- run: x", "  if: ${{ a }}  &&   ${{ b }}")
        self.assertIn(ident("step", "j", ["run", run_hash("x"), 1], "if", "${{ a }}  &&   ${{ b }}"), w.checks)

    def test_any_change_to_a_condition_is_a_loss(self):
        base = steps_of("- run: x", "  if: github.event.label.name == 'needs review'").checks
        for changed in ("  if: github.event.label.name == 'needs  review'", "  if: ${{ github.event.label.name == 'needs review' }}",
                        "  if: \" ${{ github.event.label.name == 'needs review' }}\""):
            with self.subTest(changed=changed):
                self.assertTrue(base - steps_of("- run: x", changed).checks)

    def test_no_condition_differs_from_a_dash_or_an_empty_expression(self):
        none = steps_of("- run: x").checks
        for given in ("  if: '-'", "  if: ${{ }}"):
            with self.subTest(given=given):
                self.assertTrue(none - steps_of("- run: x", given).checks)

    def test_a_decoy_step_cannot_stand_in_for_an_unhooked_one(self):
        base = steps_of("- name: test", "  run: pytest").checks
        for head in (("- name: test", "  run: pytest", "  if: 'false'", "- name: test if -", "  run: 'true'"),
                     ("- name: test", "  run: pytest", "  continue-on-error: true", "- name: test fails-job", "  run: 'true'")):
            with self.subTest(head=head):
                self.assertTrue(base - steps_of(*head).checks)

    def test_a_second_step_of_a_label_cannot_be_named_into_its_place(self):
        base = steps_of("- run: x", "- run: x").checks
        self.assertTrue(base - steps_of("- run: x", "- name: 'x#2'", "  run: x").checks)
        base = steps_of("- name: a", "  run: 1", "- name: a", "  run: 2").checks
        self.assertTrue(base - steps_of("- name: a", "  run: 1", "- name: 'a#2'", "  run: 2").checks)

    def test_a_shell_is_a_check_at_the_workflow_the_job_and_the_step(self):
        step = steps_of("- run: x", "  shell: bash {0}").checks
        self.assertIn(ident("step", "j", ["run", run_hash("x"), 1], "shell", "bash {0}"), step)
        top = wf("on: push\npermissions: {}\ndefaults:\n  run:\n    shell: bash {0}\njobs:\n  j:\n    runs-on: x\n"
                 "    defaults:\n      run:\n        shell: sh {0}\n    steps:\n      - run: x\n").checks
        self.assertTrue({ident("defaults-shell", "bash {0}"), ident("job", "j", "defaults-shell", "sh {0}")} <= top)

    def test_adding_a_shell_at_any_level_is_a_loss(self):
        base = steps_of("- run: a").checks
        self.assertTrue(base - steps_of("- run: a", "  shell: bash {0} || true").checks)
        top = wf("on: push\npermissions: {}\ndefaults:\n  run:\n    shell: bash {0} || true\njobs:\n  j:\n    runs-on: x\n    steps:\n      - run: a\n").checks
        self.assertTrue(base - top)
        in_job = job(["- run: a"], extra="    defaults:\n      run:\n        shell: bash {0} || true\n", path=CI, top="permissions: {}\n").checks
        self.assertTrue(job(["- run: a"], path=CI, top="permissions: {}\n").checks - in_job)

    def test_continue_on_error_true_or_an_expression_drops_fails_job(self):
        label = ident("step", "j", ["run", run_hash("x"), 1], "fails-job")
        self.assertIn(label, steps_of("- run: x", "  continue-on-error: false").checks)
        self.assertNotIn(label, steps_of("- run: x", "  continue-on-error: true").checks)
        self.assertNotIn(label, steps_of("- run: x", "  continue-on-error: ${{ matrix.x }}").checks)
        self.assertNotIn(ident("job", "j", "fails-run"), job(["- run: x"], extra="    continue-on-error: true\n", path=CI).checks)

    def test_a_matrix_as_one_expression_and_a_matrix_without_exclude(self):
        expr = job(["- run: x"], extra="    strategy:\n      matrix: ${{ fromJSON(needs.a.outputs.m) }}\n", path=CI).checks
        self.assertIn(ident("job", "j", "matrix-expression", "${{ fromJSON(needs.a.outputs.m) }}"), expr)
        plain = job(["- run: x"], extra="    strategy:\n      matrix:\n        os: [a]\n", path=CI).checks
        self.assertIn(ident("job", "j", "matrix-exclude", []), plain)
        self.assertIn(ident("job", "j", "matrix", "os", "a"), plain)

    def test_runs_on_as_a_list(self):
        w = wf(CLEAN.replace("runs-on: ubuntu-latest", "runs-on: [self-hosted, linux]"))
        self.assertIn(ident("job", "b", "runs-on", ["self-hosted", "linux"]), w.checks)

    def test_the_facts(self):
        self.assertIn(ident("permissions", "-", "contents", "read"), wf(CLEAN).facts)
        self.assertIn(ident("permissions", "-", "absent"), wf(CLEAN.replace("permissions:\n  contents: read\n", "")).facts)
        self.assertIn(ident("permissions", "-", "all", "read-all"), wf(CLEAN.replace("permissions:\n  contents: read", "permissions: read-all")).facts)
        empty = wf(CLEAN.replace("permissions:\n  contents: read", "permissions: {}")).facts
        self.assertEqual(empty, (ident("set", 2, "-"),))
        jobs = wf(CLEAN.replace("    runs-on", "    permissions:\n      actions: read\n    environment: prod\n    runs-on")).facts
        self.assertIn(ident("permissions", "b", "actions", "read"), jobs)
        self.assertIn(ident("environment", "b", "prod"), jobs)

    def test_no_value_can_forge_a_line(self):
        forged = 'check [".github/workflows/x.yml","job","gone"]'
        texts = [
            CLEAN.replace("    runs-on", '    environment: "prod\\n' + forged.replace('"', '\\"') + '"\n    runs-on'),
            CLEAN.replace("contents: read", 'contents: "read\\n' + forged.replace('"', '\\"') + '"'),
            CLEAN.replace("      - run: make", '      - name: "a\\u2028b\\u0085c"\n        run: make'),
        ]
        for text in texts:
            with self.subTest(text=text):
                out = lines([wf(text, ONE), wf(text)])
                self.assertNotIn(forged, out)
                for line in out:
                    kind, _, body = line.partition(" ")
                    self.assertIn(kind, ("check", "fact", "refused"))
                    self.assertIsInstance(json.loads(body), list)
                    self.assertTrue(line.isascii(), line)
                self.assertEqual("\n".join(out).splitlines(), out)

    def test_lines_prints_each_kind_sorted(self):
        bad = wf(CLEAN.replace("on: push", "on: issue_comment"), ".github/workflows/z.yml")
        out = lines([wf(CLEAN), bad])
        self.assertEqual(out, sorted(out))
        self.assertIn(f"check {ident('workflow')}", out)
        self.assertIn(f"fact {ident('set', 2, '-')}", out)
        self.assertTrue(any(line.startswith('refused [".github/workflows/z.yml","on: ') for line in out), out)

    def test_tree_reads_each_file_with_its_base_and_drops_a_deleted_one(self):
        files = {CI: CLEAN, ONE: CLEAN}
        base = {CI: CLEAN.replace("contents: read", "contents: write"), ".github/workflows/gone.yml": CLEAN}
        got = {w.path: (w.set, w.why) for w in tree("r", files, base, RULES)}
        self.assertEqual(got, {CI: (1, "base-writes"), ONE: (1, "listed")})


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "verify.workflows", *args], cwd=SKILL, capture_output=True, text=True, timeout=60)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.root = self.dir / "head"
        (self.root / ".github" / "workflows").mkdir(parents=True)
        (self.root / ".github" / "workflows" / "ci.yml").write_text(CLEAN, encoding="utf-8")
        self.constants = self.dir / "constants.json"
        self.constants.write_text(json.dumps(CONSTANTS), encoding="utf-8")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_clean_tree_prints_the_librarys_lines_and_exits_0(self):
        r = self.run_cli("--repo", "r", "--root", str(self.root), "--constants", str(self.constants))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), lines(tree("r", {CI: CLEAN}, {}, RULES)))

    def test_a_refused_file_exits_1_and_a_yaml_extension_is_read(self):
        (self.root / ".github" / "workflows" / "x.yaml").write_text(CLEAN.replace("on: push", "on: issue_comment"), encoding="utf-8")
        r = self.run_cli("--repo", "r", "--root", str(self.root), "--constants", str(self.constants))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('refused [".github/workflows/x.yaml","on: ', r.stdout)

    def test_a_file_that_is_not_utf8(self):
        (self.root / ".github" / "workflows" / "x.yml").write_bytes(b"on: push\nname: \xff\n")
        r = self.run_cli("--repo", "r", "--root", str(self.root), "--constants", str(self.constants))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('refused [".github/workflows/x.yml","line 0: not UTF-8"]', r.stdout)

    def test_base_changes_the_set(self):
        base = self.dir / "base"
        (base / ".github" / "workflows").mkdir(parents=True)
        (base / ".github" / "workflows" / "ci.yml").write_text(CLEAN.replace("contents: read", "contents: write"), encoding="utf-8")
        r = self.run_cli("--repo", "r", "--root", str(self.root), "--base", str(base), "--constants", str(self.constants))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"fact {ident('set', 1, 'base-writes')}", r.stdout.splitlines())

    def test_inputs_that_cannot_be_read_exit_2(self):
        self.assertEqual(self.run_cli("--repo", "r", "--root", str(self.dir / "none"), "--constants", str(self.constants)).returncode, 2)
        self.constants.write_text("{", encoding="utf-8")
        self.assertEqual(self.run_cli("--repo", "r", "--root", str(self.root), "--constants", str(self.constants)).returncode, 2)
        self.constants.write_text(json.dumps({"expression_allow": []}), encoding="utf-8")
        self.assertEqual(self.run_cli("--repo", "r", "--root", str(self.root), "--constants", str(self.constants)).returncode, 2)


if __name__ == "__main__":
    unittest.main()
