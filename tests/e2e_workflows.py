"""Live e2e of the workflow enumerator: the real workflow files of the three
product repositories, the documents and this repository, read only with the host's own `gh`. The subset is checked
against PyYAML's BaseLoader, the rules against a second statement of them over the PyYAML tree and
against the owner's workflow migration table, the jobs against the runs GitHub made, and the
command against each real tree. Nothing is written on GitHub; the trees are in a folder the driver
removes.

    python tests/e2e_workflows.py --evidence <dir> --table <json>
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from tests.pair_world import head  # noqa: E402
from verify.workflow_yaml import Refused, load  # noqa: E402
from verify.workflows import Rules, lines, read, tree  # noqa: E402

REPOS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile", "MONTBRAIN/vadgr-docs",
         "MONTBRAIN/vadgr-skill"]
# The owner's migration table records the first four; the skill repository's workflows are newer than it.
TABLE_REPOS = {full.split("/")[1] for full in REPOS[:4]}
FOLDER = ".github/workflows"
EXPRESSIONS = ["github.repository", "github.run_id", "github.run_attempt", "runner.temp", "runner.os"]
ACTIONS = ["actions/checkout", "actions/setup-python", "actions/upload-artifact", "actions/download-artifact", "actions/create-github-app-token"]
# The owner's workflow migration table: what the private documents say each named file holds
# today. It is given with --table and read by load_table(); none of it is kept here.
TABLE, NO_BLOCK, UNCHANGED, SECRET_SCAN_ON, PINNED_BY_TAG = {}, set(), set(), set(), 0


def load_table(path: Path) -> None:
    global TABLE, NO_BLOCK, UNCHANGED, SECRET_SCAN_ON, PINNED_BY_TAG
    data = json.loads(path.read_text(encoding="utf-8"))
    TABLE = {(r["repo"], r["file"]): (set(r["on"]), None if r["writes"] is None else set(r["writes"]), set(r["environments"]))
             for r in data["set_one"]}
    NO_BLOCK = {tuple(x) for x in data["no_block"]}
    UNCHANGED = {tuple(x) for x in data["unchanged"]}
    SECRET_SCAN_ON = set(data["secret_scan_on"])
    PINNED_BY_TAG = data["secret_scan_pinned_by_tag"]


# The kind of a refusal is how its reason starts, after the key; the longer prefix is tried first.
KINDS = ("no permissions block", "trigger", "a write permission", "environment", "expression", "a docker action", "a cache",
         "reusable workflow", "action", "permission level", "a container")


def _kind(refusal: str) -> str:
    reason = refusal.split(": ", 1)[1]
    return next((k for k in sorted(KINDS, key=len, reverse=True) if reason.startswith(k)), "?")


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "workflows-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work = Path(tempfile.mkdtemp(prefix="vadgr-workflows-"))
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    removed = False

    def gh(path: str):
        r = subprocess.run(["gh", "api", path], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=600, env=env, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"gh api {path}: {r.stderr}")     # a failed read is no answer
        return json.loads(r.stdout)

    def file_at(full: str, path: str, ref: str) -> bytes:
        return base64.b64decode(gh(f"repos/{full}/contents/{path}?ref={ref}")["content"])

    try:
        import yaml
        pins = {a: gh(f"repos/{a}/commits/HEAD")["sha"] for a in ACTIONS}
        constants = {"expression_allow": EXPRESSIONS, "action_allow": pins, "set_two_environments": [],
                     "set_one_workflows": {full.split("/")[1]: [f"{FOLDER}/secret-scan.yml"] for full in REPOS}}
        rules = Rules.of(constants)
        tips, files = {}, {}
        for full in REPOS:
            repo = full.split("/")[1]
            branch = gh(f"repos/{full}")["default_branch"]
            tips[repo] = (branch, gh(f"repos/{full}/commits/{branch}")["sha"])
            listing = gh(f"repos/{full}/contents/{FOLDER}?ref={tips[repo][1]}")
            files[repo] = {f"{FOLDER}/{e['name']}": file_at(full, f"{FOLDER}/{e['name']}", tips[repo][1])
                           for e in listing if e["type"] == "file" and e["name"].endswith((".yml", ".yaml"))}

        # WF1: the subset reads each real file as PyYAML's BaseLoader does.
        parity = {}
        for repo, by_path in files.items():
            for path, data in by_path.items():
                text = data.decode("utf-8")
                try:
                    ours = _none(load(text))
                except Refused as e:
                    parity[f"{repo}/{path}"] = f"refused: {e}"
                    continue
                parity[f"{repo}/{path}"] = "same" if ours == _none(yaml.load(text, Loader=yaml.BaseLoader)) else "different"
        cell("E2E-WF1 the subset reads every real file",
             "each real workflow file loads in the subset, and its tree equals PyYAML's BaseLoader tree with empty strings read as None",
             {"tips": tips, "pyyaml": yaml.__version__, "files": parity},
             len(parity) >= 20 and all(v == "same" for v in parity.values()))

        # WF2: the enumerator's rules equal a second statement of them, and the migration table holds.
        workflows = {repo: {w.path: w for w in tree(repo, by_path, by_path, rules)} for repo, by_path in files.items()}
        mismatched, per_file = {}, {}
        for repo, by_path in files.items():
            for path, data in by_path.items():
                w = workflows[repo][path]
                theirs = _by_hand(repo, path, yaml.load(data.decode("utf-8"), Loader=yaml.BaseLoader), constants)
                ours = sorted((r.split(": ", 1)[0], _kind(r)) for r in w.refused)
                per_file[f"{repo}/{path}"] = {"set": w.set, "why": w.why, "refused": list(w.refused)}
                if ours != theirs or (w.set, w.why) != _set_by_hand(repo, path, yaml.load(data.decode("utf-8"), Loader=yaml.BaseLoader), constants):
                    mismatched[f"{repo}/{path}"] = {"enumerator": ours, "by_hand": theirs}
        table = _table(workflows)
        cell("E2E-WF2 the rules on the real files",
             "each real file's set and refusals equal the driver's own statement of the rules over the PyYAML tree, and every row "
             "of the owner's workflow migration table still holds for the file it names",
             {"files": per_file, "mismatched": mismatched, "table": table},
             not mismatched and all(row["holds"] for row in table.values()))

        # WF3: the jobs GitHub ran are the jobs the enumerator lists, for the file at the run's own commit.
        ran = {}
        for full in REPOS:
            repo = full.split("/")[1]
            for wf in gh(f"repos/{full}/actions/workflows?per_page=100")["workflows"]:
                path = wf["path"]
                if not path.startswith(f"{FOLDER}/"):
                    continue
                runs = gh(f"repos/{full}/actions/workflows/{wf['id']}/runs?branch={tips[repo][0]}&per_page=1")["workflow_runs"]
                if not runs:
                    ran[f"{repo}/{path}"] = {"run": None}
                    continue
                run = runs[0]
                try:
                    data = file_at(full, path, run["head_sha"])
                except RuntimeError:
                    ran[f"{repo}/{path}"] = {"run": run["id"], "file": "absent at the run's commit"}
                    continue
                github = sorted(j["name"] for j in gh(f"repos/{full}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"])
                w = read(repo, path, data, data, rules)
                if not w.checks:
                    ran[f"{repo}/{path}"] = {"run": run["id"], "head_sha": run["head_sha"], "file": f"refused: {list(w.refused)}"}
                    continue
                doc = load(data.decode("utf-8"))
                keys = sorted(i[2] for i in map(json.loads, w.checks) if i[1] == "job" and len(i) == 3)
                names = {k: (doc["jobs"][k].get("name") or k) for k in keys}
                ran[f"{repo}/{path}"] = {"run": run["id"], "head_sha": run["head_sha"], "event": run["event"],
                                         "github": github, "enumerator": names, "matches": _matches(names, github)}
        compared = [v for v in ran.values() if "matches" in v]
        cell("E2E-WF3 the jobs GitHub ran",
             "in the newest default-branch run of every workflow, each job GitHub reports by its own name appears in the "
             "enumerator's list for that commit's file, and no listed job is missing from the run",
             {"workflows": ran},
             len(compared) >= 10 and all(v["matches"] for v in compared))

        # WF4: the command over each real tree prints the library's lines and exits 1 where anything is refused.
        (work / "constants.json").write_text(json.dumps(constants), encoding="utf-8")
        commands = {}
        for repo, by_path in files.items():
            root = work / repo
            (root / FOLDER).mkdir(parents=True)
            for path, data in by_path.items():
                (root / path).write_bytes(data)
            r = subprocess.run([sys.executable, "-B", "-m", "verify.workflows", "--repo", repo, "--root", str(root), "--base", str(root),
                                "--constants", str(work / "constants.json")], cwd=SKILL, capture_output=True, timeout=300)
            expected = lines(workflows[repo].values())
            exit_expected = 1 if any(w.refused for w in workflows[repo].values()) else 0
            printed = r.stdout.decode("utf-8").splitlines()
            commands[repo] = {"exit": r.returncode, "exit_expected": exit_expected, "lines": len(printed), "same": printed == expected}
        cell("E2E-WF4 the command on a real tree",
             "run as a command on each repository's real workflows folder, the enumerator prints the same lines as the library, "
             "and exits 1 when it refuses something and 0 otherwise",
             commands,
             all(c["same"] and c["exit"] == c["exit_expected"] for c in commands.values()))
    finally:
        remove_tree(work)
        removed = not work.exists()
    results = {"run": run_id, "skill_head": commit, "dirty": dirty, "cells": cells, "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) and removed else 1


def _none(x):
    if isinstance(x, dict):
        return {k: _none(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_none(v) for v in x]
    return None if x == "" else x


def _empty(v) -> bool:
    return v in (None, "")


def _writes(p) -> bool:
    if _empty(p) or p == {}:
        return False
    if isinstance(p, str):
        return p != "read-all"
    if isinstance(p, dict):
        return any(v not in ("read", "none") for v in p.values())
    return True


def _set_by_hand(repo: str, path: str, doc: dict, constants: dict):
    """The set again, from the PyYAML tree of a file that is its own base."""
    if path in constants["set_one_workflows"].get(repo, []):
        return 1, "listed"
    jobs = [j for j in (doc.get("jobs") or {}).values() if isinstance(j, dict)]
    if _writes(doc.get("permissions")) or any(_writes(j.get("permissions")) for j in jobs):
        return 1, "base-writes"
    if any(not _empty(j.get("environment")) for j in jobs):
        return 1, "base-environment"
    return 2, "-"


def _by_hand(repo: str, path: str, doc: dict, constants: dict) -> list:
    """The refusals again, stated over the PyYAML tree: (key, kind) for each."""
    number, _ = _set_by_hand(repo, path, doc, constants)
    on = doc.get("on")
    events = [on] if isinstance(on, str) else list(on) if isinstance(on, (list, dict)) else []
    jobs = doc.get("jobs") or {}
    found = []
    blocks = [("permissions", doc.get("permissions"))] + [(f"jobs.{k}.permissions", j.get("permissions")) for k, j in jobs.items()]
    for key, p in blocks:
        ok = _empty(p) or p == {} or p in ("read-all", "write-all") or (isinstance(p, dict) and all(v in ("read", "write", "none") for v in p.values()))
        if not ok:
            found.append((key, "permission level"))
        elif number == 2 and _writes(p):
            found.append((key, "a write permission"))
    if number == 2:
        found += [("on", "trigger") for e in events if e not in ("push", "pull_request", "schedule", "workflow_dispatch")]
        for k, j in jobs.items():
            e = j.get("environment")
            name = e.get("name") if isinstance(e, dict) else e
            if not _empty(name) and name not in constants["set_two_environments"]:
                found.append((f"jobs.{k}.environment", "environment"))
            if not _empty(j.get("uses")):
                found.append((f"jobs.{k}.uses", "reusable workflow"))
        if _empty(doc.get("permissions")):
            found += [(f"jobs.{k}", "no permissions block") for k, j in jobs.items() if _empty(j.get("permissions"))]
    else:
        allowed = set(constants["expression_allow"])

        def scan(tkey: str, text) -> None:
            if _empty(text):
                return
            for part in text.split("${{")[1:]:
                inner, closed, _ = part.partition("}}")
                if not closed or inner.strip() not in allowed:
                    found.append((tkey, "expression"))

        scan("defaults.run.shell", ((doc.get("defaults") or {}).get("run") or {}).get("shell"))
        for k, j in jobs.items():
            uses = j.get("uses")
            if not _empty(uses) and not uses.startswith("./"):
                found.append((f"jobs.{k}.uses", "reusable workflow"))
            scan(f"jobs.{k}.defaults.run.shell", ((j.get("defaults") or {}).get("run") or {}).get("shell"))
            found += [(f"jobs.{k}.{f}", "a container") for f in ("container", "services") if not _empty(j.get(f))]
            for i, s in enumerate(j.get("steps") or []):
                key = f"jobs.{k}.steps[{i}]"
                for f in ("run", "shell"):
                    scan(f"{key}.{f}", s.get(f))
                scan(f"{key}.with.script", (s.get("with") or {}).get("script"))
                if "cache" in (s.get("with") or {}):
                    found.append((f"{key}.with.cache", "a cache"))
                action = s.get("uses")
                if _empty(action) or action.startswith("./"):
                    continue
                name, _, ref = action.partition("@")
                if action.startswith("docker://"):
                    found.append((f"{key}.uses", "a docker action"))
                elif name.startswith("actions/cache"):
                    found.append((f"{key}.uses", "a cache"))
                elif constants["action_allow"].get(name) != ref:
                    found.append((f"{key}.uses", "action"))
    return sorted(found)


def _table(workflows: dict) -> dict:
    """Each row of the migration table against what the enumerator reads from the file it names."""
    def seen(repo: str, name: str):
        w = workflows[repo].get(f"{FOLDER}/{name}")
        if w is None:
            return None
        on = {i[2] for i in map(json.loads, w.checks) if i[1] == "on"}
        facts = [json.loads(f) for f in w.facts]
        writes = {f[3] for f in facts if f[1] == "permissions" and len(f) == 5 and f[4] == "write"}
        envs = {f[3] for f in facts if f[1] == "environment"}
        return w, on, writes, envs

    rows = {}
    for (repo, name), (on, writes, envs) in TABLE.items():
        w, s_on, s_writes, s_envs = seen(repo, name)
        holds = w.set == 1 and s_on == on and s_envs == envs and (s_writes == writes if writes is not None else bool(s_writes))
        rows[f"{repo}/{name}"] = {"holds": holds, "on": sorted(s_on), "writes": sorted(s_writes), "environments": sorted(s_envs)}
    for repo, name in NO_BLOCK:
        w, s_on, _, _ = seen(repo, name)
        holds = w.set == 2 and s_on == {"push", "pull_request"} and any("no permissions block" in r for r in w.refused)
        rows[f"{repo}/{name}"] = {"holds": holds, "on": sorted(s_on), "refused": list(w.refused)}
    tagged = []
    for repo in sorted(r for r in workflows if r in TABLE_REPOS):
        w, s_on, s_writes, _ = seen(repo, "secret-scan.yml")
        events = any(r.split(": ")[0].endswith(".run") and "expression github.event." in r for r in w.refused)
        tags = any(_kind(r) == "action" and len(r.split(" ")[2].rsplit("@", 1)[-1]) != 40 for r in w.refused)
        tagged += [repo] if tags else []
        rows[f"{repo}/secret-scan.yml"] = {"holds": w.set == 1 and s_on == SECRET_SCAN_ON and not s_writes and events,
                                          "on": sorted(s_on), "event_expressions_in_run": events, "pinned_by_tag": tags}
    rows["secret-scan.yml pinned by tag in the named number of repositories"] = {"holds": len(tagged) == PINNED_BY_TAG,
                                                                              "repositories": sorted(tagged)}
    for repo, name in UNCHANGED:
        w, s_on, s_writes, s_envs = seen(repo, name)
        holds = w.set == 2 and not w.refused and not s_writes and not s_envs and any(
            f[1] == "permissions" and f[2] == "-" and f[3] != "absent" for f in map(json.loads, w.facts))
        rows[f"{repo}/{name}"] = {"holds": holds, "on": sorted(s_on), "refused": list(w.refused)}
    return rows


def _matches(names: dict, github: list) -> bool:
    """Each job GitHub ran is a listed job, a matrix or reusable expansion of one, and each listed job ran."""
    def expanded(name: str, g: str) -> bool:
        """The name with each expression in it standing for some non-empty text, and nothing else."""
        if "${{" not in name:
            return False
        pieces = re.split(r"\$\{\{.*?\}\}", name)
        return re.fullmatch(".+".join(re.escape(p) for p in pieces), g) is not None

    def of(g: str):
        """An exact name first, then a matrix or reusable expansion, then an expanded expression."""
        rules = (lambda name: g == name,
                 lambda name: g.startswith(f"{name} (") or g.startswith(f"{name} / "),
                 lambda name: expanded(name, g))
        for rule in rules:
            for key, name in names.items():
                if rule(name):
                    return key
        return None
    owners = [of(g) for g in github]
    return None not in owners and set(owners) == set(names)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--table", type=Path, required=True, help="the owner's workflow migration table, as JSON")
    args = parser.parse_args()
    load_table(args.table)
    sys.exit(main(args.evidence))
