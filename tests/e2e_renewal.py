"""Live e2e on GitHub: Windows keeps renewing the lease and WSL watches. Then the
renewals stop, Windows loses its authority, and WSL claims only after that. The windows are short here. The temporary ledger
branch is deleted.

    python tests/e2e_renewal.py --evidence <dir>
"""

from __future__ import annotations

import argparse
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
from ledger import lease as L  # noqa: E402
from ledger.lease import HolderClock, LeaseObserver  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor.progress import Facts  # noqa: E402
from supervisor.renewal import Renewal  # noqa: E402

DISTRO = "Ubuntu-24.04"
URL = "https://github.com/MONTBRAIN/vadgr-docs.git"
INTERVAL, SAFETY, TAKEOVER = 5.0, 25.0, 60.0
MOVING = Facts(0, None, "", False, False, None)
IDLE = Facts(None, None, "", False, False, None)


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                          stdin=subprocess.DEVNULL, env=env, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def worker(mode: str, home: Path, branch: str, host: str) -> dict:
    """Both hosts record the shared time of day of what they may do."""
    ledger = Ledger(home / "ledger", host, URL, branch=branch, retry_window_s=20)
    ledger.create_or_join(Lease("e2e-holder", 1, 0, int(TAKEOVER)))
    r = Renewal(ledger, HolderClock(SAFETY, time.monotonic), LeaseObserver(TAKEOVER, time.monotonic),
                interval_s=INTERVAL, stuck_s=5400)
    start, may, kinds, claimed, claimable = time.time(), [], [], None, None
    while time.time() - start < 210:
        moving = mode == "holder" and time.time() - start < 60
        step = r.step(MOVING if moving else IDLE)
        if step.kind != "waiting":
            kinds.append(step.kind)
        if r.may_act():
            may.append(time.time())
        fencing = r.may_claim()
        if mode == "observer" and fencing is not None:
            claimable = time.time()
            claimed = L.claim(ledger, fencing).value
            break
        if mode == "holder" and kinds[-1:] == ["watching"]:
            break
        time.sleep(0.5)
    return {"mode": mode, "first_may_act": may[0] if may else None, "last_may_act": may[-1] if may else None,
            "renewals": kinds.count("renewed"), "kinds": sorted(set(kinds)), "claimable_at": claimable,
            "claim": claimed, "lease": ledger.lease().__dict__}


def spawn(where: str, mode: str, home: str, branch: str, host: str) -> subprocess.Popen:
    tail = ["--worker", mode, "--home", home, "--branch", branch, "--host", host]
    if where == "windows":
        cmd = [sys.executable, "-B", str(HERE), *tail]
    else:
        here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
        cmd = wsl("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                  "GIT_CONFIG_VALUE_0=!gh auth git-credential", "python3", "-B", here, *tail)
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)


def main(evidence: Path) -> int:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id, branch = f"renewal-{stamp}", f"e2e-ledger-{stamp}"
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
    wsl_home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{run_id}"
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def left() -> list[str]:
        r = call(["git", "ls-remote", "--heads", URL, branch], cwd=HERE.parent)
        assert r.returncode == 0, r.stderr
        return r.stdout.split()

    try:
        seed = Ledger(work / "seed", "e2e-holder", URL, branch=branch)
        seed.create_or_join(Lease("e2e-holder", 1, 0, int(TAKEOVER)))
        procs = {"holder": spawn("windows", "holder", str(work / "h"), branch, "e2e-holder"),
                 "observer": spawn("wsl", "observer", wsl_home, branch, "e2e-observer")}
        got = {}
        for name, p in procs.items():
            stdout, stderr = p.communicate(timeout=400)
            try:
                got[name] = json.loads(stdout.splitlines()[-1])
            except (ValueError, IndexError):
                got[name] = {"error": stderr[-1500:]}
        h, o = got["holder"], got["observer"]
        cell("E2E-RB1 renewed", "the holder renews several times on GitHub and may act", h,
             h.get("renewals", 0) >= 4 and h.get("first_may_act") is not None)
        gap = (o["claimable_at"] - h["last_may_act"]) if o.get("claimable_at") and h.get("last_may_act") else None
        cell("E2E-RB2 never both", "the holder's last authority ends before the observer may claim",
             {"observer": o, "seconds_between": round(gap, 1) if gap is not None else None}, gap is not None and gap > 0)
        seed.fetch()
        lease = seed.remote_lease()
        cell("E2E-RB3 claimed", "the observer's claim is on GitHub with the next fencing number, and the old holder "
             "only watches", {"lease": lease.__dict__, "claim": o.get("claim"), "holder_kinds": h.get("kinds")},
             o.get("claim") == "claimed" and lease.holder == "e2e-observer" and lease.fencing_number == 2
             and "watching" in h.get("kinds", []))
    finally:
        if left():
            call(["git", "push", "-q", URL, f":refs/heads/{branch}"], cwd=HERE.parent)
        cleaned = left() == []
        call(wsl("rm", "-rf", wsl_home))
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "remote": URL, "branch_deleted": cleaned,
                  "windows_s": {"interval": INTERVAL, "safety": SAFETY, "takeover": TAKEOVER},
                  "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                  "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                  "cells": cells}
        (out / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "deleted" if cleaned else "NOT DELETED", flush=True)
    return 0 if len(cells) == 3 and all(c["result"] == "pass" for c in cells) and cleaned else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--worker")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--branch")
    parser.add_argument("--host")
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.worker, args.home, args.branch, args.host)), flush=True)
        sys.exit(0)
    sys.exit(main(args.evidence))
