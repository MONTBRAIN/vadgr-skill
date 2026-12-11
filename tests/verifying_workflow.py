"""The check of the verifying workflow's file: each rule of its data flow, by a short name.

A test module, not set one: no job runs it. The offline tests, the live driver and a reviewer run
this one definition of the rules. Each file is read with the enumerator's own reader, so the check
reads the text as the enumerator does.

    python tests/verifying_workflow.py --folder DIR     prints check(); exit 0, or 1 when it names anything

DIR is a repository's root: the files read are DIR/.github/workflows/*.yml and *.yaml.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
if str(HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[1]))

from verify.cells import blob  # noqa: E402
from verify.closure import ROOT, Allow, File, closure  # noqa: E402
from verify.workflow_yaml import Refused, load  # noqa: E402
from verify.workflows import Rules, fold, read  # noqa: E402

PATH = ".github/workflows/verify.yml"
SKILL = "MONTBRAIN/vadgr-skill"
OWNER = "MONTBRAIN"
REPO = "vadgr-docs"
LIVE = HERE.parent / "live_constants.json"
EXPRESSIONS = ["github.repository", "github.run_id", "github.run_attempt", "runner.temp", "runner.os"]
# The three entries the file needs in the constants, beyond the live ones.
ENTRIES = {"script_env": ["ARTIFACT_SHA"], "script_modules": ["verify.fetch", "verify.compute", "verify.act"]}
ACTIONS = {"actions/checkout": "checkout", "actions/setup-python": "setup", "actions/download-artifact": "download",
           "actions/create-github-app-token": "token", "actions/upload-artifact": "upload"}
COMMIT = re.compile(r"[0-9a-f]{40}")


def _expr(inner: str) -> str:
    return "${{ " + inner + " }}"


def _output(step: str, name: str) -> str:
    return _expr(f"steps.{step}.outputs.{name}")


TEMP = _expr("runner.temp")
INTO = '>> "$GITHUB_OUTPUT"'
TOKEN = _output("token", "token")
JOBS = ("fetch", "compute", "act")
NEEDS = {"fetch": [], "compute": ["fetch"], "act": ["compute"]}
CONDITIONS = {"fetch": None, "compute": "needs.fetch.outputs.record != ''", "act": "needs.compute.outputs.decision != ''"}
TIMEOUTS = {"fetch": "25", "compute": "10", "act": "15"}
ENVIRONMENTS = {"fetch": "read", "compute": None, "act": "merge"}
REFS = {"fetch": None, "compute": _expr("needs.fetch.outputs.skill"), "act": _expr("needs.compute.outputs.skill")}
APPS = {"fetch": "READER", "act": "RELEASE"}
LAYOUT = {"fetch": ["checkout", "setup", "token", "entry", "upload"],
          "compute": ["checkout", "setup", "download", "entry", "upload"],
          "act": ["checkout", "setup", "download", "token", "entry"]}
COMMANDS = {
    "fetch": 'python -B -m verify.fetch --store "$RUNNER_TEMP/store" ' + INTO,
    "compute": ('python -B -m verify.compute --store "$RUNNER_TEMP/store" --record "$ARTIFACT_SHA" '
                '--out "$RUNNER_TEMP/decision.json" ' + INTO),
    "act": 'python -B -m verify.act --decision "$RUNNER_TEMP/decision/decision.json" --sha "$ARTIFACT_SHA"',
}
SHA_OF = {"compute": _expr("needs.fetch.outputs.record"), "act": _expr("needs.compute.outputs.decision")}
ENV = {"fetch": {"GH_TOKEN": TOKEN}, "compute": {"ARTIFACT_SHA": SHA_OF["compute"]},
       "act": {"GH_TOKEN": TOKEN, "ARTIFACT_SHA": SHA_OF["act"]}}
DOWNLOADS = {"fetch": [], "compute": [["store", TEMP + "/store"]], "act": [["decision", TEMP + "/decision"]]}
UPLOADS = {"fetch": [["store", TEMP + "/store", "steps.fetch.outputs.record != ''"]],
           "compute": [["decision", TEMP + "/decision.json", None]], "act": []}
WITH = {"checkout": {"repository", "persist-credentials"}, "setup": {"python-version"},
        "token": {"client-id", "private-key", "owner"}, "download": {"name", "path"},
        "upload": {"name", "path", "retention-days", "if-no-files-found"}}
STEP_KEYS = {"checkout": {"uses", "with"}, "setup": {"uses", "with"}, "download": {"uses", "with"},
             "token": {"id", "uses", "with"}, "upload": {"uses", "with", "if"}, "entry": {"id", "shell", "env", "run"}}
JOB_KEYS = {"fetch": {"runs-on", "timeout-minutes", "environment", "outputs", "steps"},
            "compute": {"needs", "if", "runs-on", "timeout-minutes", "outputs", "steps"},
            "act": {"needs", "if", "runs-on", "timeout-minutes", "environment", "steps"}}
TOP_KEYS = {"name", "on", "permissions", "concurrency", "jobs"}
# Keys whose own rule names them, so the jobs rule leaves them alone.
OWN_RULE = {"env", "permissions", "concurrency", "environment", "with", "continue-on-error"}
KEYS_OR_VARS = re.compile(r"\b(?:secrets|vars)\b|\bgithub\s*(?:\.\s*token\b|\[)", re.I)
THE_TOKEN = re.compile(r"\bsteps\s*(?:\.\s*token\b|\[)", re.I)


def _canon(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True)


def _map(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _kind(step) -> str:
    if not isinstance(step, dict):
        return "other"
    uses = step.get("uses")
    if isinstance(uses, str):
        return ACTIONS.get(uses.partition("@")[0], "other")
    return "entry" if isinstance(step.get("run"), str) else "other"


def _with(step) -> dict:
    return {fold(k): v for k, v in _map(step.get("with")).items()}


def _strings(node, where: tuple = ()):
    """Every key and scalar of a document, each with where it stands."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield where + (k,), str(k)
            yield from _strings(v, where + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, where + (i,))
    elif isinstance(node, str):
        yield where, node


class _Check:
    def __init__(self, doc: dict):
        self.doc = doc
        self.out: list = []
        self.jobs = {j: job for j, job in _map(doc.get("jobs")).items() if isinstance(job, dict)}

    def say(self, rule: str, detail: str) -> None:
        line = f"{rule}: {detail}"
        if line not in self.out:
            self.out.append(line)

    def job(self, j: str) -> dict:
        return self.jobs.get(j, {})

    def steps(self, j: str) -> list:
        return [s if isinstance(s, dict) else {} for s in _list(self.job(j).get("steps"))]

    def entry(self, j: str):
        """The index of the job's entry step: the run step with the job's id, else its first run step."""
        runs = [i for i, s in enumerate(self.steps(j)) if _kind(s) == "entry"]
        named = [i for i in runs if self.steps(j)[i].get("id") == j]
        return (named or runs or [None])[0]

    def run(self) -> list:
        for rule in (self.triggers, self.layout, self.act_if, self.act_sha, self.entries, self.checkouts,
                     self.environments, self.app_keys, self.token_steps, self.artifacts, self.with_keys,
                     self.concurrency, self.permissions, self.time_outs, self.runner):
            rule()
        return self.out

    def triggers(self) -> None:
        on = self.doc.get("on")
        if on != {"schedule": [{"cron": "*/30 * * * *"}], "workflow_dispatch": None}:
            self.say("triggers", f"the file starts on {_canon(on)}")

    def layout(self) -> None:
        if self.doc.get("name") != "verify":
            self.say("jobs", f"the file is named {_canon(self.doc.get('name'))}")
        for k in self.doc:
            if k not in TOP_KEYS | OWN_RULE:
                self.say("jobs", f"a top key {k}")
        names = list(_map(self.doc.get("jobs")))
        if sorted(names) != sorted(JOBS) or len(self.jobs) != len(names):
            self.say("jobs", f"the jobs are {_canon(names)}")
        for j, job in self.jobs.items():
            for k in job:
                if k in ("continue-on-error", "container", "services", "uses"):
                    self.say("jobs", f"job {j} has {k}")
                elif k not in JOB_KEYS.get(j, set()) | OWN_RULE:
                    self.say("jobs", f"job {j} has the key {k}")
            given = job.get("needs")
            given = [given] if isinstance(given, str) else given if given is not None else []
            if given != NEEDS.get(j, []):
                self.say("jobs", f"job {j} needs {_canon(given)}")
            kinds = [_kind(s) for s in self.steps(j)]
            if kinds != LAYOUT.get(j):
                self.say("jobs", f"job {j} has the steps {_canon(kinds)}")
            for i, s in enumerate(self.steps(j)):
                kind = _kind(s)
                for k in s:
                    if k == "continue-on-error":
                        self.say("jobs", f"job {j} step {i} has continue-on-error")
                    elif k not in STEP_KEYS.get(kind, set()) | OWN_RULE:
                        self.say("jobs", f"job {j} step {i} has the key {k}")
            entry = self.entry(j)
            if j == "act" and (entry is None or self.steps(j)[entry].get("id") != "act"):
                self.say("jobs", "act's entry step is not the step act")

    def act_if(self) -> None:
        for j in ("compute", "act"):
            if self.job(j).get("if") != CONDITIONS[j]:
                self.say("act-if", f"job {j} runs on {_canon(self.job(j).get('if'))}")
        if _map(self.job("compute").get("outputs")).get("decision") != _output("compute", "decision"):
            self.say("act-if", "compute's output decision is not the step compute's")
        named = [s for s in self.steps("compute") if s.get("id") == "compute"]
        run = named[0].get("run") if named else None
        if not isinstance(run, str) or " -m verify.compute " not in run or not run.endswith(" " + INTO):
            self.say("act-if", "the step compute does not run verify.compute into the job's outputs")

    def act_sha(self) -> None:
        for j, job in self.jobs.items():
            for i, s in enumerate(self.steps(j)):
                if isinstance(s.get("run"), str) and "${{" in s["run"]:
                    self.say("act-sha", f"job {j} step {i} has an expression in its run text")
        entry = self.entry("act")
        step = self.steps("act")[entry] if entry is not None else {}
        if step.get("run") != COMMANDS["act"]:
            self.say("act-sha", "act's entry step runs another command")
        env = _map(step.get("env"))
        if env.get("ARTIFACT_SHA") != SHA_OF["act"]:
            self.say("act-sha", f"act's ARTIFACT_SHA is {_canon(env.get('ARTIFACT_SHA'))}")
        if set(env) != set(ENV["act"]):
            self.say("act-sha", f"act's entry env holds {_canon(sorted(env))}")

    def entries(self) -> None:
        for j in ("fetch", "compute"):
            named = [s for s in self.steps(j) if s.get("id") == j and _kind(s) == "entry"]
            if not named:
                self.say("entry", f"no run step {j}")
                continue
            if named[0].get("run") != COMMANDS[j]:
                self.say("entry", f"the step {j} runs another command")
            if named[0].get("env") != ENV[j]:
                self.say("entry", f"the step {j} has the env {_canon(named[0].get('env'))}")
        if _map(self.job("fetch").get("outputs")) != {"record": _output("fetch", "record"), "skill": _output("fetch", "skill")}:
            self.say("entry", "fetch's outputs are not record and skill of the step fetch")
        outputs = {k: v for k, v in _map(self.job("compute").get("outputs")).items() if k != "decision"}
        if outputs != {"skill": _output("compute", "skill")}:
            self.say("entry", "compute's outputs are not decision and skill of the step compute")

    def checkouts(self) -> None:
        for j in self.jobs:
            at = [i for i, s in enumerate(self.steps(j)) if _kind(s) == "checkout"]
            if at != [0]:
                self.say("checkout-ref", f"job {j} checks out at the steps {_canon(at)}")
            for i in at:
                given = _with(self.steps(j)[i])
                if given.get("repository") != SKILL:
                    self.say("checkout-ref", f"job {j} checks out {_canon(given.get('repository'))}")
                if given.get("persist-credentials") != "false":
                    self.say("checkout-ref", f"job {j} keeps its credentials")
                if given.get("ref") != REFS.get(j):
                    self.say("checkout-ref", f"job {j} checks out the ref {_canon(given.get('ref'))}")

    def environments(self) -> None:
        for j, job in self.jobs.items():
            env = job.get("environment")
            if env is not None and (not isinstance(env, str) or "${{" in env):
                self.say("merge-environment", f"job {j} names its environment as {_canon(env)}")
            elif env != ENVIRONMENTS.get(j):
                self.say("merge-environment", f"job {j} names the environment {_canon(env)}")

    def app_keys(self) -> None:
        allowed = {}
        for j, app in APPS.items():
            for i, s in enumerate(self.steps(j)):
                if _kind(s) != "token":
                    continue
                for k, v in _map(s.get("with")).items():
                    allowed[("jobs", j, "steps", i, "with", k)] = {"client-id": _expr(f"vars.{app}_APP_CLIENT_ID"),
                                                                   "private-key": _expr(f"secrets.{app}_APP_KEY")}.get(fold(k))
                given = _with(s)
                if given.get("client-id") != _expr(f"vars.{app}_APP_CLIENT_ID") or \
                        given.get("private-key") != _expr(f"secrets.{app}_APP_KEY"):
                    self.say("app-keys", f"job {j}'s token step is not the {app.lower()} app's")
                if given.get("owner") != OWNER:
                    self.say("app-keys", f"job {j}'s token step has the owner {_canon(given.get('owner'))}")
        for where, value in _strings(self.doc):
            if KEYS_OR_VARS.search(value) and allowed.get(where) != value:
                self.say("app-keys", f"a secret, a variable or the job's token at {_canon(list(where))}")

    def token_steps(self) -> None:
        if "env" in self.doc:
            self.say("token-step", "a top env")
        allowed = set()
        for j, job in self.jobs.items():
            if "env" in job:
                self.say("token-step", f"job {j} has an env")
            steps = self.steps(j)
            tokens = [i for i, s in enumerate(steps) if _kind(s) == "token"]
            entry = self.entry(j)
            if j not in APPS:
                if tokens:
                    self.say("token-step", f"job {j} has a token step")
            elif len(tokens) != 1 or steps[tokens[0]].get("id") != "token" or entry != tokens[0] + 1 or \
                    any(_kind(s) in ("checkout", "setup", "download") for s in steps[tokens[0]:]):
                self.say("token-step", f"job {j}'s token step is not the one step right before its entry step")
            if j == "act" and entry != len(steps) - 1:
                self.say("token-step", "act's entry step is not its last step")
            for i, s in enumerate(steps):
                env = s.get("env")
                if env is not None and (i != entry or j not in JOBS):
                    self.say("token-step", f"job {j} step {i} has an env")
                if "GH_TOKEN" in _map(env) and (j not in APPS or i != entry):
                    self.say("token-step", f"job {j} step {i} holds GH_TOKEN")
            if j in APPS and entry is not None:
                if _map(steps[entry].get("env")).get("GH_TOKEN") != TOKEN:
                    self.say("token-step", f"job {j}'s GH_TOKEN is not the token step's output")
                allowed.add(("jobs", j, "steps", entry, "env", "GH_TOKEN"))
        for where, value in _strings(self.doc):
            if THE_TOKEN.search(value) and not (where in allowed and value == TOKEN):
                self.say("token-step", f"the token at {_canon(list(where))}")

    def artifacts(self) -> None:
        for j in self.jobs:
            downloads, uploads = [], []
            for s in self.steps(j):
                given = _with(s)
                if _kind(s) == "download":
                    downloads.append([given.get("name"), given.get("path")])
                elif _kind(s) == "upload":
                    uploads.append([given.get("name"), given.get("path"), s.get("if")])
                    if given.get("retention-days") != "1" or given.get("if-no-files-found") != "error":
                        self.say("artifacts", f"job {j} uploads {_canon(given.get('name'))} for "
                                              f"{_canon(given.get('retention-days'))} days, "
                                              f"if no files: {_canon(given.get('if-no-files-found'))}")
            if downloads != DOWNLOADS.get(j, []):
                self.say("artifacts", f"job {j} downloads {_canon(downloads)}")
            if uploads != UPLOADS.get(j, []):
                self.say("artifacts", f"job {j} uploads {_canon(uploads)}")

    def with_keys(self) -> None:
        for j in self.jobs:
            for i, s in enumerate(self.steps(j)):
                kind = _kind(s)
                want = WITH.get(kind, set()) | ({"ref"} if kind == "checkout" and REFS.get(j) else set())
                given = s.get("with")
                if given is None and not want:
                    continue
                if not isinstance(given, dict) or set(_with(s)) != want:
                    self.say("with-keys", f"job {j} step {i} has the inputs {_canon(sorted(_map(given)))}")

    def concurrency(self) -> None:
        if self.doc.get("concurrency") != {"group": "verify", "cancel-in-progress": "false"}:
            self.say("concurrency", f"the file's concurrency is {_canon(self.doc.get('concurrency'))}")
        for j, job in self.jobs.items():
            if "concurrency" in job:
                self.say("concurrency", f"job {j} has a concurrency")

    def permissions(self) -> None:
        if "permissions" not in self.doc or self.doc["permissions"] != {}:
            self.say("permissions", f"the file's permissions are {_canon(self.doc.get('permissions'))}")
        for j, job in self.jobs.items():
            if "permissions" in job:
                self.say("permissions", f"job {j} has permissions")

    def time_outs(self) -> None:
        for j in JOBS:
            if self.job(j).get("timeout-minutes") != TIMEOUTS[j]:
                self.say("time-outs", f"job {j} times out after {_canon(self.job(j).get('timeout-minutes'))}")

    def runner(self) -> None:
        for j, job in self.jobs.items():
            if job.get("runs-on") != "ubuntu-24.04":
                self.say("runner", f"job {j} runs on {_canon(job.get('runs-on'))}")
            steps = self.steps(j)
            entry = self.entry(j)
            setups = [i for i, s in enumerate(steps) if _kind(s) == "setup"]
            if not setups or entry is None or setups[0] > entry:
                self.say("runner", f"job {j} sets up no interpreter before its entry step")
            for i in setups:
                if _with(steps[i]).get("python-version") != "3.12":
                    self.say("runner", f"job {j} sets up {_canon(_with(steps[i]).get('python-version'))}")
            for i, s in enumerate(steps):
                if _kind(s) == "entry" and s.get("shell") != "bash":
                    self.say("runner", f"job {j} step {i} runs in {_canon(s.get('shell'))}")


def _text(data):
    return data.decode("utf-8") if isinstance(data, bytes) else data


def _own_constants(doc: dict) -> dict:
    """The constants when none are given: the live script constants with the three entries, and each
    allowed action at the one commit the file names for it."""
    live = json.loads(LIVE.read_text(encoding="utf-8"))
    pins = {}
    for job in _map(doc.get("jobs")).values():
        for s in _list(_map(job).get("steps")):
            name, _, ref = str(_map(s).get("uses") or "").partition("@")
            if name in ACTIONS and COMMIT.fullmatch(ref):
                pins.setdefault(name, ref)
    return {**live, "expression_allow": EXPRESSIONS, "action_allow": pins, "set_two_environments": [],
            "set_one_workflows": {REPO: [PATH]},
            **{k: live.get(k, []) + v for k, v in ENTRIES.items()}}


def _set_one(text: str, doc: dict, constants: dict) -> list:
    out = []
    try:
        rules, allow, python = Rules.of(constants), Allow.of(constants), constants["python"]
    except (KeyError, TypeError, ValueError) as e:
        return [f"set-one: the constants cannot be read: {e}"]
    w = read(REPO, PATH, text, None, rules)
    if w.set != 1:
        out.append(f"set-one: the enumerator reads the file as set {w.set}")
    out += [f"set-one: {r}" for r in w.refused]
    data = text.encode("utf-8")
    found = closure({PATH: File("100644", data, blob(data))}, {PATH: ROOT}, {PATH: doc}, python, allow)
    out += [f"set-one: {path}: {why}" for path, why in found.refused]
    return out


def _others(files: dict) -> list:
    out = []
    for path, data in sorted(files.items()):
        if path == PATH:
            continue
        try:
            doc = load(_text(data))
        except (Refused, UnicodeDecodeError, RecursionError, MemoryError) as e:
            out.append(f"merge-environment: {path} cannot be read, so it may name merge: {e}")
            continue
        for j, job in _map(doc.get("jobs")).items():
            env = _map(job).get("environment")
            name = env.get("name") if isinstance(env, dict) else env
            if env is not None and not isinstance(name, str):
                out.append(f"merge-environment: {path} job {j} names an environment that cannot be read")
            elif isinstance(name, str) and (fold(name).strip() == "merge" or "${{" in name):
                out.append(f"merge-environment: {path} job {j} names the environment {_canon(name)}")
    return out


def check(files: dict, constants: dict | None = None) -> list:
    """Every workflow file of the repository, {path: text}: one string per rule the text breaks,
    each "<short name>: <detail>"; [] passes. constants: the control constants with the three
    entries; when None, the file's own pins and the live script constants with the entries."""
    others = _others(files)
    if PATH not in files:
        return [f"set-one: no {PATH}"] + others
    try:
        text = _text(files[PATH])
        doc = load(text)
    except (Refused, UnicodeDecodeError, RecursionError, MemoryError) as e:
        return [f"set-one: {PATH} cannot be read: {e}"] + others
    out = _Check(doc).run()
    out += _set_one(text, doc, constants if constants is not None else _own_constants(doc))
    return out + others


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tests/verifying_workflow.py")
    parser.add_argument("--folder", required=True, help="a repository's root")
    args = parser.parse_args(argv)
    folder = Path(args.folder) / ".github" / "workflows"
    files = {f".github/workflows/{f.name}": f.read_bytes() for f in sorted(folder.iterdir())
             if f.is_file() and f.suffix in (".yml", ".yaml")} if folder.is_dir() else {}
    problems = check(files)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
