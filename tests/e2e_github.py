"""Live e2e of the ledger library against GitHub, with two real hosts.

The Windows host runs this file as the orchestrator and as one host; the
WSL host runs it as the other host through wsl.exe. Both write to one
temporary orphan branch of the real repository, which the run deletes at
the end. Each cell records what it expected, what it observed and its
verdict in results.json under the evidence directory.

    python tests/e2e_github.py run --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger, PushOutcome  # noqa: E402

REMOTE = "https://github.com/MONTBRAIN/vadgr-docs.git"
WIN, WSL = "vadgr-win-01", "vadgr-wsl-01"
DISTRO = "Ubuntu-24.04"


# -- the worker, which runs on either host ----------------------------------

def barrier(sync: Path, host: str, step: str) -> None:
    (sync / f"{step}.{host}.ready").write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 180
    while not (sync / f"{step}.go").exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"{host}: no go signal for {step}")
        time.sleep(0.02)


def worker(args) -> dict:
    sync = Path(args.sync)
    led = Ledger(Path(args.clone), args.host, args.remote, branch=args.branch)
    if args.step == "create":
        barrier(sync, args.host, args.step)
        outcome = led.create_or_join(Lease(args.host, 1, 0, 900))
        reflog = subprocess.run(["git", "reflog", "show", "--format=%gs", f"refs/heads/{args.branch}"],
                                cwd=args.clone, capture_output=True, text=True).stdout.splitlines()
        return {"outcome": outcome, "built_own_root": any(l.startswith("commit (initial)") for l in reflog)}
    led.create_or_join(None)
    if args.step == "append":
        ids, outcomes = [], []
        barrier(sync, args.host, args.step)
        for n in range(args.count):
            ids.append(led.append("event", {"n": n, "host": args.host}).id)
            for _ in range(60):
                outcome = led.push()
                outcomes.append(outcome.value)
                if outcome is PushOutcome.PUSHED:
                    break
        return {"ids": ids, "outcomes": outcomes, "pending": led.pending()}
    if args.step == "claim-race":
        kept = led.append("event", {"kept": args.host}).id
        prepared = L.prepare_claim(led, args.expected)
        barrier(sync, args.host, args.step)
        first = led.push().value
        second = led.push().value
        return {"kept": kept, "prepared": prepared, "first": first, "second": second,
                "lease": led.lease().__dict__}
    if args.step == "claim":
        return {"outcome": L.claim(led, args.expected).value, "lease": led.lease().__dict__}
    raise SystemExit(f"unknown step {args.step}")


# -- the orchestrator, which runs on the Windows host ------------------------

def to_wsl_path(path: Path) -> str:
    out = subprocess.run(["wsl.exe", "-d", DISTRO, "-e", "wslpath", "-a", str(path)],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


class Run:
    def __init__(self, evidence: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id = f"ledger-{stamp}"
        self.branch = f"e2e-{self.run_id}"
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.sync = self.evidence / "sync"
        self.sync.mkdir()
        self.wsl_clone = f"/tmp/{self.run_id}/{WSL}"
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()

    def win_ledger(self, host: str = WIN, **kw) -> Ledger:
        return Ledger(self.work / host, host, REMOTE, branch=self.branch, **kw)

    def probe(self) -> Ledger:
        p = Ledger(self.work / f"probe-{time.monotonic_ns()}", "probe", REMOTE, branch=self.branch)
        p.create_or_join(None)
        return p

    def spawn(self, host: str, step: str, **extra) -> subprocess.Popen:
        common = ["--remote", REMOTE, "--branch", self.branch, "--host", host, "--step", step]
        for key, value in extra.items():
            common += [f"--{key}", str(value)]
        if host == WSL:
            cmd = ["wsl.exe", "-d", DISTRO, "--", "env", "GIT_CONFIG_COUNT=1",
                   "GIT_CONFIG_KEY_0=credential.helper", "GIT_CONFIG_VALUE_0=!gh auth git-credential",
                   "python3", to_wsl_path(HERE), "worker", "--clone", self.wsl_clone,
                   "--sync", to_wsl_path(self.sync), *common]
        else:
            cmd = [sys.executable, str(HERE), "worker", "--clone", str(self.work / host),
                   "--sync", str(self.sync), *common]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def both(self, step: str, **extra) -> dict:
        procs = {h: self.spawn(h, step, **extra) for h in (WIN, WSL)}
        deadline = time.monotonic() + 300
        while not all((self.sync / f"{step}.{h}.ready").exists() for h in procs):
            if time.monotonic() > deadline or any(p.poll() not in (None, 0) for p in procs.values()):
                break
            time.sleep(0.05)
        (self.sync / f"{step}.go").write_text("go", encoding="utf-8")
        results = {}
        for h, p in procs.items():
            out, err = p.communicate(timeout=900)
            if p.returncode != 0:
                raise RuntimeError(f"{h} {step} failed: {err.strip()[-2000:]}")
            results[h] = json.loads(out.strip().splitlines()[-1])
        return results

    def one(self, host: str, step: str, **extra) -> dict:
        p = self.spawn(host, step, **extra)
        out, err = p.communicate(timeout=900)
        if p.returncode != 0:
            raise RuntimeError(f"{host} {step} failed: {err.strip()[-2000:]}")
        return json.loads(out.strip().splitlines()[-1])

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def execute(self) -> int:
        try:
            self.c1_creation_race()
            self.c2_concurrent_appends()
            self.c3_claim_race()
            self.c4_deposed_conductor()
            self.c5_refused_remote_is_pending()
            self.c6_no_workflow_runs()
        finally:
            self.cleanup()
            self.write()
        return 0 if all(c["result"] == "pass" for c in self.cells) else 1

    def c1_creation_race(self) -> None:
        r = self.both("create")
        outcomes = sorted(v["outcome"] for v in r.values())
        winner = next(h for h, v in r.items() if v["outcome"] == "created")
        lease = self.probe().lease()
        self.cell("E2E-L1 creation race", "one host creates the branch, the other joins, the lease names the creator",
                  {"outcomes": r, "both_built_a_root": all(v["built_own_root"] for v in r.values()),
                   "lease_on_github": lease.__dict__},
                  outcomes == ["created", "joined"] and lease.holder == winner and lease.fencing_number == 1)

    def c2_concurrent_appends(self) -> None:
        count = 15
        r = self.both("append", count=count)
        probe = self.probe()
        got = {h: [x.id for x in probe.records(h)] for h in (WIN, WSL)}
        in_order = {h: got[h] == r[h]["ids"] for h in (WIN, WSL)}
        ok = all(in_order[h] and r[h]["pending"] == 0 for h in (WIN, WSL))
        merges = int(subprocess.run(["git", "rev-list", "--count", "--merges", "HEAD"], cwd=probe.clone,
                                    capture_output=True, text=True, check=True).stdout.strip())
        self.cell("E2E-L2 concurrent appends", f"{count} records from each host arrive on GitHub in order, none lost",
                  {"merge_commits_on_github": merges, "records_on_github": {h: len(v) for h, v in got.items()},
                   "ids_on_github_match_in_order": in_order, "push_outcomes": {h: r[h]["outcomes"] for h in r},
                   "pending_after": {h: r[h]["pending"] for h in r}}, ok)

    def c3_claim_race(self) -> None:
        fencing = self.probe().lease().fencing_number
        r = self.both("claim-race", expected=fencing)
        firsts = sorted(v["first"] for v in r.values())
        winner = next((h for h, v in r.items() if v["first"] == "pushed"), None)
        loser = next((h for h, v in r.items() if v["first"] == "lease-lost"), None)
        probe = self.probe()
        lease = probe.lease()
        kept_ids = {h: [x.id for x in probe.records(h)] for h in (WIN, WSL)}
        kept_on_github = {h: r[h]["kept"] in kept_ids[h] for h in (WIN, WSL)}
        ok = (
            firsts == ["lease-lost", "pushed"]
            and all(v["prepared"] and v["second"] == "pushed" for v in r.values())
            and lease.holder == winner and lease.fencing_number == fencing + 1
            and all(kept_on_github.values())
        )
        self.cell("E2E-L3 claim race", "two hosts claim the same fencing number, one wins and the other gets lease-lost, "
                  "and the losing host's ordinary record is still written",
                  {"results": r, "winner": winner, "loser": loser, "lease_on_github": lease.__dict__,
                   "kept_on_github": kept_on_github}, ok)

    def c4_deposed_conductor(self) -> None:
        win = self.win_ledger()
        win.create_or_join(None)
        win.fetch()
        win.merge_remote()
        if win.lease().holder != WIN:
            claimed = L.claim(win, win.lease().fencing_number)
            assert claimed is L.ClaimOutcome.CLAIMED, claimed
        assignment = L.write_conductor_record(win, "assignment", {"item": "e2e"})
        plain = win.append("event", {"after": "assignment"})
        taken = self.one(WSL, "claim", expected=win.lease().fencing_number)
        first = win.push(strict=True)
        second = win.push()
        probe = self.probe()
        ids = [x.id for x in probe.records(WIN)]
        ok = (taken["outcome"] == "claimed" and first is PushOutcome.LEASE_LOST and second is PushOutcome.PUSHED
              and assignment.id not in ids and plain.id in ids and probe.lease().holder == WSL)
        self.cell("E2E-L4 deposed conductor", "the assignment written before the takeover never reaches GitHub; "
                  "the plain record after it does",
                  {"wsl_claim": taken["outcome"], "push_after_takeover": first.value, "push_again": second.value,
                   "assignment_on_github": assignment.id in ids, "plain_on_github": plain.id in ids,
                   "lease_on_github": probe.lease().__dict__}, ok)

    def c5_refused_remote_is_pending(self) -> None:
        win = self.win_ledger(retry_window_s=10)
        rec = win.append("event", {"cell": "refused-remote"})
        url = REMOTE.replace("vadgr-docs", "vadgr-docs-does-not-exist")
        subprocess.run(["git", "remote", "set-url", "origin", url], cwd=win.clone, check=True)
        t0 = time.monotonic()
        outcome = win.push()
        waited = round(time.monotonic() - t0, 1)
        pending = win.pending()
        subprocess.run(["git", "remote", "set-url", "origin", REMOTE], cwd=win.clone, check=True)
        after = win.push()
        on_github = rec.id in [x.id for x in self.probe().records(WIN)]
        self.cell("E2E-L5 refused remote", "when the remote refuses every push the record waits, kept, past the retry window, "
                  "and reaches the remote once it accepts pushes again",
                  {"outcome": outcome.value, "waited_s": waited, "pending": pending, "after": after.value,
                   "on_github": on_github},
                  outcome is PushOutcome.PENDING and pending == 1 and after is PushOutcome.PUSHED and on_github)

    def c6_no_workflow_runs(self) -> None:
        time.sleep(20)
        out = subprocess.run(["gh", "run", "list", "--repo", "MONTBRAIN/vadgr-docs", "--branch", self.branch,
                              "--json", "databaseId,workflowName", "--limit", "50"],
                             capture_output=True, text=True, check=True)
        runs = json.loads(out.stdout)
        self.cell("E2E-L6 no workflow runs", "pushes to the orphan branch start no workflow",
                  {"runs": runs}, runs == [])

    def cleanup(self) -> None:
        subprocess.run(["git", "push", "-q", REMOTE, "--delete", self.branch],
                       cwd=HERE.parent, capture_output=True, text=True)
        # A read that failed is never proof that the branch is gone.
        left = subprocess.run(["git", "ls-remote", "--heads", REMOTE, self.branch],
                              cwd=HERE.parent, capture_output=True, text=True)
        self.cleaned = left.returncode == 0 and left.stdout.strip() == ""
        subprocess.run(["wsl.exe", "-d", DISTRO, "--", "rm", "-rf", f"/tmp/{self.run_id}"], capture_output=True)
        shutil.rmtree(self.work, ignore_errors=True)
        shutil.rmtree(self.sync, ignore_errors=True)

    def write(self) -> None:
        def version(cmd):
            return subprocess.run(cmd, capture_output=True, text=True).stdout.strip().replace("\0", "")
        result = {
            "run_id": self.run_id, "branch": self.branch, "started": self.started,
            "finished": datetime.now(timezone.utc).isoformat(), "remote": REMOTE,
            "hosts": {WIN: {"python": sys.version.split()[0], "git": version(["git", "--version"])},
                      WSL: {"distro": DISTRO,
                            "git": version(["wsl.exe", "-d", DISTRO, "--", "git", "--version"]),
                            "python": version(["wsl.exe", "-d", DISTRO, "--", "python3", "--version"])}},
            "skill_commit": version(["git", "-C", str(HERE.parents[1]), "rev-parse", "HEAD"]),
            "branch_deleted": getattr(self, "cleaned", False),
            "cells": self.cells,
        }
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"run_id": self.run_id, "deleted": result["branch_deleted"],
                          "results": [(c["id"], c["result"]) for c in self.cells]}, indent=1))


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    r = sub.add_parser("run")
    r.add_argument("--evidence", required=True)
    w = sub.add_parser("worker")
    for name in ("remote", "branch", "host", "step", "clone", "sync"):
        w.add_argument(f"--{name}", required=True)
    w.add_argument("--count", type=int, default=0)
    w.add_argument("--expected", type=int, default=0)
    args = ap.parse_args()
    if args.mode == "worker":
        print(json.dumps(worker(args)), flush=True)
        return 0
    return Run(Path(args.evidence)).execute()


if __name__ == "__main__":
    sys.exit(main())
