"""The check of the verifying workflow's file, over texts this module builds from small parts. The
parts together pass; each change a test makes to them is named by the rule it breaks. No test reads
a file of another repository or reaches a host."""

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import discard
from tests.verifying_workflow import PATH, SKILL, check
from verify.cells import blob
from verify.closure import ROOT, Allow, File, closure
from verify.workflow_yaml import load
from verify.workflows import Rules, read

HERE = Path(__file__).resolve()
SCRIPT = HERE.parent / "verifying_workflow.py"
REPO = "vadgr-docs"
OWNER = "MONTBRAIN"
PIN = "c" * 40
OTHER = ".github/workflows/other.yml"
ACTIONS = ("checkout", "setup-python", "upload-artifact", "download-artifact", "create-github-app-token")
CONSTANTS = {
    "expression_allow": ["github.repository", "github.run_id", "github.run_attempt", "runner.temp", "runner.os"],
    "action_allow": {f"actions/{a}": PIN for a in ACTIONS},
    "set_two_environments": [],
    "set_one_workflows": {REPO: [PATH]},
    "python": "3.12",
    "script_tools": ["gh", "git"],
    "script_env": ["GH_TOKEN"],
    "script_expressions": [],
    "script_modules": [],
    "set_one_code": {},
}
ENTRIES = {"script_env": ["GH_TOKEN", "ARTIFACT_SHA"], "script_modules": ["verify.fetch", "verify.compute", "verify.act"]}


# -- the parts -----------------------------------------------------------------------------------

def expr(inner: str) -> str:
    return "${{ " + inner + " }}"


def needs(job: str, name: str) -> str:
    return f"needs.{job}.outputs.{name}"


def output(step: str, name: str) -> str:
    return expr(f"steps.{step}.outputs.{name}")


def set_(name: str) -> str:
    return f"{name} != ''"


TEMP = expr("runner.temp")
INTO = '>> "$GITHUB_OUTPUT"'


def quoted(word: str) -> str:
    return f'"{word}"'


def action(name: str) -> str:
    return f"actions/{name}@{PIN}"


def command(module: str, *words: str) -> str:
    return " ".join(["python", "-B", "-m", f"verify.{module}", *words])


def checkout(ref: str | None = None) -> dict:
    given = {"repository": SKILL}
    if ref is not None:
        given["ref"] = expr(ref)
    given["persist-credentials"] = "false"
    return {"uses": action("checkout"), "with": given}


def setup() -> dict:
    return {"uses": action("setup-python"), "with": {"python-version": "3.12"}}


def token(app: str) -> dict:
    return {"id": "token", "uses": action("create-github-app-token"),
            "with": {"client-id": expr(f"vars.{app}_APP_CLIENT_ID"), "private-key": expr(f"secrets.{app}_APP_KEY"),
                     "owner": OWNER}}


def download(name: str, folder: str) -> dict:
    return {"uses": action("download-artifact"), "with": {"name": name, "path": f"{TEMP}/{folder}"}}


def upload(name: str, path: str, when: str | None = None) -> dict:
    step = {} if when is None else {"if": when}
    step.update({"uses": action("upload-artifact"),
                 "with": {"name": name, "path": f"{TEMP}/{path}", "retention-days": "1", "if-no-files-found": "error"}})
    return step


def entry(step: str, run: str, **env: str) -> dict:
    return {"id": step, "shell": "bash", "env": env, "run": run}


STORE = quoted("$RUNNER_TEMP/store")
SHA = quoted("$ARTIFACT_SHA")
TOKEN = output("token", "token")


def fetch_job() -> dict:
    return {"runs-on": "ubuntu-24.04", "timeout-minutes": "25", "environment": "read",
            "outputs": {"record": output("fetch", "record"), "skill": output("fetch", "skill")},
            "steps": [checkout(), setup(), token("READER"),
                      entry("fetch", command("fetch", "--store", STORE, INTO), GH_TOKEN=TOKEN),
                      upload("store", "store", set_("steps.fetch.outputs.record"))]}


def compute_job() -> dict:
    run = command("compute", "--store", STORE, "--record", SHA, "--out", quoted("$RUNNER_TEMP/decision.json"), INTO)
    return {"needs": "fetch", "if": set_(needs("fetch", "record")), "runs-on": "ubuntu-24.04", "timeout-minutes": "10",
            "outputs": {"decision": output("compute", "decision"), "skill": output("compute", "skill")},
            "steps": [checkout(needs("fetch", "skill")), setup(), download("store", "store"),
                      entry("compute", run, ARTIFACT_SHA=expr(needs("fetch", "record"))),
                      upload("decision", "decision.json")]}


def act_job() -> dict:
    run = command("act", "--decision", quoted("$RUNNER_TEMP/decision/decision.json"), "--sha", SHA)
    return {"needs": "compute", "if": set_(needs("compute", "decision")), "runs-on": "ubuntu-24.04",
            "timeout-minutes": "15", "environment": "merge",
            "steps": [checkout(needs("compute", "skill")), setup(), download("decision", "decision"), token("RELEASE"),
                      entry("act", run, GH_TOKEN=TOKEN, ARTIFACT_SHA=expr(needs("compute", "decision")))]}


def contract() -> dict:
    return {"name": "verify",
            "on": {"schedule": [{"cron": "*/30 * * * *"}], "workflow_dispatch": None},
            "permissions": {},
            "concurrency": {"group": "verify", "cancel-in-progress": "false"},
            "jobs": {"fetch": fetch_job(), "compute": compute_job(), "act": act_job()}}


def other_file(environment) -> dict:
    return {"on": "workflow_dispatch", "permissions": {},
            "jobs": {"other": {"runs-on": "ubuntu-24.04", "environment": environment, "steps": [{"run": "true"}]}}}


# -- the text of a part --------------------------------------------------------------------------

PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*(?: [A-Za-z0-9_./-]+)*")


def scalar(value: str) -> str:
    return value if PLAIN.fullmatch(value) and value not in ("null", "Null", "NULL") else json.dumps(value)


def emit(value, indent: int = 0) -> list:
    pad = " " * indent
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            if v is None:
                out.append(f"{pad}{k}:")
            elif isinstance(v, str):
                out.append(f"{pad}{k}: {scalar(v)}")
            elif not v:
                out.append(f"{pad}{k}: {'{}' if isinstance(v, dict) else '[]'}")
            else:
                out.append(f"{pad}{k}:")
                out += emit(v, indent + 2)
    else:
        for item in value:
            if isinstance(item, dict):
                inner = emit(item, indent + 2)
                out += [pad + "- " + inner[0][indent + 2:], *inner[1:]]
            else:
                out.append(f"{pad}- {scalar(item)}")
    return out


def text(doc: dict) -> str:
    return "\n".join(emit(doc)) + "\n"


def names(problems: list) -> set:
    return {p.split(": ", 1)[0] for p in problems}


def steps(doc: dict, job: str) -> list:
    return doc["jobs"][job]["steps"]


def step(doc: dict, job: str, what: str) -> dict:
    """The job's step whose id is what, else the first whose action's name holds it."""
    found = [s for s in steps(doc, job) if s.get("id") == what]
    return (found or [s for s in steps(doc, job) if what in s.get("uses", "").partition("@")[0].partition("/")[2]])[0]


def at(doc: dict, job: str, what: str) -> int:
    return steps(doc, job).index(step(doc, job, what))


class Case(unittest.TestCase):
    def passes(self, doc: dict, more: dict | None = None) -> None:
        self.assertEqual(check({PATH: text(doc), **(more or {})}), [])

    def named(self, rule: str, change, more: dict | None = None) -> list:
        doc = contract()
        change(doc)
        found = check({PATH: text(doc), **(more or {})})
        self.assertIn(rule, names(found), found)
        return found

    def each(self, rule: str, changes: dict) -> None:
        for label, change in changes.items():
            with self.subTest(change=label):
                self.named(rule, change)


def put(node: dict, key: str, value) -> None:
    node[key] = value


def drop(node: dict, key: str) -> None:
    del node[key]


def merged_into(job: str, environment) -> callable:
    def change(doc):
        doc["jobs"]["act"].pop("environment")
        doc["jobs"][job]["environment"] = environment
    return change


def fourth_job(doc: dict) -> None:
    doc["jobs"]["more"] = {"runs-on": "ubuntu-24.04", "environment": "merge", "steps": [{"run": "true"}]}


def token_first(doc: dict) -> None:
    moved = steps(doc, "act").pop(at(doc, "act", "token"))
    steps(doc, "act").insert(0, moved)


def token_before_download(doc: dict) -> None:
    moved = steps(doc, "act").pop(at(doc, "act", "token"))
    steps(doc, "act").insert(at(doc, "act", "download"), moved)


def this_repository(doc: dict) -> None:
    steps(doc, "act").insert(1, {"uses": action("checkout"),
                                 "with": {"repository": f"{OWNER}/{REPO}", "persist-credentials": "false"}})


def job_env(doc: dict) -> None:
    del step(doc, "act", "act")["env"]["GH_TOKEN"]
    doc["jobs"]["act"]["env"] = {"GH_TOKEN": TOKEN}


def group_into_act(doc: dict) -> None:
    doc["jobs"]["act"]["concurrency"] = doc.pop("concurrency")


def compute_without_redirection(doc: dict) -> None:
    s = step(doc, "compute", "compute")
    s["run"] = s["run"].replace(" " + INTO, "")


def act_sha_in_run(doc: dict) -> None:
    s = step(doc, "act", "act")
    s["run"] = s["run"].replace(SHA, expr(needs("compute", "decision")))


# -- the tests -----------------------------------------------------------------------------------

class ContractTests(Case):
    def test_the_parts_together_pass_with_and_without_the_constants(self):
        self.passes(contract())
        self.assertEqual(check({PATH: text(contract())}, {**CONSTANTS, **ENTRIES}), [])
        self.assertEqual(check({PATH: text(contract()).encode("utf-8")}), [])
        self.passes(contract(), {OTHER: text(other_file("read"))})

    def test_the_enumerator_reads_set_one_with_both_environments_and_no_permission(self):
        w = read(REPO, PATH, text(contract()), None, Rules.of(CONSTANTS))
        self.assertEqual((w.set, w.why, w.refused), (1, "listed", ()))
        facts = [json.loads(f) for f in w.facts]
        self.assertIn([PATH, "environment", "fetch", "read"], facts)
        self.assertIn([PATH, "environment", "act", "merge"], facts)
        self.assertEqual([f for f in facts if f[1] == "environment"], [[PATH, "environment", "act", "merge"],
                                                                        [PATH, "environment", "fetch", "read"]])
        self.assertEqual([f for f in facts if f[1] == "permissions"], [])

    def test_the_closure_refuses_nothing_with_the_three_entries_and_names_the_modules_and_the_name_without_them(self):
        data = text(contract()).encode("utf-8")
        files = {PATH: File("100644", data, blob(data))}

        def refused(constants):
            return closure(files, {PATH: ROOT}, {PATH: load(data.decode("utf-8"))}, "3.12", Allow.of(constants)).refused

        self.assertEqual(refused({**CONSTANTS, **ENTRIES}), [])
        without = " ".join(why for _, why in refused(CONSTANTS))
        for name in ("-m verify.fetch", "-m verify.compute", "-m verify.act", "ARTIFACT_SHA"):
            self.assertIn(name, without)
        self.assertNotIn("GH_TOKEN", without)

    def test_a_missing_or_unreadable_file_is_set_one_and_another_unreadable_file_is_merge_environment(self):
        self.assertEqual(names(check({})), {"set-one"})
        self.assertEqual(names(check({PATH: "on: [\n"})), {"set-one"})
        self.assertEqual(names(check({PATH: b"\xff"})), {"set-one"})
        self.assertEqual(names(check({PATH: text(contract()), OTHER: "jobs: &a\n"})), {"merge-environment"})
        self.assertEqual(names(check({PATH: text(contract()), OTHER: b"\xff"})), {"merge-environment"})

    def test_the_constants_given_are_the_rules_of_set_one(self):
        moved = {**CONSTANTS, **ENTRIES, "action_allow": {**CONSTANTS["action_allow"], "actions/checkout": "d" * 40}}
        self.assertEqual(names(check({PATH: text(contract())}, moved)), {"set-one"})
        self.assertEqual(names(check({PATH: text(contract())}, CONSTANTS)), {"set-one"})
        unlisted = {**CONSTANTS, **ENTRIES, "set_one_workflows": {REPO: []}}
        self.assertEqual(names(check({PATH: text(contract())}, unlisted)), {"set-one"})

    def test_without_constants_an_action_off_the_list_or_at_two_commits_is_set_one(self):
        def second_pin(doc):
            step(doc, "act", "checkout")["uses"] = "actions/checkout@" + "d" * 40

        def foreign(doc):
            step(doc, "act", "setup-python")["uses"] = "someone/setup-python@" + PIN

        def by_tag(doc):
            step(doc, "act", "setup-python")["uses"] = "actions/setup-python@v5"

        self.each("set-one", {"two commits": second_pin, "off the list": foreign, "a tag": by_tag})


class ActOnlyOnDecisionTests(Case):
    def test_act_runs_only_on_computes_decision_output(self):
        act = lambda doc: doc["jobs"]["act"]
        self.each("act-if", {
            "an if on fetch's record": lambda d: put(act(d), "if", set_(needs("fetch", "record"))),
            "always()": lambda d: put(act(d), "if", "always() && " + set_(needs("compute", "decision"))),
            "success()": lambda d: put(act(d), "if", "success() && " + set_(needs("compute", "decision"))),
            "no if": lambda d: drop(act(d), "if"),
            "the if inside an expression": lambda d: put(act(d), "if", expr(set_(needs("compute", "decision")))),
            "compute's decision from fetch": lambda d: put(d["jobs"]["compute"]["outputs"], "decision", output("fetch", "record")),
            "compute's decision from no step": lambda d: drop(d["jobs"]["compute"]["outputs"], "decision"),
            "no redirection": compute_without_redirection,
            "compute's step under another id": lambda d: put(step(d, "compute", "compute"), "id", "work"),
            "no compute if": lambda d: drop(d["jobs"]["compute"], "if"),
            "compute's if on skill": lambda d: put(d["jobs"]["compute"], "if", set_(needs("fetch", "skill"))),
        })

    def test_an_act_that_needs_fetch_too_is_named(self):
        self.named("jobs", lambda d: put(d["jobs"]["act"], "needs", ["compute", "fetch"]))
        self.named("jobs", lambda d: put(d["jobs"]["compute"], "needs", ["fetch", "act"]))
        self.passes({**contract(), "jobs": {**contract()["jobs"], "act": {**act_job(), "needs": ["compute"]}}})


class ShaTests(Case):
    def test_the_sha_is_computes_decision_in_one_env_name(self):
        act = lambda doc: step(doc, "act", "act")
        self.each("act-sha", {
            "from fetch's record": lambda d: put(act(d)["env"], "ARTIFACT_SHA", expr(needs("fetch", "record"))),
            "from compute's skill": lambda d: put(act(d)["env"], "ARTIFACT_SHA", expr(needs("compute", "skill"))),
            "in the run text": act_sha_in_run,
            "from another name": lambda d: put(act(d), "run", act(d)["run"].replace("$ARTIFACT_SHA", "$OTHER_SHA")),
            "no name": lambda d: drop(act(d)["env"], "ARTIFACT_SHA"),
            "another env name": lambda d: put(act(d)["env"], "MORE", "x"),
            "an expression in fetch's run": lambda d: put(step(d, "fetch", "fetch"), "run",
                                                          step(d, "fetch", "fetch")["run"].replace("$RUNNER_TEMP", TEMP)),
        })


class CheckoutTests(Case):
    def test_one_checkout_first_in_each_job_of_the_skill_at_the_skill_the_job_before_names(self):
        self.each("checkout-ref", {
            "no ref in act": lambda d: drop(step(d, "act", "checkout")["with"], "ref"),
            "no ref in compute": lambda d: drop(step(d, "compute", "checkout")["with"], "ref"),
            "act's ref from fetch": lambda d: put(step(d, "act", "checkout")["with"], "ref", expr(needs("fetch", "skill"))),
            "a ref in fetch": lambda d: put(step(d, "fetch", "checkout")["with"], "ref", "main"),
            "a pull request's ref": lambda d: put(step(d, "act", "checkout")["with"], "ref", "refs/pull/1/merge"),
            "this repository": this_repository,
            "another repository": lambda d: put(step(d, "compute", "checkout")["with"], "repository", f"{OWNER}/{REPO}"),
            "credentials kept": lambda d: put(step(d, "act", "checkout")["with"], "persist-credentials", "true"),
            "no persist-credentials": lambda d: drop(step(d, "fetch", "checkout")["with"], "persist-credentials"),
            "not first": lambda d: steps(d, "compute").insert(0, steps(d, "compute").pop(1)),
            "no checkout": lambda d: steps(d, "fetch").pop(0),
        })


class EnvironmentTests(Case):
    def test_only_act_names_merge_and_only_as_a_literal(self):
        self.each("merge-environment", {
            "merge on compute": merged_into("compute", "merge"),
            "merge on fetch": lambda d: put(d["jobs"]["fetch"], "environment", "merge"),
            "read on act": lambda d: put(d["jobs"]["act"], "environment", "read"),
            "read on compute": lambda d: put(d["jobs"]["compute"], "environment", "read"),
            "no environment on fetch": lambda d: drop(d["jobs"]["fetch"], "environment"),
            "a fourth job": fourth_job,
            "an expression": lambda d: put(d["jobs"]["act"], "environment", expr("'merge'")),
            "a mapping": lambda d: put(d["jobs"]["act"], "environment", {"name": "merge", "deployment": "false"}),
        })

    def test_another_file_may_name_read_but_not_merge(self):
        self.passes(contract(), {OTHER: text(other_file("read"))})
        for environment in ("merge", "Merge", {"name": "merge"}, expr("'merge'")):
            with self.subTest(environment=environment):
                self.named("merge-environment", lambda d: None, {OTHER: text(other_file(environment))})


class TokenTests(Case):
    def test_each_key_in_its_own_token_step_and_the_token_in_the_entry_step_only(self):
        compute_token = lambda d: steps(d, "compute").insert(3, token("READER"))
        self.each("app-keys", {
            "the release key in fetch": lambda d: put(step(d, "fetch", "token")["with"], "private-key", expr("secrets.RELEASE_APP_KEY")),
            "the release id in fetch": lambda d: put(step(d, "fetch", "token")["with"], "client-id", expr("vars.RELEASE_APP_CLIENT_ID")),
            "the reader key in act": lambda d: put(step(d, "act", "token")["with"], "private-key", expr("secrets.READER_APP_KEY")),
            "a secret in an env": lambda d: put(step(d, "compute", "compute")["env"], "KEY", expr("secrets.RELEASE_APP_KEY")),
            "another secret": lambda d: put(step(d, "act", "act")["env"], "GH_TOKEN", expr("secrets.GITHUB_TOKEN")),
            "another variable": lambda d: put(d["jobs"]["act"], "if", set_(needs("compute", "decision")) + " && vars.GO"),
            "github.token in an if": lambda d: put(step(d, "fetch", "upload"), "if", "github.token != ''"),
            "github.token as the token": lambda d: put(step(d, "act", "act")["env"], "GH_TOKEN", expr("github.token")),
            "github's token by index": lambda d: put(step(d, "act", "act")["env"], "GH_TOKEN", expr("github['token']")),
            "a secret in capitals": lambda d: put(step(d, "compute", "compute")["env"], "KEY", expr("SECRETS.X")),
            "a variable in capitals": lambda d: put(d["jobs"]["act"], "if", set_(needs("compute", "decision")) + " && VARS.GO"),
            "another owner": lambda d: put(step(d, "act", "token")["with"], "owner", "someone"),
            "a key in compute": compute_token,
        })
        self.each("token-step", {
            "a token step in compute": compute_token,
            "a job env": job_env,
            "a top env": lambda d: put(d, "env", {"GH_TOKEN": TOKEN}),
            "a top env with a plain value": lambda d: put(d, "env", {"X": "1"}),
            "a step between the token step and the entry step": lambda d: steps(d, "act").insert(
                at(d, "act", "act"), {"shell": "bash", "run": "true"}),
            "before the download": token_before_download,
            "first": token_first,
            "GH_TOKEN in compute": lambda d: put(step(d, "compute", "compute")["env"], "GH_TOKEN", TOKEN),
            "GH_TOKEN from github.token": lambda d: put(step(d, "act", "act")["env"], "GH_TOKEN", expr("github.token")),
            "the token in an upload": lambda d: put(step(d, "fetch", "upload")["with"], "token", TOKEN),
            "another id": lambda d: put(step(d, "act", "token"), "id", "app"),
            "the token by index in compute": lambda d: put(step(d, "compute", "compute")["env"], "T", expr("steps['token'].outputs.token")),
            "the token in capitals in an if": lambda d: put(step(d, "fetch", "upload"), "if", "STEPS.token.outputs.token != ''"),
            "an env on the checkout": lambda d: put(step(d, "act", "checkout"), "env", {"X": "1"}),
            "a step after act's entry": lambda d: steps(d, "act").append({"shell": "bash", "run": "true"}),
        })
        self.each("with-keys", {
            "repositories": lambda d: put(step(d, "act", "token")["with"], "repositories", "vadgr"),
            "a permission input": lambda d: put(step(d, "act", "token")["with"], "permission-contents", "write"),
        })


class ArtifactTests(Case):
    def test_act_downloads_exactly_what_compute_uploaded(self):
        self.each("artifacts", {
            "a second download in act": lambda d: steps(d, "act").insert(3, download("store", "store")),
            "store in act": lambda d: put(step(d, "act", "download")["with"], "name", "store"),
            "an upload under another name": lambda d: put(step(d, "compute", "upload")["with"], "name", "result"),
            "retention 2": lambda d: put(step(d, "compute", "upload")["with"], "retention-days", "2"),
            "no if on fetch's upload": lambda d: drop(step(d, "fetch", "upload"), "if"),
            "another if on fetch's upload": lambda d: put(step(d, "fetch", "upload"), "if", "always()"),
            "an upload in act": lambda d: steps(d, "act").append(upload("decision", "decision.json")),
            "no upload in compute": lambda d: steps(d, "compute").pop(),
            "a path outside runner.temp": lambda d: put(step(d, "act", "download")["with"], "path", "decision"),
            "files may be missing": lambda d: put(step(d, "fetch", "upload")["with"], "if-no-files-found", "warn"),
        })
        self.each("with-keys", {
            "a run id": lambda d: put(step(d, "act", "download")["with"], "run-id", "1"),
            "a token": lambda d: put(step(d, "compute", "download")["with"], "github-token", "x"),
            "no name": lambda d: drop(step(d, "act", "download")["with"], "name"),
            "a setup input": lambda d: put(step(d, "act", "setup-python")["with"], "cache", "pip"),
        })


class ConcurrencyTests(Case):
    def test_one_literal_group_at_the_top_that_cancels_nothing_in_progress(self):
        self.each("concurrency", {
            "none": lambda d: drop(d, "concurrency"),
            "true": lambda d: put(d["concurrency"], "cancel-in-progress", "true"),
            "no cancel-in-progress": lambda d: drop(d["concurrency"], "cancel-in-progress"),
            "a group per run": lambda d: put(d["concurrency"], "group", "verify-" + expr("github.run_id")),
            "another group": lambda d: put(d["concurrency"], "group", "other"),
            "a job group": lambda d: put(d["jobs"]["compute"], "concurrency", {"group": "verify", "cancel-in-progress": "false"}),
            "the group in act": group_into_act,
            "a bare name": lambda d: put(d, "concurrency", "verify"),
        })


class PermissionTests(Case):
    def test_no_permission_at_the_top_or_in_a_job(self):
        self.each("permissions", {
            "write-all": lambda d: put(d, "permissions", "write-all"),
            "contents read": lambda d: put(d, "permissions", {"contents": "read"}),
            "a job block": lambda d: put(d["jobs"]["act"], "permissions", {"contents": "write"}),
            "an empty job block": lambda d: put(d["jobs"]["fetch"], "permissions", {}),
            "no key": lambda d: drop(d, "permissions"),
        })

    def test_a_continue_on_error_and_another_trigger_are_named(self):
        self.each("jobs", {
            "on a job": lambda d: put(d["jobs"]["act"], "continue-on-error", "true"),
            "on a step": lambda d: put(step(d, "act", "act"), "continue-on-error", "true"),
            "on a fetch step": lambda d: put(step(d, "fetch", "checkout"), "continue-on-error", "false"),
        })
        self.each("triggers", {
            "pull_request": lambda d: put(d["on"], "pull_request", None),
            "dispatch inputs": lambda d: put(d["on"], "workflow_dispatch", {"inputs": {"x": {"type": "string"}}}),
            "another cron": lambda d: put(d["on"], "schedule", [{"cron": "*/5 * * * *"}]),
            "no schedule": lambda d: drop(d["on"], "schedule"),
            "a list": lambda d: put(d, "on", ["schedule", "workflow_dispatch"]),
        })


class OtherRuleTests(Case):
    def test_the_jobs_their_steps_and_the_files_name(self):
        self.each("jobs", {
            "another name": lambda d: put(d, "name", "check"),
            "a fourth job": fourth_job,
            "no compute": lambda d: drop(d["jobs"], "compute"),
            "a step more": lambda d: steps(d, "compute").insert(3, {"shell": "bash", "run": "true"}),
            "act with outputs": lambda d: put(d["jobs"]["act"], "outputs", {"x": output("act", "x")}),
            "a container": lambda d: put(d["jobs"]["fetch"], "container", "ubuntu"),
            "services": lambda d: put(d["jobs"]["fetch"], "services", {"db": {"image": "x"}}),
            "a strategy": lambda d: put(d["jobs"]["fetch"], "strategy", {"max-parallel": "1"}),
            "an if on act's entry": lambda d: put(step(d, "act", "act"), "if", "always()"),
            "fetch needs compute": lambda d: put(d["jobs"]["fetch"], "needs", "compute"),
            "a job with": lambda d: put(d["jobs"]["act"], "with", {"a": "b"}),
            "a top with": lambda d: put(d, "with", {"a": "b"}),
            "a top environment": lambda d: put(d, "environment", "read"),
            "a top continue-on-error": lambda d: put(d, "continue-on-error", "false"),
            "a step environment": lambda d: put(step(d, "act", "checkout"), "environment", "read"),
            "a step permissions": lambda d: put(step(d, "act", "setup"), "permissions", {}),
            "a step concurrency": lambda d: put(step(d, "fetch", "upload"), "concurrency", "verify"),
            "a top defaults": lambda d: put(d, "defaults", {"run": {"shell": "bash"}}),
            "a run-name": lambda d: put(d, "run-name", "verify"),
            "a job defaults": lambda d: put(d["jobs"]["act"], "defaults", {"run": {"working-directory": "x"}}),
            "a job name": lambda d: put(d["jobs"]["compute"], "name", "compute"),
            "a working directory on act's entry": lambda d: put(step(d, "act", "act"), "working-directory", "x"),
            "a name on fetch's entry": lambda d: put(step(d, "fetch", "fetch"), "name", "fetch"),
            "a time-out on compute's entry": lambda d: put(step(d, "compute", "compute"), "timeout-minutes", "5"),
            "an if on a checkout": lambda d: put(step(d, "act", "checkout"), "if", "always()"),
            "an if on a setup": lambda d: put(step(d, "compute", "setup"), "if", "always()"),
            "an if on a download": lambda d: put(step(d, "act", "download"), "if", "always()"),
            "an if on a token step": lambda d: put(step(d, "act", "token"), "if", "always()"),
            "an id on a checkout": lambda d: put(step(d, "fetch", "checkout"), "id", "co"),
            "an id on a setup": lambda d: put(step(d, "fetch", "setup"), "id", "py"),
            "an id on a download": lambda d: put(step(d, "compute", "download"), "id", "dl"),
            "an id on an upload": lambda d: put(step(d, "compute", "upload"), "id", "up"),
        })

    def test_a_key_with_its_own_rule_is_named_by_that_rule_alone(self):
        for rule, change in (("with-keys", lambda d: put(step(d, "act", "act"), "with", {"a": "b"})),
                             ("merge-environment", lambda d: put(d["jobs"]["compute"], "environment", "read")),
                             ("token-step", lambda d: put(step(d, "act", "checkout"), "env", {"X": "1"}))):
            with self.subTest(rule=rule):
                self.assertNotIn("jobs", names(self.named(rule, change)))

    def test_the_entry_steps_run_exactly_the_contracts_commands(self):
        self.each("entry", {
            "fetch's command": lambda d: put(step(d, "fetch", "fetch"), "run", step(d, "fetch", "fetch")["run"].replace("-B ", "")),
            "fetch without its redirection": lambda d: put(step(d, "fetch", "fetch"), "run",
                                                           step(d, "fetch", "fetch")["run"].replace(" " + INTO, "")),
            "compute without ARTIFACT_SHA": lambda d: drop(step(d, "compute", "compute")["env"], "ARTIFACT_SHA"),
            "compute's record from skill": lambda d: put(step(d, "compute", "compute")["env"], "ARTIFACT_SHA", expr(needs("fetch", "skill"))),
            "compute's command": lambda d: put(step(d, "compute", "compute"), "run", step(d, "compute", "compute")["run"].replace("--out", "--into")),
            "fetch's skill from another step": lambda d: put(d["jobs"]["fetch"]["outputs"], "skill", output("token", "skill")),
            "fetch's record from another step": lambda d: put(d["jobs"]["fetch"]["outputs"], "record", output("token", "record")),
            "compute's skill from another step": lambda d: put(d["jobs"]["compute"]["outputs"], "skill", output("fetch", "skill")),
            "fetch with another output": lambda d: put(d["jobs"]["fetch"]["outputs"], "more", output("fetch", "more")),
            "fetch's step under another id": lambda d: put(step(d, "fetch", "fetch"), "id", "read"),
        })

    def test_time_outs_and_runner(self):
        self.each("time-outs", {
            "fetch": lambda d: put(d["jobs"]["fetch"], "timeout-minutes", "60"),
            "compute": lambda d: drop(d["jobs"]["compute"], "timeout-minutes"),
            "act": lambda d: put(d["jobs"]["act"], "timeout-minutes", "30"),
        })
        self.each("runner", {
            "latest": lambda d: put(d["jobs"]["act"], "runs-on", "ubuntu-latest"),
            "another python": lambda d: put(step(d, "compute", "setup-python")["with"], "python-version", "3.13"),
            "no setup": lambda d: steps(d, "fetch").pop(1),
            "no shell": lambda d: drop(step(d, "act", "act"), "shell"),
            "another shell": lambda d: put(step(d, "fetch", "fetch"), "shell", "sh"),
        })

    def test_the_set_one_rules(self):
        self.each("set-one", {
            "a module off the tree": lambda d: put(step(d, "act", "act"), "run", "python -m pip install x"),
            "an unknown key": lambda d: put(d["jobs"]["act"], "colour", "red"),
        })


MUTANTS = {
    "drop act's if": ("act-if", lambda d: drop(d["jobs"]["act"], "if")),
    "act's if on fetch's record": ("act-if", lambda d: put(d["jobs"]["act"], "if", set_(needs("fetch", "record")))),
    "always() in act's if": ("act-if", lambda d: put(d["jobs"]["act"], "if", "always() && " + d["jobs"]["act"]["if"])),
    "drop compute's if": ("act-if", lambda d: drop(d["jobs"]["compute"], "if")),
    "compute's decision from fetch's record": ("act-if", lambda d: put(d["jobs"]["compute"]["outputs"], "decision",
                                                                       output("fetch", "record"))),
    "drop the redirection of compute": ("act-if", compute_without_redirection),
    "act's sha from fetch's record": ("act-sha", lambda d: put(step(d, "act", "act")["env"], "ARTIFACT_SHA",
                                                               expr(needs("fetch", "record")))),
    "the decision in act's run text": ("act-sha", act_sha_in_run),
    "drop act's checkout ref": ("checkout-ref", lambda d: drop(step(d, "act", "checkout")["with"], "ref")),
    "act's ref from fetch's skill": ("checkout-ref", lambda d: put(step(d, "act", "checkout")["with"], "ref",
                                                                   expr(needs("fetch", "skill")))),
    "persist-credentials true": ("checkout-ref", lambda d: put(step(d, "act", "checkout")["with"], "persist-credentials", "true")),
    "a checkout of this repository": ("checkout-ref", this_repository),
    "merge moved to compute": ("merge-environment", merged_into("compute", "merge")),
    "merge on a fourth job": ("merge-environment", fourth_job),
    "merge in another file": ("merge-environment", None),
    "act's environment as an expression": ("merge-environment", lambda d: put(d["jobs"]["act"], "environment", expr("'merge'"))),
    "GH_TOKEN in act's job env": ("token-step", job_env),
    "the release key in fetch's token step": ("app-keys", lambda d: put(step(d, "fetch", "token")["with"], "private-key",
                                                                        expr("secrets.RELEASE_APP_KEY"))),
    "act's token step before its checkout": ("token-step", token_first),
    "repositories in act's token step": ("with-keys", lambda d: put(step(d, "act", "token")["with"], "repositories", "vadgr")),
    "a download of store in act": ("artifacts", lambda d: steps(d, "act").insert(3, download("store", "store"))),
    "compute's upload renamed": ("artifacts", lambda d: put(step(d, "compute", "upload")["with"], "name", "result")),
    "retention-days 2": ("artifacts", lambda d: put(step(d, "fetch", "upload")["with"], "retention-days", "2")),
    "drop fetch's upload if": ("artifacts", lambda d: drop(step(d, "fetch", "upload"), "if")),
    "drop the top concurrency": ("concurrency", lambda d: drop(d, "concurrency")),
    "cancel-in-progress true": ("concurrency", lambda d: put(d["concurrency"], "cancel-in-progress", "true")),
    "a group per run": ("concurrency", lambda d: put(d["concurrency"], "group", "verify-" + expr("github.run_id"))),
    "the group in the act job": ("concurrency", group_into_act),
    "permissions write-all": ("permissions", lambda d: put(d, "permissions", "write-all")),
    "a job permissions block": ("permissions", lambda d: put(d["jobs"]["compute"], "permissions", {"contents": "read"})),
    "no permissions key": ("permissions", lambda d: drop(d, "permissions")),
    "deployment false in a mapping": ("merge-environment", lambda d: put(d["jobs"]["act"], "environment",
                                                                         {"name": "merge", "deployment": "false"})),
    "continue-on-error on act's step": ("jobs", lambda d: put(step(d, "act", "act"), "continue-on-error", "true")),
    "a pull_request trigger": ("triggers", lambda d: put(d["on"], "pull_request", None)),
    "an input to workflow_dispatch": ("triggers", lambda d: put(d["on"], "workflow_dispatch",
                                                                {"inputs": {"x": {"type": "string"}}})),
    "fetch's command changed": ("entry", lambda d: put(step(d, "fetch", "fetch"), "run",
                                                       step(d, "fetch", "fetch")["run"].replace("store", "data", 1))),
    "drop ARTIFACT_SHA from compute's env": ("entry", lambda d: drop(step(d, "compute", "compute")["env"], "ARTIFACT_SHA")),
    "fetch's skill from another step": ("entry", lambda d: put(d["jobs"]["fetch"]["outputs"], "skill", output("token", "skill"))),
}


class MutantTests(Case):
    def test_each_hand_mutant_is_named_by_the_rule_it_breaks(self):
        self.assertEqual(len(MUTANTS), 38)
        for label, (rule, change) in MUTANTS.items():
            with self.subTest(mutant=label):
                if change is None:
                    self.named(rule, lambda d: None, {OTHER: text(other_file("merge"))})
                else:
                    self.named(rule, change)

    def test_computes_decision_output_is_act_if_and_not_entry(self):
        found = self.named("act-if", MUTANTS["compute's decision from fetch's record"][1])
        self.assertNotIn("entry", names(found))


class CliTests(unittest.TestCase):
    def folder(self, files: dict) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(discard, root)
        for path, data in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(data, encoding="utf-8", newline="\n")
        return root

    def run_cli(self, root: Path) -> tuple[int, str]:
        r = subprocess.run([sys.executable, "-B", str(SCRIPT), "--folder", str(root)], capture_output=True, text=True,
                           timeout=300)
        return r.returncode, r.stdout

    def test_the_command_prints_check_and_exits_0_or_1(self):
        good = {PATH: text(contract()), OTHER: text(other_file("read")), ".github/workflows/notes.txt": "merge"}
        self.assertEqual(self.run_cli(self.folder(good)), (0, ""))
        broken = contract()
        drop(broken["jobs"]["act"], "if")
        files = {PATH: text(broken), ".github/workflows/more.yaml": text(other_file("merge"))}
        code, out = self.run_cli(self.folder(files))
        self.assertEqual(code, 1)
        self.assertEqual(out, "".join(p + "\n" for p in check(files)))
        self.assertTrue({"act-if", "merge-environment"} <= names(out.splitlines()))

    def test_a_folder_with_no_workflow_names_set_one(self):
        code, out = self.run_cli(self.folder({"README.md": "x"}))
        self.assertEqual(code, 1)
        self.assertEqual(names(out.splitlines()), {"set-one"})


if __name__ == "__main__":
    unittest.main()
