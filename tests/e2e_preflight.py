"""Live e2e: the preflight with this machine's real GitHub quota, model
service and agent login, on the Windows host and the WSL host, against a local
control branch and ledger. Nothing is pushed to GitHub.

    python tests/e2e_preflight.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands import probes  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import preflight as P  # noqa: E402
from tests.control_support import VERSION_ONE  # noqa: E402

DISTRO = "Ubuntu-24.04"
HOST = "vadgr-win-01"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                          stdin=subprocess.DEVNULL, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def worker(root: Path) -> dict:
    """Runs on either host, with everything local but the three services."""
    root.mkdir(parents=True, exist_ok=True)
    remote, owner, phone = root / "remote.git", root / "owner", root / "phone"
    git = lambda cwd, *a: call(["git", *a], cwd=cwd, check=True)  # noqa: E731
    git(root, "init", "-q", "--bare", str(remote))
    git(root, "init", "-q", "-b", "control", str(owner))
    for key, value in (("user.name", "owner"), ("user.email", "o@vadgr.invalid"), ("commit.gpgsign", "false")):
        git(owner, "config", key, value)
    git(owner, "remote", "add", "origin", remote.as_uri())

    def write(name: str, text: str | None) -> None:
        (owner / name).unlink() if text is None else (owner / name).write_text(text, encoding="utf-8")
        git(owner, "add", "-A")
        git(owner, "commit", "-q", "-m", f"set {name}")
        git(owner, "push", "-q", "origin", "control")

    write("hosts.json", json.dumps(VERSION_ONE))
    ledger = Ledger(root / "ledger", HOST, remote.as_uri())
    ledger.create_or_join(Lease(HOST, 1, 0, 900))
    git(root, "init", "-q", str(phone))
    git(phone, "remote", "add", "origin", remote.as_uri())
    view, enabled = LedgerView(phone), root / "enabled"

    def check(host: str = HOST, **changes) -> dict:
        inputs = P.Inputs(host_id=host, refresh=view.refresh, host_map=view.host_map, enabled=enabled.exists,
                          halted=view.halted, records=view.records, quota=lambda: P.read_quota(probes.run_tool),
                          model=P.read_model, agent=lambda: probes.agent(probes.run_tool), now=view.now)
        v = P.check(P.Inputs(**{**inputs.__dict__, **changes}))
        return {"code": v.code, "reason": v.reason[:160], "until": v.until.isoformat() if v.until else None}

    out = {"quota": P.read_quota(probes.run_tool), "model": P.read_model().result,
           "agent": probes.agent(probes.run_tool).result}
    out["not_enabled"] = check()
    enabled.write_text("x")
    out["ready"] = check()
    out["other_host"] = check("vadgr-nobody-01")
    write("HALT", "")
    out["halted"] = check()
    write("HALT", None)
    ledger.append("stop", {"stop": "owner", "state": "set", "until": None, "reason": "e2e"})
    ledger.push()
    out["stopped"] = check()
    ledger.append("stop", {"stop": "owner", "state": "cleared", "until": None, "reason": ""})
    ledger.append("stop", {"stop": "budget", "state": "set", "until": None, "reason": "spent"})
    ledger.push()
    out["budget"] = check()
    ledger.append("stop", {"stop": "budget", "state": "cleared", "until": None, "reason": ""})
    ledger.push()
    out["no_service"] = check(model=lambda: P.read_model(("127.0.0.1", 9), timeout_s=3))
    remote.rename(root / "away")
    out["unreadable"] = check()
    return out


class Run:
    def __init__(self, evidence: Path):
        self.run_id = "preflight-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def on(self, where: str, number: int) -> None:
        if where == "windows":
            r = call([sys.executable, "-B", str(HERE), "--worker", str(self.work / "w")])
        else:
            home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
            here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
            r = call(wsl("bash", "-lc", 'python3 -B "$1" --worker "$2"; rm -rf "$2"', "sh", here, home))
        try:
            got = json.loads(r.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            got = {"error": r.stderr[-1500:]}
        logged_in = got.get("agent") == "pass"
        codes = {k: v["code"] for k, v in got.items() if isinstance(v, dict) and "code" in v}
        want = {"not_enabled": 4, "other_host": 5, "halted": 3, "stopped": 8, "budget": 9, "unreadable": 7,
                "ready": 0 if logged_in else P.WAIT, "no_service": P.WAIT}
        self.cell(f"E2E-Y{number} codes on {where}", "each state gives its own code, and a session may start only when "
                  "every fact is good", got, codes == want)
        self.cell(f"E2E-Y{number + 1} services on {where}", "the quota is a number, the model service answers, and the "
                  "login is what the agent CLI says", {k: got.get(k) for k in ("quota", "model", "agent")},
                  bool(got.get("quota")) and got.get("model") == "pass" and got.get("agent") in ("pass", "fail"))

    def execute(self) -> int:
        try:
            self.on("windows", 1)
            self.on("wsl", 3)
            said = json.loads(call([shutil.which("claude"), "auth", "status", "--json"]).stdout)
            private = [str(said[k]) for k in ("email", "orgName", "orgId") if said.get(k)]
            text = json.dumps(self.cells)
            self.cell("E2E-Y5 privacy", "no account detail is in any answer", {"found": sum(p in text for p in private)},
                      not any(p in text for p in private))
        finally:
            shutil.rmtree(self.work, ignore_errors=True)
            result = {"run_id": self.run_id, "started": self.started,
                      "finished": datetime.now(timezone.utc).isoformat(),
                      "python": sys.version.split()[0], "cells": self.cells,
                      "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                      "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip()}
            (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8",
                                                        newline=chr(10))
            print(self.run_id, flush=True)
        return 0 if len(self.cells) == 5 and all(c["result"] == "pass" for c in self.cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--worker", type=Path)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.worker)), flush=True)
        sys.exit(0)
    sys.exit(Run(args.evidence).execute())
