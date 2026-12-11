"""Live e2e of the act job, GET only: the fetch and compute exactly as `tests/e2e_compute.py` runs
them, then `verify.act` over that decision with the fetch driver's `Overlay` as its `get`, an empty
list of writes, and a transport that refuses every method but GET. Nothing is written on GitHub.
The record and the decision live in a folder the driver removes; the evidence keeps act's lines,
the methods and paths it asked with every login removed, and the hashes.

    VADGR_E2E_ACT=1 python tests/e2e_act.py --evidence <dir> --fixture <file>

It does nothing and exits 0 unless `VADGR_E2E_ACT` is 1 and `GH_TOKEN` is set. The fixture is the
fetch driver's: `files`, `pull` and `ledger`. Act reads the named pull request by its own path, so
that answer too is rewritten to name the fixture's machine account as author, like the list rows
the fetch read; the results record that it was.

    E2E-A1 act writes nothing and says why       E2E-A2 the re-reads agree with the decision
    E2E-A3 a stale run spends two requests
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from tests import e2e_fetch as fetch_driver  # noqa: E402
from verify import act as act_module  # noqa: E402
from verify import api  # noqa: E402
from verify import compute as compute_module  # noqa: E402
from verify.decision import dump  # noqa: E402
from verify.fetch import fetch  # noqa: E402
from verify.record import read  # noqa: E402

FLAG = "VADGR_E2E_ACT"
DOCS = fetch_driver.DOCS
NOTHING = "not the first attempt at the documents' tip"


class Authored:
    """A `get` that gives the named pull request's own GET the machine account as its author, the
    way the overlay gives it in the list rows; every other answer as it is."""

    def __init__(self, get, pull: dict | None, machine: str | None):
        self.get, self.machine, self.authored = get, machine, False
        self.path = f"repos/{pull['repo']}/pulls/{int(pull['number'])}" if pull else None

    def __call__(self, path: str, *args):
        answer = self.get(path, *args)
        if (path == self.path and self.machine and answer.status == 200 and isinstance(answer.body, dict)):
            self.authored = True
            body = {**answer.body, "user": {**(answer.body.get("user") or {}), "login": self.machine}}
            return api.Answer(200, body, answer.said)
        return answer


class GetOnly(urllib.request.HTTPSHandler):
    """The transport: every request is kept by its method and path; one other than GET is refused
    before it leaves the process, unless the run allows writes."""

    def __init__(self, inner, writes: bool, methods: list):
        super().__init__()
        self.inner, self.writes, self.methods = inner, writes, methods

    def https_open(self, req):
        self.methods.append((req.get_method(), req.full_url.removeprefix(f"https://{api.HOST}/")))
        if req.get_method() != "GET" and not self.writes:
            raise PermissionError("the e2e transport refuses every method but GET")
        return self.inner.https_open(req)


def run_act(decision, env: dict, get, writes: tuple = ()) -> tuple[list, list, list, str]:
    """Act's lines over one decision, the paths it asked through `get`, the methods and paths the
    transport saw, and why act raised, if it did. `writes` stands in for act's list, so the live
    run allows none."""
    asked, methods = [], []

    def logged(path: str, *args):
        asked.append(path)
        return get(path, *args)

    inner = api.transport
    with mock.patch.object(act_module, "WRITES", writes), \
            mock.patch.object(api, "transport", lambda: GetOnly(inner(), bool(writes), methods)):
        try:
            return act_module.act(decision, env, logged), asked, methods, ""
        except Exception as exc:     # a raise is a failed cell, and its lines are none
            return [], asked, methods, f"{type(exc).__name__}: {exc}"


def scrubbed_lines(lines: list, names: list[str]) -> list[list]:
    return [[line.what, line.repo.rpartition("/")[2], line.number, fetch_driver.unnamed(line.text, names)] for line in lines]


def scrubbed_paths(paths: list, names: list[str]) -> list:
    return [fetch_driver.unnamed(p if isinstance(p, str) else " ".join(p), names) for p in paths]


def pull_lines(decision, lines: list) -> list:
    """Act's lines without those of the release entries, which `tests/e2e_release.py` judges."""
    released = {r["repo"] for r in decision.releases}
    return [line for line in lines if not (line.number is None and line.repo in released)]


def judge_a1(decision, lines: list, asked: list, methods: list, raised: str, branch: str) -> tuple[dict, bool]:
    """No merge, the guard and the control ref asked and nothing else, one skipped line per listed
    pull request with its findings, no failed line, and GET alone on the wire."""
    docs = decision.run["repository"]
    every, lines = lines, pull_lines(decision, lines)
    want = [f"repos/{docs}", f"repos/{docs}/git/ref/heads/{branch}", f"repos/{docs}/git/ref/heads/control"]
    per_pull = [(line.what, line.repo, line.number) for line in lines] == [
        ("skipped", p["repo"], p["number"]) for p in decision.pulls]
    findings = all(all(f"{gate} {kind}: {text}" in line.text for gate, kind, text in p["findings"])
                   for line, p in zip(lines, decision.pulls))
    observed = {"merges": len(decision.merges), "asked": len(asked), "asked_only_guard_and_control": asked == want,
                "lines": len(lines), "one_skipped_line_per_pull": per_pull, "findings_said": findings,
                "methods": sorted({m for m, _ in methods}), "raised": raised,
                "exit": 1 if any(line.what in act_module.FAILED for line in every) else 0}
    passed = (not raised and decision.merges == [] and asked == want and per_pull and findings and bool(decision.pulls)
              and observed["methods"] == ["GET"] and observed["exit"] == 0)
    return observed, passed


def rereads(decision, get) -> list[dict]:
    """For each listed pull request, what `reread_pull` and `reread_tip` say: empty is agreement."""
    out = []
    for p in decision.pulls:
        one = {"repo": p["repo"].rpartition("/")[2], "number": p["number"]}
        for name, call in (("pull", lambda: act_module.reread_pull(decision, p["repo"], p["number"], p["head"], get)),
                           ("tip", lambda: act_module.reread_tip(decision, p["repo"], get))):
            try:
                one[name] = call()
            except ValueError as exc:
                one[name] = f"cannot be read: {exc}"
        out.append(one)
    return out


def judge_a2(found: list[dict]) -> tuple[dict, bool]:
    differ = [f for f in found if f["pull"] or f["tip"]]
    return {"pulls": len(found), "differ": differ}, bool(found) and not differ


def judge_a3(lines: list, asked: list, docs: str, branch: str, raised: str) -> tuple[dict, bool]:
    want = [f"repos/{docs}", f"repos/{docs}/git/ref/heads/{branch}"]
    said = [(line.what, line.text) for line in lines]
    observed = {"asked": len(asked), "guard_requests_only": asked == want, "lines": said, "raised": raised}
    return observed, not raised and asked == want and said == [("nothing", NOTHING)]


def stale(decision, parent: str):
    """The same decision as a run of the documents' previous commit would carry it."""
    return replace(decision, run={**decision.run, "sha": parent})


# -- the run ----------------------------------------------------------------------------------------

def main(evidence: Path, fixture: dict, pacer=None) -> int:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    results_cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool | None) -> None:
        results_cells.append({"cell": cell_id, "expected": expected, "observed": observed,
                              "result": "not run" if passed is None else "pass" if passed else "fail"})

    docs = fixture.get("docs", DOCS)
    files = fetch_driver.owner_files(fixture)
    names = fetch_driver.logins(files)
    ledger = {p: t.encode("utf-8") for p, t in fixture["ledger"].items()} if "ledger" in fixture else None
    pacer = pacer or fetch_driver.Pacer()
    overlay = fetch_driver.Overlay(docs, files, ledger, pacer, fixture.get("pull"))
    get = Authored(overlay, fixture.get("pull"), overlay.machine)
    work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-act-"))
    hashes, asked_all = {}, []
    try:
        try:
            branch = api.get(f"repos/{docs}").body["default_branch"]
            tip = api.get(f"repos/{docs}/git/ref/heads/{branch}").body["object"]["sha"]
            env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": docs, "GITHUB_SHA": tip, "GITHUB_RUN_ID": "1"}
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store = work / "store"
            started = time.monotonic()
            digest = fetch(env, store, now, get=overlay)
            decision = compute_module.decide(read(store, digest))
            data = dump(decision)
            hashes = {"record_sha256": digest, "decision_sha256": hashlib.sha256(data).hexdigest(),
                      "seconds": round(time.monotonic() - started, 1)}
            names = sorted(set(names) | {decision.machine})
        except Exception as exc:     # a failed run still leaves its results, with no login in them
            cell("E2E-A1 act writes nothing and says why", "a decision to act on",
                 {"reason": fetch_driver.unnamed(f"{type(exc).__name__}: {exc}", names)}, False)
            decision = None
        if decision is not None:
            lines, asked, methods, raised = run_act(decision, env, get)
            asked_all += [("A1", m, p) for m, p in methods]
            observed, passed = judge_a1(decision, lines, asked, methods, raised, branch)
            cell("E2E-A1 act writes nothing and says why",
                 "a real decision that merges nothing: three requests (the two of the guard, then the control ref), no "
                 "write, a skipped line naming the findings of each pull request, exit 0, and only GET on the wire",
                 {**hashes, **observed, "raised": fetch_driver.unnamed(raised, names),
                  "lines": scrubbed_lines(lines, names), "paths": scrubbed_paths(asked, names)}, passed)

            observed, passed = judge_a2(rereads(decision, get))
            cell("E2E-A2 the re-reads agree with the decision on real answers",
                 "reread_pull and reread_tip of each listed pull request give no difference", observed, passed)

            expected = ("a run of the commit before the documents' tip: the guard's two requests, no third, and the "
                        "line that says it is not the first attempt at the tip")
            parents = get(f"repos/{docs}/git/commits/{tip}").body.get("parents") or []
            if not parents:
                cell("E2E-A3 a stale run spends two requests", expected, {"reason": "the documents' tip has no parent"}, None)
            else:
                parent = parents[0]["sha"]
                lines, asked, methods, raised = run_act(stale(decision, parent), {**env, "GITHUB_SHA": parent}, get)
                asked_all += [("A3", m, p) for m, p in methods]
                observed, passed = judge_a3(lines, asked, docs, branch, fetch_driver.unnamed(raised, names))
                cell("E2E-A3 a stale run spends two requests", expected,
                     {**observed, "paths": scrubbed_paths(asked, names)}, passed)
    finally:
        remove_tree(work)
        removed = not work.exists()
    stand_ins = {"owner_files": sorted(files), "ledger": overlay.ledger_on, "pull_author": overlay.pull_author,
                 "pull_get_author": get.authored, "writes_allowed": []}
    results = {"run": run_id, "cells": results_cells, "stand_ins": stand_ins, "requests": overlay.requests,
               "act_requests": [[cell_, method, fetch_driver.unnamed(path, names)] for cell_, method, path in asked_all],
               "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if results_cells and all(c["result"] == "pass" for c in results_cells) and removed else 1


if __name__ == "__main__":
    if os.environ.get(FLAG) != "1" or not os.environ.get("GH_TOKEN"):
        print(f"skipped: set {FLAG}=1 and GH_TOKEN to run the live act")
        sys.exit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="the fetch driver's fixture")
    args = parser.parse_args()
    sys.exit(main(args.evidence, json.loads(args.fixture.read_bytes().decode("utf-8")),
                  pacer=fetch_driver.Pacer(fetch_driver.gh_budget)))
