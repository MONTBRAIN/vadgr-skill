"""Live e2e of the verifying workflow's file, GET only, with this machine's read-only `gh`, as
`tests/e2e_workflows.py` reads. The files are written into a folder the driver removes; the evidence
keeps the problems, each file's sha256 and the refusals, and no text of a file.

    python tests/e2e_verifying_workflow.py --evidence <dir> --ref <ref> --fixture <file>

The fixture is the fetch driver's: its authority/settings.json gives the skill repository while the
control branch has none.

    E2E-W1 every workflow file of the documents repository at the ref: the check names nothing; the
           enumerator reads verify.yml as set one with no refusal; the closure with the control
           constants and the three entries refuses nothing; the subset's tree equals PyYAML's
           BaseLoader tree; each checkout's repository is the settings' skill; the pinned upload
           action reads the input if-no-files-found with the value error; the command over the
           written folder exits 0

The cells that read the real workflow's runs come after the file merges.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL_ROOT = HERE.parents[1]
sys.path.insert(0, str(SKILL_ROOT))

from commands.clones import remove_tree  # noqa: E402
from tests.verifying_workflow import ENTRIES, PATH, REPO, check  # noqa: E402
from verify.cells import blob  # noqa: E402
from verify.closure import ROOT, Allow, File, closure  # noqa: E402
from verify.workflow_yaml import Refused, load  # noqa: E402
from verify.workflows import Rules, read  # noqa: E402

DOCS = "MONTBRAIN/vadgr-docs"
CONTROL = "control"
FOLDER = ".github/workflows"
SETTINGS = "authority/settings.json"
UPLOAD = "actions/upload-artifact"
SCRIPT = HERE.parent / "verifying_workflow.py"


def with_entries(constants: dict) -> dict:
    """The control constants with the three entries the file needs."""
    out = dict(constants)
    for key, names in ENTRIES.items():
        out[key] = list(constants.get(key, [])) + [n for n in names if n not in constants.get(key, [])]
    listed = dict(constants.get("set_one_workflows", {}))
    listed[REPO] = list(listed.get(REPO, [])) + ([PATH] if PATH not in listed.get(REPO, []) else [])
    out["set_one_workflows"] = listed
    return out


def _none(x):
    """PyYAML's BaseLoader reads an empty value as an empty string, the subset as None."""
    if isinstance(x, dict):
        return {k: _none(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_none(v) for v in x]
    return None if x == "" else x


def _content(gh, full: str, path: str, ref: str) -> bytes:
    body = gh(f"repos/{full}/contents/{path}?ref={ref}")
    if body.get("encoding") != "base64":
        raise ValueError(f"{full} {path}: encoding {body.get('encoding')}")
    return base64.b64decode(body["content"])


def _workflows(gh, ref: str) -> dict:
    listing = gh(f"repos/{DOCS}/contents/{FOLDER}?ref={ref}")
    return {f"{FOLDER}/{e['name']}": _content(gh, DOCS, f"{FOLDER}/{e['name']}", ref)
            for e in listing if e.get("type") == "file" and e["name"].endswith((".yml", ".yaml"))}


def skill_of(gh, fixture: dict) -> tuple[str, str]:
    """The settings' skill and where it was read: the control branch's settings, else the fixture's."""
    tree = gh(f"repos/{DOCS}/git/trees/{CONTROL}?recursive=1")["tree"]
    if any(e.get("path") == SETTINGS for e in tree):
        return json.loads(_content(gh, DOCS, SETTINGS, CONTROL))["skill"], "control"
    given = fixture["files"][SETTINGS]
    return (given if isinstance(given, dict) else json.loads(given))["skill"], "fixture"


def _repositories(doc: dict) -> list:
    out = []
    for job in (doc.get("jobs") or {}).values():
        for step in (job or {}).get("steps") or []:
            if str(step.get("uses") or "").startswith("actions/checkout@"):
                out.append((step.get("with") or {}).get("repository"))
    return out


def w1(gh, ref: str, fixture: dict, work: Path, python: str = sys.executable) -> tuple[dict, bool]:
    import yaml

    sha = gh(f"repos/{DOCS}/commits/{ref}")["sha"]
    files = _workflows(gh, sha)
    branch = gh(f"repos/{DOCS}")["default_branch"]
    base = _workflows(gh, branch).get(PATH)
    constants = with_entries(json.loads(_content(gh, DOCS, "constants.json", CONTROL)))
    skill, skill_from = skill_of(gh, fixture)
    observed = {"ref": ref, "sha": sha, "files": {p: hashlib.sha256(d).hexdigest() for p, d in sorted(files.items())},
                "base_sha256": hashlib.sha256(base).hexdigest() if base is not None else None, "skill_from": skill_from}
    observed["problems"] = check(files, constants)
    if PATH not in files:
        return observed, False
    data = files[PATH]
    text = data.decode("utf-8")
    w = read(REPO, PATH, data, base, Rules.of(constants))
    observed["set"], observed["refused"] = w.set, list(w.refused)
    try:
        doc = load(text)
    except Refused as e:
        observed["parity"] = f"refused: {e}"
        return observed, False
    found = closure({PATH: File("100644", data, blob(data))}, {PATH: ROOT}, {PATH: doc}, constants["python"],
                    Allow.of(constants))
    observed["closure_refused"] = [list(r) for r in found.refused]
    observed["parity"] = "same" if _none(doc) == _none(yaml.load(text, Loader=yaml.BaseLoader)) else "different"
    repositories = _repositories(doc)
    observed["repositories_are_the_skill"] = bool(repositories) and all(r == skill for r in repositories)
    pin = constants["action_allow"].get(UPLOAD)
    action = yaml.safe_load(_content(gh, UPLOAD, "action.yml", pin)) if pin else {}
    given = ((action or {}).get("inputs") or {}).get("if-no-files-found") or {}
    observed["upload_pin"] = pin
    observed["if_no_files_found_reads_error"] = "error" in re.split(r"[^a-z]+", str(given.get("description", "")).lower())
    root = work / "docs"
    for path, d in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(d)
    r = subprocess.run([python, "-B", str(SCRIPT), "--folder", str(root)], capture_output=True, text=True, timeout=300)
    observed["command"] = {"exit": r.returncode, "names": sorted({line.split(": ", 1)[0] for line in r.stdout.splitlines()})}
    passed = (not observed["problems"] and w.set == 1 and not w.refused and not found.refused
              and observed["parity"] == "same" and observed["repositories_are_the_skill"]
              and observed["if_no_files_found_reads_error"] and r.returncode == 0)
    return observed, passed


def gh_api(path: str):
    """One GET through the host's own gh; a failed read is no answer."""
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=600, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()}")
    return json.loads(r.stdout)


def main(evidence: Path, ref: str, fixture: dict, gh=gh_api) -> int:
    run_id = "verifying-workflow-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    work = Path(tempfile.mkdtemp(prefix="vadgr-verifying-workflow-"))
    cells = []
    try:
        try:
            observed, passed = w1(gh, ref, fixture, work)
        except Exception as exc:     # a failed reading fails the cell and still writes the results
            observed, passed = {"reason": f"{type(exc).__name__}: {exc}"}, False
        cells.append({"id": "E2E-W1 the real file passes its check",
                      "expected": "the check names nothing, set one with no refusal, the closure refuses nothing, the "
                                  "subset reads as BaseLoader, the checkouts name the skill, the upload action reads "
                                  "if-no-files-found error, the command exits 0",
                      "observed": observed, "result": "pass" if passed else "fail"})
        print(f"E2E-W1: {'pass' if passed else 'FAIL'}", flush=True)
    finally:
        remove_tree(work)
        removed = not work.exists()
    results = {"run": run_id, "cells": cells, "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if cells and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--ref", required=True, help="a ref of the documents repository, the pull request's head first")
    parser.add_argument("--fixture", type=Path, required=True, help="the fetch driver's fixture")
    args = parser.parse_args()
    sys.exit(main(args.evidence, args.ref, json.loads(args.fixture.read_bytes().decode("utf-8"))))
