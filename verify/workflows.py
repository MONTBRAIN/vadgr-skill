"""The workflow enumerator: each file's set, the rules of that set, and the checks it enforces.

It reads files and parses them; it holds no token and runs nothing, so the verifying job's
compute step can run it over a pull request's files.
"""

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from verify.workflow_yaml import Refused, load

SET_TWO_TRIGGERS = frozenset({"push", "pull_request", "schedule", "workflow_dispatch"})
LEVELS = frozenset({"read", "write", "none"})
ALLS = frozenset({"read-all", "write-all"})
COMMIT = re.compile(r"[0-9a-f]{40}")
FOLDER = ".github/workflows/"
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
JDK_FILE = ("jdkfile", "jdk-file")
# The keys GitHub's workflow syntax reads; a file with any other is one GitHub refuses to run.
TOP_KEYS = frozenset({"name", "run-name", "on", "permissions", "env", "defaults", "concurrency", "jobs"})
JOB_KEYS = frozenset({"name", "permissions", "needs", "if", "runs-on", "snapshot", "environment", "concurrency", "outputs",
                      "env", "defaults", "steps", "timeout-minutes", "strategy", "continue-on-error", "container",
                      "services", "uses", "with", "secrets"})
STEP_KEYS = frozenset({"id", "if", "name", "uses", "run", "working-directory", "shell", "with", "env",
                       "continue-on-error", "timeout-minutes"})


def _strings(value) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("a list of strings is expected")
    return value


@dataclass(frozen=True)
class Rules:
    expressions: frozenset
    actions: dict
    environments: frozenset
    set_one: dict

    @classmethod
    def of(cls, constants: dict) -> "Rules":
        try:
            expressions = frozenset(_strings(constants["expression_allow"]))
            actions = constants["action_allow"]
            environments = frozenset(_strings(constants["set_two_environments"]))
            listed = constants["set_one_workflows"]
            if not isinstance(actions, dict) or not isinstance(listed, dict):
                raise ValueError("a mapping is expected")
            set_one = {repo: frozenset(_strings(paths)) for repo, paths in listed.items()}
        except (KeyError, TypeError) as e:
            raise ValueError(f"constants: {e}") from None
        for action, pin in actions.items():
            if not isinstance(pin, str) or not COMMIT.fullmatch(pin):
                raise ValueError(f"constants: {action} is not pinned by a commit")
        return cls(expressions, dict(actions), environments, set_one)


@dataclass(frozen=True)
class Workflow:
    path: str
    set: int
    why: str
    checks: frozenset
    facts: tuple
    refused: tuple


class _Shape(Exception):
    def __init__(self, key: str, reason: str):
        super().__init__(f"{key}: {reason}")


def _text(data):
    if isinstance(data, bytes):
        return data.decode("utf-8")
    return data


def _may_write(p) -> bool:
    """Whether a permissions value can grant a write: anything that is not plainly read or none."""
    if p is None or p == {}:
        return False
    if isinstance(p, str):
        return p != "read-all"
    if isinstance(p, dict):
        return any(v not in ("read", "none") for v in p.values())
    return True


def _jobs_of(doc) -> dict:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    return {j: job for j, job in jobs.items() if isinstance(job, dict)} if isinstance(jobs, dict) else {}


def _set(repo, path, base, rules):
    if path in rules.set_one.get(repo, ()):
        return 1, "listed"
    if base is None:
        return 2, "-"
    try:
        doc = load(_text(base))
    except (Refused, UnicodeDecodeError, RecursionError, MemoryError):
        return 1, "base-unreadable"
    jobs = _jobs_of(doc)
    if _may_write(doc.get("permissions")) or any(_may_write(job.get("permissions")) for job in jobs.values()):
        return 1, "base-writes"
    if any(job.get("environment") is not None for job in jobs.values()):
        return 1, "base-environment"
    return 2, "-"


def _events(on):
    if on is None or on == [] or on == {}:
        raise _Shape("on", "empty")
    if isinstance(on, str):
        return [(on, None)]
    if isinstance(on, list):
        if not all(isinstance(e, str) for e in on):
            raise _Shape("on", "an event must be a name")
        return [(e, None) for e in on]
    if isinstance(on, dict):
        return list(on.items())
    raise _Shape("on", "an event must be a name")


def _string(node: dict, field: str, key: str) -> None:
    if node.get(field) is not None and not isinstance(node[field], str):
        raise _Shape(f"{key}.{field}", "must be a string")


def _keys(node: dict, allowed: frozenset, key: str) -> None:
    for k in node:
        if k not in allowed:
            raise _Shape(f"{key}.{k}" if key else k, f"{k} is not a key GitHub reads")


def _defaults(node: dict, key: str) -> None:
    defaults = node.get("defaults")
    if defaults is None:
        return
    where = f"{key}.defaults" if key else "defaults"
    if not isinstance(defaults, dict):
        raise _Shape(where, "must be a mapping")
    run = defaults.get("run")
    if run is not None and not isinstance(run, dict):
        raise _Shape(f"{where}.run", "must be a mapping")
    if isinstance(run, dict):
        _string(run, "shell", f"{where}.run")


def _shape(doc: dict):
    _keys(doc, TOP_KEYS, "")
    if "on" not in doc:
        raise _Shape("on", "missing")
    events = _events(doc["on"])
    _defaults(doc, "")
    if "jobs" not in doc:
        raise _Shape("jobs", "missing")
    jobs = doc["jobs"]
    if not isinstance(jobs, dict):
        raise _Shape("jobs", "must be a mapping")
    if not jobs:
        raise _Shape("jobs", "empty")
    for j, job in jobs.items():
        key = f"jobs.{j}"
        if not NAME.fullmatch(j):
            raise _Shape(key, "a job id must start with a letter or _ and hold only letters, digits, - and _")
        if not isinstance(job, dict):
            raise _Shape(key, "must be a mapping")
        _keys(job, JOB_KEYS, key)
        for field in ("if", "continue-on-error", "uses"):
            _string(job, field, key)
        needs = job.get("needs")
        if needs is not None and not isinstance(needs, str) and not (isinstance(needs, list) and all(isinstance(n, str) for n in needs)):
            raise _Shape(f"{key}.needs", "must be a name or a list of names")
        for n in [needs] if isinstance(needs, str) else needs or []:
            if n not in jobs:
                raise _Shape(f"{key}.needs", f"no job {n} in this file")
        env = job.get("environment")
        if env is not None and not isinstance(env, str) and not (isinstance(env, dict) and isinstance(env.get("name"), str)):
            raise _Shape(f"{key}.environment", "must be a name or a mapping with a name")
        strategy = job.get("strategy")
        if strategy is not None and not isinstance(strategy, dict):
            raise _Shape(f"{key}.strategy", "must be a mapping")
        matrix = (strategy or {}).get("matrix")
        if matrix is not None and not isinstance(matrix, (str, dict)):
            raise _Shape(f"{key}.strategy.matrix", "must be a mapping or an expression")
        _defaults(job, key)
        steps = job.get("steps")
        if steps is None:
            if job.get("uses") is None:
                raise _Shape(key, "a job needs steps or uses")
            continue
        if job.get("uses") is not None:
            raise _Shape(key, "a job has steps or uses, not both")
        if job.get("runs-on") is None:
            raise _Shape(key, "a job with steps needs runs-on")
        if not isinstance(steps, list):
            raise _Shape(f"{key}.steps", "must be a list")
        ids = set()
        for i, step in enumerate(steps):
            skey = f"{key}.steps[{i}]"
            if not isinstance(step, dict):
                raise _Shape(skey, "must be a mapping")
            _keys(step, STEP_KEYS, skey)
            for field in ("id", "name", "uses", "run", "shell", "if", "continue-on-error"):
                _string(step, field, skey)
            if (step.get("run") is None) == (step.get("uses") is None):
                raise _Shape(skey, "a step needs run or uses, and not both")
            if step.get("id") is not None and not NAME.fullmatch(step["id"]):
                raise _Shape(f"{skey}.id", "a step id must start with a letter or _ and hold only letters, digits, - and _")
            if step.get("id") in ids:
                raise _Shape(f"{skey}.id", f"a second step with id {step['id']}")
            if step.get("id") is not None:
                ids.add(step["id"])
            given = step.get("with")
            if given is not None and not isinstance(given, dict):
                raise _Shape(f"{skey}.with", "must be a mapping")
            if isinstance(given, dict):
                seen = {}
                for k in given:
                    if fold(k) in seen:
                        raise _Shape(f"{skey}.with", f"keys {seen[fold(k)]} and {k} differ only in case")
                    seen[fold(k)] = k
                script = with_key(given, "script")
                if script is not None:
                    _string(given, script, f"{skey}.with")
    return events, jobs


def fold(name) -> str:
    """A with key as GitHub reads it: it hands an action its inputs by name with case ignored.

    Only ASCII folds, because Python's case functions and the runner's differ outside it; set one refuses a
    key outside ASCII."""
    return str(name).translate(ASCII_LOWER)


def with_key(given: dict, name: str):
    """The key of a step's with that GitHub reads as the input name, or None."""
    return next((k for k in given if fold(k) == name), None)


def _levels(p, key: str) -> list:
    if p is None or isinstance(p, str) and p in ALLS:
        return []
    if isinstance(p, dict) and all(isinstance(v, str) and v in LEVELS for v in p.values()):
        return []
    return [f"{key}: permission level {json.dumps(p, sort_keys=True)} is not read, write or none"]


def _blocks(doc: dict, jobs: dict):
    yield "permissions", doc.get("permissions")
    for j, job in jobs.items():
        yield f"jobs.{j}.permissions", job.get("permissions")


def _set_two(doc: dict, events, jobs: dict, rules: Rules) -> list:
    out = [f"on: trigger {e} is not allowed in set two" for e, _ in events if e not in SET_TWO_TRIGGERS]
    for key, p in _blocks(doc, jobs):
        if not _levels(p, key) and _may_write(p):
            out.append(f"{key}: a write permission in set two")
    for j, job in jobs.items():
        env = job.get("environment")
        name = env.get("name") if isinstance(env, dict) else env
        if name is not None and name not in rules.environments:
            out.append(f"jobs.{j}.environment: environment {name} is not allowed in set two")
        if job.get("uses") is not None:
            out.append(f"jobs.{j}.uses: reusable workflow {job['uses']} is not allowed in set two")
    if doc.get("permissions") is None:
        out += [f"jobs.{j}: no permissions block" for j, job in jobs.items() if job.get("permissions") is None]
    return out


def is_workflow(path: str) -> bool:
    """Whether a file has the rules of a workflow. Whether GitHub runs one named in capitals is not known, so it has."""
    return path.startswith(FOLDER) and path.lower().endswith((".yml", ".yaml"))


def _expressions(text: str, key: str, rules: Rules) -> list:
    # No pattern: it would read to the end of the text again for each one that does not close.
    out, found, at = [], [], 0
    while (start := text.find("${{", at)) >= 0 and (end := text.find("}}", start + 3)) >= 0:
        found.append(text[start + 3:end])
        at = end + 2
    for inner in found:
        if inner.strip() not in rules.expressions:
            out.append(f"{key}: expression {inner.strip()} is not on the allow-list")
    if text.count("${{") > len(found):
        out.append(f"{key}: expression that does not close")
    return out


def _default_shell(node: dict):
    run = (node.get("defaults") or {}).get("run") or {}
    return run.get("shell")


def _set_one(doc: dict, jobs: dict, rules: Rules) -> list:
    out = []
    if _default_shell(doc) is not None:
        out += _expressions(_default_shell(doc), "defaults.run.shell", rules)
    for j, job in jobs.items():
        uses = job.get("uses")
        if uses is not None and not uses.startswith("./"):
            out.append(f"jobs.{j}.uses: reusable workflow {uses} is not local")
        if _default_shell(job) is not None:
            out += _expressions(_default_shell(job), f"jobs.{j}.defaults.run.shell", rules)
        for field in ("container", "services"):
            if job.get(field) is not None:
                out.append(f"jobs.{j}.{field}: a container is not allowed in set one")
        for i, step in enumerate(job.get("steps") or []):
            key = f"jobs.{j}.steps[{i}]"
            for field in ("run", "shell"):
                if step.get(field) is not None:
                    out += _expressions(step[field], f"{key}.{field}", rules)
            given = step.get("with") or {}
            out += [f"{key}.with.{k}: a key that holds a character outside ASCII" for k in given if not str(k).isascii()]
            script = with_key(given, "script")
            if script is not None and given[script] is not None:
                out += _expressions(given[script], f"{key}.with.{script}", rules)
            cache = with_key(given, "cache")
            if cache is not None:
                out.append(f"{key}.with.{cache}: a cache is not allowed in set one")
            named = [with_key(given, n) for n in JDK_FILE]
            distribution = with_key(given, "distribution")
            if distribution is not None and fold(given[distribution]) == "jdkfile":
                named.append(distribution)
            out += [f"{key}.with.{k}: installs a file of the workspace as the JDK" for k in named if k is not None]
            action = step.get("uses")
            if action is None or action.startswith("./"):
                continue
            if action.startswith("docker://"):
                out.append(f"{key}.uses: a docker action is not allowed in set one")
                continue
            name, _, ref = action.partition("@")
            if name.startswith("actions/cache"):
                out.append(f"{key}.uses: a cache is not allowed in set one")
            elif not ref or rules.actions.get(name) != ref:
                out.append(f"{key}.uses: action {action} is not on the allow-list at its commit")
    return out


def _canon(value) -> str:
    """Canonical JSON in ASCII, so no value can hold a line break of any kind in a printed line."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _fails(node: dict) -> bool:
    return node.get("continue-on-error") in (None, "false")


def _labels(steps: list):
    """Each step's label: its id, else its name, else its action, else its script's hash, with the
    count of the steps before it that share both, as fields that no name can imitate."""
    seen = {}
    for step in steps:
        if step.get("id") is not None:
            kind, value = "id", step["id"]
        elif step.get("name") is not None:
            kind, value = "name", step["name"]
        elif step.get("uses") is not None:
            kind, value = "uses", step["uses"].partition("@")[0]
        else:
            kind, value = "run", hashlib.sha256((step.get("run") or "").encode("utf-8")).hexdigest()[:12]
        seen[(kind, value)] = seen.get((kind, value), 0) + 1
        yield step, [kind, value, seen[(kind, value)]]


def _checks(path: str, doc: dict, events, jobs: dict) -> frozenset:
    """Each identifier is canonical JSON of a list that starts with the path, so no free text,
    a step's name or a condition, can make one identifier read as another."""
    out = set()

    def add(*parts) -> None:
        out.add(_canon([path, *parts]))

    add("workflow")
    for e, filters in events:
        add("on", e, {} if filters is None else filters)
    add("defaults-shell", _default_shell(doc))
    for j, job in jobs.items():
        add("job", j)
        if _fails(job):
            add("job", j, "fails-run")
        add("job", j, "if", job.get("if"))
        needs = job.get("needs")
        for n in [needs] if isinstance(needs, str) else needs or []:
            add("job", j, "needs", n)
        if job.get("runs-on") is not None:
            add("job", j, "runs-on", job["runs-on"])
        if job.get("uses") is not None:
            add("job", j, "uses", job["uses"])
        add("job", j, "defaults-shell", _default_shell(job))
        matrix = (job.get("strategy") or {}).get("matrix")
        if isinstance(matrix, str):
            add("job", j, "matrix-expression", matrix)
        elif isinstance(matrix, dict):
            for k, v in matrix.items():
                if k == "include":
                    for x in v if isinstance(v, list) else [v]:
                        add("job", j, "matrix-include", x)
                elif k != "exclude":
                    for x in v if isinstance(v, list) else [v]:
                        add("job", j, "matrix", k, x)
            add("job", j, "matrix-exclude", matrix.get("exclude") or [])
        for step, label in _labels(job.get("steps") or []):
            add("step", j, label)
            if _fails(step):
                add("step", j, label, "fails-job")
            add("step", j, label, "if", step.get("if"))
            if step.get("uses") is not None:
                add("step", j, label, "uses", step["uses"].partition("@")[0])
            add("step", j, label, "shell", step.get("shell"))
    return frozenset(out)


def _permission_facts(path: str, who: str, p) -> list:
    if isinstance(p, str):
        return [_canon([path, "permissions", who, "all", p])]
    if isinstance(p, dict):
        return [_canon([path, "permissions", who, k, v]) for k, v in p.items()]
    return []


def _facts(path: str, doc: dict, jobs: dict) -> list:
    top = doc.get("permissions")
    out = [_canon([path, "permissions", "-", "absent"])] if top is None else _permission_facts(path, "-", top)
    for j, job in jobs.items():
        out += _permission_facts(path, j, job.get("permissions"))
        env = job.get("environment")
        name = env.get("name") if isinstance(env, dict) else env
        if name is not None:
            out.append(_canon([path, "environment", j, name]))
    return out


def read(repo: str, path: str, text, base, rules: Rules) -> Workflow:
    """One workflow file: text and base are str or bytes, base None when the file is new. A file
    nested too deep for the reader is refused as the subset refuses any other."""
    try:
        return _read(repo, path, text, base, rules)
    except (RecursionError, MemoryError):
        number, why = _set(repo, path, base, rules)
        return Workflow(path, number, why, frozenset(), (_canon([path, "set", number, why]),), ("nested too deep to read",))


def _read(repo: str, path: str, text, base, rules: Rules) -> Workflow:
    number, why = _set(repo, path, base, rules)
    facts = [_canon([path, "set", number, why])]

    def refused(reason: str) -> Workflow:
        return Workflow(path, number, why, frozenset(), tuple(sorted(facts)), (reason,))

    try:
        doc = load(_text(text))
    except UnicodeDecodeError:
        return refused("line 0: not UTF-8")
    except Refused as e:
        return refused(str(e))
    try:
        events, jobs = _shape(doc)
    except _Shape as e:
        return refused(str(e))
    out = [r for key, p in _blocks(doc, jobs) for r in _levels(p, key)]
    out += _set_two(doc, events, jobs, rules) if number == 2 else _set_one(doc, jobs, rules)
    facts += _facts(path, doc, jobs)
    return Workflow(path, number, why, _checks(path, doc, events, jobs), tuple(sorted(facts)), tuple(out))


def tree(repo: str, files: dict, base: dict, rules: Rules) -> list:
    """Every file of the head; a file only the base has is gone, and its checks with it."""
    return [read(repo, path, text, base.get(path), rules) for path, text in sorted(files.items())]


def lines(workflows) -> list:
    out = []
    for w in workflows:
        out += [f"check {c}" for c in w.checks]
        out += [f"fact {f}" for f in w.facts]
        out += [f"refused {_canon([w.path, r])}" for r in w.refused]
    return sorted(out)


def _folder(root: Path) -> dict:
    if not root.is_dir():
        raise ValueError(f"{root} is not a folder")
    folder = root / ".github" / "workflows"
    if not folder.is_dir():
        return {}
    return {FOLDER + f.name: f.read_bytes() for f in sorted(folder.iterdir()) if f.is_file() and is_workflow(FOLDER + f.name)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="verify.workflows")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--base")
    parser.add_argument("--constants", required=True)
    args = parser.parse_args(argv)
    try:
        rules = Rules.of(json.loads(Path(args.constants).read_text(encoding="utf-8")))
        files = _folder(Path(args.root))
        base = _folder(Path(args.base)) if args.base else {}
    except (OSError, ValueError) as e:
        print(f"cannot read the inputs: {e}", file=sys.stderr)
        return 2
    workflows = tree(args.repo, files, base, rules)
    out = lines(workflows)
    if out:
        sys.stdout.buffer.write(("\n".join(out) + "\n").encode("utf-8"))
        sys.stdout.flush()
    return 1 if any(w.refused for w in workflows) else 0


if __name__ == "__main__":
    sys.exit(main())
