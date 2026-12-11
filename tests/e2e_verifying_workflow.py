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
    return dict(constants)


def w1(gh, ref: str, fixture: dict, work: Path, python: str = sys.executable) -> tuple[dict, bool]:
    return {}, False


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
