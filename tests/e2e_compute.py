"""Live e2e of the compute job: the fetch exactly as `tests/e2e_fetch.py` runs it, GET only, with the
token in `GH_TOKEN`, the fixture's owner's files, its stand-in ledger and one named real open pull
request, then `verify.compute` over the record. Nothing is written on GitHub. The record and the
decision hold private bodies, so they live in a folder the driver removes; the evidence keeps their
hashes and each pull request's findings with every login removed.

    VADGR_E2E_COMPUTE=1 python tests/e2e_compute.py --evidence <dir> --fixture <file> [--home <dir>]

It does nothing and exits 0 unless `VADGR_E2E_COMPUTE` is 1 and `GH_TOKEN` is set. The fixture is
the fetch driver's: `files`, `pull` and `ledger`. Its ledger should give the named pull request an
item, cell, closing and evidence records, so every gate runs. `--home` names a host's home with the
clones under `repos/`, for the cell that compares compute's inputs with the host's.

    E2E-C1 a real decision                    E2E-C2 no process, no socket
    E2E-C3 the decision equals the host's reading
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from obligations import heads  # noqa: E402
from oracle.answers import PAGE, PAGES, listed  # noqa: E402
from oracle.plans import iterations  # noqa: E402
from tests import e2e_fetch as fetch_driver  # noqa: E402
from verify import api, cells, checks  # noqa: E402
from verify import compute as compute_module  # noqa: E402
from verify.closure import File, bytes_of  # noqa: E402
from verify.compare import compare, lines  # noqa: E402
from verify.control import CEILING, MODE, ceiling_of, mode_of  # noqa: E402
from verify.decision import dump, load  # noqa: E402
from verify.facts import Facts  # noqa: E402
from verify.fetch import LEDGER, fetch  # noqa: E402
from verify.mode import modes, open_iteration, read_facts  # noqa: E402
from verify.parts import parse  # noqa: E402
from verify.pulls import evidence_commit, folder, kind  # noqa: E402
from verify.record import read  # noqa: E402
from verify.records import current, parse_lines  # noqa: E402
from verify.replay import rows  # noqa: E402

FLAG = "VADGR_E2E_COMPUTE"
DOCS = fetch_driver.DOCS
NO_APP = ["review", "owner", "the rules name no review app"]


# -- the offline parts ------------------------------------------------------------------------------

def scrubbed(decision, names: list[str]) -> list[dict]:
    """Each pull request's place, kind, mode and findings, every login removed."""
    return [{"repo": p["repo"].rpartition("/")[2], "number": p["number"], "kind": p["kind"], "mode": p["mode"],
             "findings": [[g, k, fetch_driver.unnamed(t, names)] for g, k, t in p["findings"]]} for p in decision.pulls]


def judge_c1(decision, considered: list[tuple[str, int, str]]) -> tuple[dict, bool]:
    """A decision `load` accepts, one entry per considered pull request, no merge, and on each pull
    request that was read the review gate's owner finding, since no ruleset names a review app."""
    reloaded = load(dump(decision)) == decision
    listed_ = [(p["repo"], p["number"], p["head"]) for p in decision.pulls]
    read_ = [p for p in decision.pulls if not any(f[0] in ("fetch", "read") for f in p["findings"])]
    no_app = all(NO_APP in p["findings"] for p in read_)
    observed = {"loads": reloaded, "pulls": len(listed_), "considered": len(considered), "merges": len(decision.merges),
                "read": len(read_), "review_owner_on_each_read": no_app,
                "gates": sorted({f[0] for p in decision.pulls for f in p["findings"]})}
    return observed, reloaded and listed_ == list(considered) and decision.merges == [] and no_app


def git_order(names: list[str]) -> list[str]:
    """Folder names in the order git keeps a tree's entries: each compared as its name and a slash."""
    return sorted(names, key=lambda n: (n + "/").encode("utf-8", "surrogateescape"))


def differences(ours: dict, theirs: dict) -> list[str]:
    """The name of each input whose two readings differ."""
    return sorted(k for k in set(ours) | set(theirs) if ours.get(k) != theirs.get(k))


# -- compute's inputs -------------------------------------------------------------------------------

def _pages(answers, path: str) -> tuple[list, object]:
    runs, total = [], None
    for page in range(1, PAGES + 1):
        some = answers.get(f"{path}per_page={PAGE}&page={page}").body
        found = some.get("check_runs") if isinstance(some, dict) else None
        if not isinstance(found, list):
            raise ValueError(f"{path} cannot be read")
        total = some.get("total_count") if page == 1 else total
        runs += found
        if len(found) < PAGE:
            return runs, total
    raise ValueError(f"{path} has more than {PAGES} pages")


def _finding(f) -> list | None:
    return None if f is None else [f.gate, f.kind, f.text]


def _rules(book, records: list, name: str, qualified: str, hosts: dict, committed: set[str]) -> dict:
    return {"every": cells.every(book, records, name, qualified), "closing": cells.closing(book, records, name, qualified, hosts),
            "evidence": cells.evidence(records, name, qualified, committed)}


def compute_inputs(record) -> dict:
    """Each input compute takes, read from the record alone, by pull request and for the run."""
    run = compute_module.read_run(record)
    got = compute_module._modes(run)
    out = {"run": {"records": [r.to_line() for r in run.records], "halt": run.halt,
                   "ceiling": [run.ceiling.level, run.ceiling.frozen], "modes": got.modes, "open": got.open_name},
           "pulls": {}}
    docs_open = [p for role, p in run.pulls if role == "docs"]
    for role, p in run.pulls:
        if (p.repo, p.number) in record.unfetched:
            continue
        k = kind(p, role)
        full, tip = p.repo, run.tips[p.repo]
        one = {"tip_held": checks.tip_held(listed(compute_module._Get(record), f"repos/{full}/pulls/{p.number}/commits?"),
                                           p.head, tip) is None}
        facts = Facts(run.replay, run.constants["repositories"])
        app = checks.review_app(facts.required(run.names[full], run.branches[full]))
        runs, total = _pages(compute_module._Get(record), f"repos/{full}/commits/{p.head}/check-runs?")
        one["ci"] = _finding(checks.ci_row(runs, total, app))
        base, head = run.files(full, tip), run.files(full, p.head)
        one["compare"] = lines(compare(run.names[full], base, head, facts, run.branches[full], p.head, run.constants,
                                       run.settings["owner"], compute_module._errors(record, full, tip)))
        rec = current(run.records, k[3]) if k[0] in ("item", "patch") else None
        if rec is not None:
            one["qualified"] = cells.qualified(rows(record, full, p.head))
            bound = evidence_commit(p, docs_open, run.tips[run.docs])
            if not isinstance(bound, str):
                one["evidence_commit"] = bound[0]
                one["committed"] = sorted(f.blob for path, f in run.files(run.docs, bound[0]).items()
                                          if path.startswith(folder(rec)))
                runbook = f"E2E/{rec.minor}/e2e.md"
                if runbook in head:
                    one["rules"] = _rules(parse(bytes_of(head, runbook).decode("utf-8")), run.records, k[3],
                                          one["qualified"], run.hosts, set(one["committed"]))
        out["pulls"][f"{full}#{p.number}"] = one
    return out


# -- the host's inputs ------------------------------------------------------------------------------

def _git(clone: Path, *args: str, binary: bool = False):
    out = subprocess.run(["git", "-C", str(clone), *args], capture_output=True, check=True, timeout=600).stdout
    return out if binary else out.decode("utf-8", "surrogateescape")


def _has(clone: Path, commit: str) -> bool:
    return subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{commit}^{{commit}}"], capture_output=True).returncode == 0


def ensure(clone: Path, commit: str, number: int) -> None:
    """The commit in the clone: a pull request's head is fetched from its pull ref when absent."""
    if not _has(clone, commit):
        _git(clone, "fetch", "-q", "origin", f"+refs/pull/{number}/head:refs/vadgr-e2e/pull/{number}")


def tree_files(clone: Path, commit: str) -> dict:
    """Every file of a commit as git holds it, with its bytes; a submodule has none."""
    entries = []
    for row in filter(None, _git(clone, "ls-tree", "-r", "-z", commit).split("\0")):
        meta, _, path = row.partition("\t")
        mode, kind_, sha = meta.split()
        entries.append((path, mode, kind_, sha))
    blobs = [sha for _, _, kind_, sha in entries if kind_ == "blob"]
    data = {}
    if blobs:
        batch = subprocess.run(["git", "-C", str(clone), "cat-file", "--batch"], input="\n".join(blobs).encode() + b"\n",
                               capture_output=True, check=True, timeout=600).stdout
        at = 0
        for sha in blobs:
            end = batch.index(b"\n", at)
            size = int(batch[at:end].split()[2])
            data[sha] = batch[end + 1:end + 1 + size]
            at = end + 1 + size + 1
    return {path: File(mode, data.get(sha), sha) for path, mode, _, sha in entries}


def host_records(home: Path, docs: str, ledger: str, stand_in: dict | None) -> list:
    """The records in the host's order: the hosts' folders as ls-tree lists them, each file parsed."""
    if stand_in is not None:
        by_host = {p.split("/")[1]: t for p, t in stand_in.items() if p.startswith("hosts/") and p.endswith("/records.jsonl")}
        return [r for name in git_order(list(by_host)) for r in parse_lines(by_host[name].decode("utf-8"))]
    clone = home / "repos" / docs.rpartition("/")[2]
    names = _git(clone, "ls-tree", "--name-only", ledger, "hosts/").split()
    found = []
    for name in names:
        try:
            found += parse_lines(_git(clone, "show", f"{ledger}:{name}/records.jsonl"))
        except subprocess.CalledProcessError:
            continue
    return found


def host_inputs(home: Path, record, host_api, files: dict, stand_in: dict | None) -> dict:
    """The same inputs as the host gathers them: its clones under the home, and GitHub through its
    API for the check runs and the mode's facts."""
    run = compute_module.read_run(record)
    docs = run.docs
    docs_clone = home / "repos" / docs.rpartition("/")[2]
    control = run.control
    halt = None
    if _has(docs_clone, control):
        halt = bool(_git(docs_clone, "ls-tree", "--name-only", control, "--", "HALT").strip())
        halt = halt or any(path == "HALT" or path.startswith("HALT/") for path in files)

    def owner_text(path: str) -> str | None:
        if path in files:
            return files[path].decode("utf-8")
        try:
            return _git(docs_clone, "show", f"{control}:{path}")
        except subprocess.CalledProcessError:
            return None
    ceiling = ceiling_of(owner_text(CEILING))
    records = host_records(home, docs, record.answer(f"repos/{docs}/git/ref/heads/{LEDGER}").body["object"]["sha"], stand_in)
    plan = _git(docs_clone, "show", f"{run.tips[docs]}:{run.constants['plan']['plans']}")
    order = iterations(plan)
    facts = read_facts(host_api, run.settings["owner"], docs, run.settings["products"], order)
    table = modes(order, facts, mode_of(owner_text(MODE)), record.run["started"])
    it = open_iteration(order, facts)
    out = {"run": {"records": [r.to_line() for r in records], "halt": halt, "ceiling": [ceiling.level, ceiling.frozen],
                   "modes": table, "open": it.name if it else None}, "pulls": {}}
    docs_open = [p for role, p in run.pulls if role == "docs"]
    for role, p in run.pulls:
        if (p.repo, p.number) in record.unfetched:
            continue
        k = kind(p, role)
        full, tip = p.repo, run.tips[p.repo]
        clone = home / "repos" / full.rpartition("/")[2]
        ensure(clone, p.head, p.number)
        one = {"tip_held": heads.holds(clone, p.head, tip)}
        facts_ = Facts(run.replay, run.constants["repositories"])
        app = checks.review_app(facts_.required(run.names[full], run.branches[full]))
        runs, total = _pages(host_api, f"repos/{full}/commits/{p.head}/check-runs?")
        one["ci"] = _finding(checks.ci_row(runs, total, app))
        base, head = tree_files(clone, tip), tree_files(clone, p.head)
        one["compare"] = lines(compare(run.names[full], base, head, facts_, run.branches[full], p.head, run.constants,
                                       run.settings["owner"], compute_module._errors(record, full, tip)))
        rec = current(records, k[3]) if k[0] in ("item", "patch") else None
        if rec is not None:
            one["qualified"] = heads.qualified(clone, p.head)
            bound = evidence_commit(p, docs_open, run.tips[docs])
            if not isinstance(bound, str):
                commit, number = bound
                if number is not None:
                    ensure(docs_clone, commit, number)
                one["evidence_commit"] = commit
                one["committed"] = sorted(heads.blobs(docs_clone, commit, folder(rec)).values())
                runbook = f"E2E/{rec.minor}/e2e.md"
                if runbook in head:
                    one["rules"] = _rules(parse(head[runbook].data.decode("utf-8")), records, k[3], one["qualified"],
                                          run.hosts, set(one["committed"]))
        out["pulls"][f"{full}#{p.number}"] = one
    return out


def judge_c3(ours: dict, theirs: dict) -> tuple[dict, bool]:
    named = [f"run.{k}" for k in differences(ours["run"], theirs["run"])]
    for key in sorted(set(ours["pulls"]) | set(theirs["pulls"])):
        a, b = ours["pulls"].get(key, {}), theirs["pulls"].get(key, {})
        label = f"{key.rpartition('/')[2]}"
        named += [f"{label}.{k}" for k in differences(a, b)]
    observed = {"differ": named, "pulls": len(ours["pulls"]),
                "compared": sorted({k for one in ours["pulls"].values() for k in one})}
    return observed, not named and bool(ours["pulls"])


# -- the run ----------------------------------------------------------------------------------------

def main(evidence: Path, fixture: dict, home: Path | None, pacer=None, host_api=None) -> int:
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
    work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-compute-"))
    hashes = {}
    try:
        try:
            about = api.get(f"repos/{docs}")
            tip = api.get(f"repos/{docs}/git/ref/heads/{about.body['default_branch']}").body["object"]["sha"]
            env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": docs, "GITHUB_SHA": tip, "GITHUB_RUN_ID": "1"}
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store = work / "store"
            started = time.monotonic()
            digest = fetch(env, store, now, get=overlay)
            record = read(store, digest)
            decision = compute_module.decide(record)
            data = dump(decision)
            hashes = {"record_sha256": digest, "decision_sha256": hashlib.sha256(data).hexdigest(),
                      "seconds": round(time.monotonic() - started, 1)}
        except Exception as exc:     # a failed run still leaves its results, with no login in them
            cell("E2E-C1 a real decision", "the run ends with a decision that load accepts",
                 {"reason": fetch_driver.unnamed(f"{type(exc).__name__}: {exc}", names)}, False)
            decision = None
        if decision is not None:
            considered = fetch_driver.considered_pulls(record, docs)
            observed, passed = judge_c1(decision, considered)
            cell("E2E-C1 a real decision",
                 "a decision load accepts, one pull entry for each considered pull request, no merge, and the review gate's "
                 "owner finding on each pull request read; every other gate's finding recorded",
                 {**hashes, **observed, "findings": scrubbed(decision, names)}, passed)

            child = subprocess.run([sys.executable, "-I", "-B", "-c", _CHILD, str(SKILL), str(store), digest],
                                   capture_output=True, text=True, cwd=str(work),
                                   env={"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {})
            got = json.loads(child.stdout) if child.returncode == 0 else {"stderr": fetch_driver.unnamed(child.stderr[-2000:], names)}
            cell("E2E-C2 no process, no socket",
                 "a child Python whose audit hook refuses every process and connection computes the decision from the store "
                 "and gives the same sha256",
                 {"exit": child.returncode, "hook_refuses": got.get("hook_refuses"), "host_modules": got.get("host_modules"),
                  "same": got.get("decision_sha256") == hashes["decision_sha256"]},
                 child.returncode == 0 and got.get("decision_sha256") == hashes["decision_sha256"]
                 and got.get("hook_refuses") == {"subprocess.Popen": True, "socket.connect": True} and got.get("host_modules") == [])

            if home is None:
                cell("E2E-C3 the decision equals the host's reading", "needs --home", {}, None)
            else:
                try:
                    if host_api is None:
                        from commands.probes import run_tool
                        from commands.protections import Api
                        host_api = fetch_driver.Paced(Api(run_tool), pacer)
                    ours = compute_inputs(record)
                    theirs = host_inputs(home, record, host_api, files, ledger if overlay.ledger_on else None)
                    observed, passed = judge_c3(ours, theirs)
                except Exception as exc:
                    observed, passed = {"reason": fetch_driver.unnamed(f"{type(exc).__name__}: {exc}", names)}, False
                cell("E2E-C3 the decision equals the host's reading",
                     "for each pull request, every input compute read from the record matches the host's own reading of it, "
                     "and the three rules of the cells answer alike over both; a difference names its input",
                     observed, passed)
    finally:
        remove_tree(work)
        removed = not work.exists()
    stand_ins = {"owner_files": sorted(files), "ledger": overlay.ledger_on, "pull_author": overlay.pull_author}
    results = {"run": run_id, "cells": results_cells, "stand_ins": stand_ins, "requests": overlay.requests,
               "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if results_cells and all(c["result"] == "pass" for c in results_cells) and removed else 1


# The child of E2E-C2: its audit hook comes before every import, so nothing it loads can start a
# process or open a connection; it proves the hook refuses both, then computes the decision.
_CHILD = '''import sys

REFUSED = {"subprocess.Popen", "_winapi.CreateProcess", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
           "os.forkpty", "os.startfile", "socket.connect"}


class Refused(Exception):
    pass


def hook(event, args):
    if event in REFUSED:
        raise Refused(event)


sys.addaudithook(hook)
sys.path.insert(0, sys.argv[1])
import hashlib
import json
import socket
import subprocess
from pathlib import Path

refuses = {}
try:
    subprocess.Popen([sys.executable, "-c", "pass"])
    refuses["subprocess.Popen"] = False
except Refused:
    refuses["subprocess.Popen"] = True
try:
    socket.create_connection(("127.0.0.1", 9), timeout=1)
    refuses["socket.connect"] = False
except Refused:
    refuses["socket.connect"] = True
except OSError:
    refuses["socket.connect"] = False

from verify.compute import decide
from verify.decision import dump
from verify.record import read

data = dump(decide(read(Path(sys.argv[2]), sys.argv[3])))
host = sorted({name.split(".")[0] for name in sys.modules} & {"gates", "ledger", "commands", "supervisor", "obligations"})
print(json.dumps({"hook_refuses": refuses, "host_modules": host, "decision_sha256": hashlib.sha256(data).hexdigest()}))
'''


if __name__ == "__main__":
    if os.environ.get(FLAG) != "1" or not os.environ.get("GH_TOKEN"):
        print(f"skipped: set {FLAG}=1 and GH_TOKEN to run the live compute")
        sys.exit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="the fetch driver's fixture")
    parser.add_argument("--home", type=Path, help="a host's home with the clones under repos/")
    args = parser.parse_args()
    sys.exit(main(args.evidence, json.loads(args.fixture.read_bytes().decode("utf-8")), args.home,
                  pacer=fetch_driver.Pacer(fetch_driver.gh_budget)))
