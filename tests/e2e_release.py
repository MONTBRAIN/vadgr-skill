"""Live e2e of the release path, GET only: the fetch and compute as `tests/e2e_act.py` runs them,
then the act job over that decision with the fetch driver's `Overlay` as its `get`, an empty list
of writes, and a transport that refuses every method but GET. It needs a token that reads; the
release key is a secret of the act job's environment and no driver holds it. The record and the
decision live in a folder the driver removes; the evidence keeps the release entries, act's
release lines, the paths asked with every login removed, and the hashes.

    VADGR_E2E_RELEASE=1 python tests/e2e_release.py --evidence <dir> --fixture <file>

It does nothing and exits 0 unless `VADGR_E2E_RELEASE` is 1 and `GH_TOKEN` is set. The fixture is
the fetch driver's. Act runs over the decision with no merge and no re-run, so its only lines
beyond the pull requests' are the release entries'.

    E2E-R1 each product's tip is no candidate, says the rule that fails, and its candidate runs
           are read with no keyed run found
    E2E-R2 a published release of a product gives each asset's digest as sha256 and the hex
    E2E-R3 the runs of a real head give the re-run count from their attempts
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from tests import e2e_act as act_driver  # noqa: E402
from tests import e2e_fetch as fetch_driver  # noqa: E402
from verify import act as act_module  # noqa: E402
from verify import api  # noqa: E402
from verify import compute as compute_module  # noqa: E402
from verify.decision import dump  # noqa: E402
from verify.fetch import fetch  # noqa: E402
from verify.record import read  # noqa: E402

FLAG = "VADGR_E2E_RELEASE"
DOCS = fetch_driver.DOCS
CANDIDATE_RUNS = "actions/workflows/candidate.yml/runs?"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def release_lines(decision, lines: list) -> list:
    released = {r["repo"] for r in decision.releases}
    return [line for line in lines if line.number is None and line.repo in released]


def judge_r1(decision, asked: list, lines: list, methods: list, raised: str) -> tuple[dict, bool]:
    """Each entry is step none and no candidate with its rule, no keyed run; a product whose tip
    holds the candidate workflow had its candidate runs read; act says `nothing` for each and
    writes nothing."""
    entries = [{"repo": r["repo"].rpartition("/")[2], "path": r["path"], "step": r["step"], "state": r["state"],
                "runs": r["runs"]} for r in decision.releases]
    none = all(r["step"] == "none" and r["state"].startswith("not a candidate: ") and len(r["state"]) > 17
               and set(r["runs"].values()) == {None} for r in decision.releases)
    read_runs = all(any(p.startswith(f"repos/{r['repo']}/{CANDIDATE_RUNS}") for p in asked)
                    for r in decision.releases if r["path"] == "candidate")
    said = [(line.what, line.repo) for line in release_lines(decision, lines)]
    nothing = said == [("nothing", r["repo"]) for r in decision.releases]
    observed = {"entries": entries, "candidate_runs_read": read_runs, "act_says_nothing": nothing,
                "methods": sorted({m for m, _ in methods}), "raised": raised}
    passed = bool(decision.releases) and none and read_runs and nothing and not raised and observed["methods"] == ["GET"]
    return observed, passed


def judge_r2(found: dict | None) -> tuple[dict, bool | None]:
    """A published release with assets: every digest is sha256 and 64 hex, and act's comparison
    of those assets with their own pairs finds no difference."""
    if found is None:
        return {"reason": "no product has a published release with an asset"}, None
    assets = found["assets"]
    pairs = sorted([a.get("name"), str(a.get("digest"))[7:]] for a in assets)
    digests = all(type(a.get("digest")) is str and DIGEST.fullmatch(a["digest"]) for a in assets)
    same = act_module.assets_equal(assets, pairs) if digests else "not compared"
    observed = {"repo": found["repo"].rpartition("/")[2], "tag": found["tag"], "assets": len(assets),
                "digests_are_sha256": digests, "assets_equal_says": same}
    return observed, bool(assets) and digests and same == ""


def published_release(decision, get) -> dict | None:
    """The newest published release with an asset of the first product that has one."""
    for r in decision.releases:
        full = r["repo"]
        for row in act_module._pages(get, f"repos/{full}/releases?"):
            if isinstance(row, dict) and row.get("draft") is False and type(row.get("id")) is int:
                assets = act_module._pages(get, f"repos/{full}/releases/{row['id']}/assets?")
                if assets:
                    return {"repo": full, "tag": row.get("tag_name"), "assets": assets}
    return None


def judge_r3(found: dict | None) -> tuple[dict, bool | None]:
    """Every run of the head has a whole attempt of 1 or more; the count is their sum less one each."""
    if found is None:
        return {"reason": "no head with a run"}, None
    attempts = [r.get("run_attempt") for r in found["runs"]]
    whole = all(type(a) is int and a >= 1 for a in attempts)
    count = sum(a - 1 for a in attempts) if whole else None
    observed = {"repo": found["repo"].rpartition("/")[2], "runs": len(attempts), "attempts": attempts, "count": count,
                "below_the_cap": count is not None and count < compute_module.RERUNS}
    return observed, bool(attempts) and whole


def head_runs(decision, docs: str, tip: str, get) -> dict | None:
    """The runs of the first listed pull request's head that has any, else of the documents' tip."""
    heads = [(p["repo"], p["head"]) for p in decision.pulls] + [(docs, tip)]
    for full, head in heads:
        runs = act_module._pages(get, f"repos/{full}/actions/runs?head_sha={head}&", "workflow_runs")
        if runs:
            return {"repo": full, "runs": runs}
    return None


# -- the run ----------------------------------------------------------------------------------------

def main(evidence: Path, fixture: dict, pacer=None) -> int:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool | None) -> None:
        cells.append({"cell": cell_id, "expected": expected, "observed": observed,
                      "result": "not run" if passed is None else "pass" if passed else "fail"})

    docs = fixture.get("docs", DOCS)
    files = fetch_driver.owner_files(fixture)
    names = fetch_driver.logins(files)
    ledger = {p: t.encode("utf-8") for p, t in fixture["ledger"].items()} if "ledger" in fixture else None
    pacer = pacer or fetch_driver.Pacer()
    overlay = fetch_driver.Overlay(docs, files, ledger, pacer, fixture.get("pull"))
    get = act_driver.Authored(overlay, fixture.get("pull"), overlay.machine)
    asked: list[str] = []

    def logged(path: str, *args):
        asked.append(path)
        return overlay(path, *args)

    work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-release-"))
    hashes, act_requests = {}, []
    r1 = "E2E-R1 each product's tip is no candidate and its candidate runs are read"
    try:
        try:
            branch = api.get(f"repos/{docs}").body["default_branch"]
            tip = api.get(f"repos/{docs}/git/ref/heads/{branch}").body["object"]["sha"]
            env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": docs, "GITHUB_SHA": tip, "GITHUB_RUN_ID": "1"}
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store = work / "store"
            started = time.monotonic()
            digest = fetch(env, store, now, get=logged)
            decision = compute_module.decide(read(store, digest))
            data = dump(decision)
            hashes = {"record_sha256": digest, "decision_sha256": hashlib.sha256(data).hexdigest(),
                      "seconds": round(time.monotonic() - started, 1)}
            names = sorted(set(names) | {decision.machine})
        except Exception as exc:     # a failed run still leaves its results, with no login in them
            cell(r1, "a decision with its release entries", {"reason": fetch_driver.unnamed(f"{type(exc).__name__}: {exc}", names)},
                 False)
            decision = None
        if decision is not None:
            quiet = replace(decision, merges=[], reruns=[])
            lines, _, methods, raised = act_driver.run_act(quiet, env, get)
            act_requests = [[m, fetch_driver.unnamed(p, names)] for m, p in methods]
            observed, passed = judge_r1(decision, asked, lines, methods, fetch_driver.unnamed(raised, names))
            cell(r1, "every product's entry is step none, not a candidate with the rule that fails and no keyed run; "
                     "the candidate runs of a product with the workflow are read; act says nothing for each, with GET alone",
                 {**hashes, **observed, "entries": [{**e, "state": fetch_driver.unnamed(e["state"], names)}
                                                    for e in observed["entries"]],
                  "lines": act_driver.scrubbed_lines(release_lines(decision, lines), names)}, passed)
            for cell_id, expected, judge, find in (
                    ("E2E-R2 a published release gives each asset's digest as sha256",
                     "every asset of a published release has a digest of sha256 and 64 hex, and act's comparison agrees",
                     judge_r2, lambda: published_release(decision, get)),
                    ("E2E-R3 a real head's runs give the re-run count",
                     "every run of the head has a whole attempt of 1 or more, from which the count is read",
                     judge_r3, lambda: head_runs(decision, docs, tip, get))):
                try:
                    observed, passed = judge(find())
                except ValueError as exc:
                    observed, passed = {"reason": fetch_driver.unnamed(str(exc), names)}, False
                cell(cell_id, expected, observed, passed)
    finally:
        remove_tree(work)
        removed = not work.exists()
    results = {"run": run_id, "cells": cells, "stand_ins": {"owner_files": sorted(files), "writes_allowed": []},
               "requests": overlay.requests, "act_requests": act_requests, "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if cells and all(c["result"] != "fail" for c in cells) and removed else 1


if __name__ == "__main__":
    if os.environ.get(FLAG) != "1" or not os.environ.get("GH_TOKEN"):
        print(f"skipped: set {FLAG}=1 and GH_TOKEN to run the live release reads")
        sys.exit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="the fetch driver's fixture")
    args = parser.parse_args()
    sys.exit(main(args.evidence, json.loads(args.fixture.read_bytes().decode("utf-8")),
                  pacer=fetch_driver.Pacer(fetch_driver.gh_budget)))
