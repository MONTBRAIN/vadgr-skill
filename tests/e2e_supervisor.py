"""Live e2e: real supervisors raced and killed on native Windows and
on the WSL host, and one WSL distribution restarted under a held lock.

The restart ends only the distribution this run uses, by letting it go idle;
it stops nothing by command, so nothing of the owner's is ended.

    python tests/e2e_supervisor.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
DISTRO = "Ubuntu-24.04"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


class Run:
    def __init__(self, evidence: Path):
        self.run_id = "supervisor-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.wsl_home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
        self.wsl_holder = call(wsl("wslpath", "-a", str(SKILL / "tests" / "supervisor_holder.py")),
                               check=True).stdout.strip()
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()
        self.procs: list[subprocess.Popen] = []

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def home(self, where: str, name: str) -> str:
        return str(self.work / name) if where == "windows" else f"{self.wsl_home}/{name}"

    def supervisor(self, where: str, name: str) -> tuple[subprocess.Popen, dict]:
        if where == "windows":
            cmd = [sys.executable, "-B", str(SKILL / "tests" / "supervisor_holder.py"), "hold",
                   self.home(where, name), "windows"]
        else:
            cmd = wsl("python3", "-B", self.wsl_holder, "hold", self.home(where, name), "wsl")
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p, json.loads(p.stdout.readline())

    def read(self, where: str, name: str, file: str) -> str:
        if where == "windows":
            path = Path(self.home(where, name)) / "supervisor" / file
            return path.read_text(encoding="utf-8") if path.exists() else ""
        return call(wsl("cat", f"{self.home(where, name)}/supervisor/{file}")).stdout

    def kill(self, where: str, p: subprocess.Popen, pid: int) -> None:
        if where == "windows":
            p.kill()
        else:
            # Killing wsl.exe would leave the Linux process; kill that one.
            call(wsl("kill", "-9", str(pid)), check=True)
        p.wait(timeout=60)

    def cells_on(self, where: str, first: int) -> None:
        raced = [self.supervisor(where, "race") for _ in range(4)]
        winners = [(p, got) for p, got in raced if got["started"]]
        named = json.loads(self.read(where, "race", "holder") or "{}")
        nonce = self.read(where, "race", "nonce")
        self.cell(f"E2E-V{first} race on {where}", "of four supervisors one starts, and the nonce and the sidecar are its own",
                  {"started": [g["started"] for _, g in raced], "sidecar": named},
                  len(winners) == 1 and named.get("pid") == winners[0][1]["pid"] and nonce == winners[0][1]["nonce"])
        p, got = winners[0]
        self.kill(where, p, got["pid"])
        left = json.loads(self.read(where, "race", "holder") or "{}")
        q, again = self.supervisor(where, "race")
        now = json.loads(self.read(where, "race", "holder") or "{}")
        self.cell(f"E2E-V{first + 1} killed on {where}", "a killed supervisor frees the lock; the next one has a new nonce "
                  "and names itself", {"sidecar_left": left.get("pid") == got["pid"], "started": again["started"],
                                       "nonce_changed": again["nonce"] != got["nonce"], "sidecar": now},
                  again["started"] and again["nonce"] != got["nonce"] and now.get("pid") == again["pid"])
        q.stdin.write("stop\n")
        q.stdin.flush()
        q.wait(timeout=60)
        self.cell(f"E2E-V{first + 2} closed on {where}", "a closed supervisor leaves the nonce and no sidecar",
                  {"sidecar": self.read(where, "race", "holder"), "nonce": bool(self.read(where, "race", "nonce"))},
                  self.read(where, "race", "holder") == "" and self.read(where, "race", "nonce") == again["nonce"])

    def restart_cell(self) -> None:
        p, got = self.supervisor("wsl", "restart")
        before = json.loads(self.read("wsl", "restart", "holder"))
        # No input and no client: the holder ends when the distribution does.
        call(wsl("kill", "-9", str(got["pid"])))
        p.wait(timeout=60)
        init = call(wsl("ps", "-o", "lstart=", "-p", "1")).stdout.strip()
        time.sleep(40)
        after_init = call(wsl("ps", "-o", "lstart=", "-p", "1")).stdout.strip()
        boot = call(wsl("cat", "/proc/sys/kernel/random/boot_id")).stdout.strip()
        q, again = self.supervisor("wsl", "restart")
        self.cell("E2E-V7 WSL distribution restart", "after an idle restart of the distribution alone, the lock is free, "
                  "the stale sidecar is replaced, and the boot id tells whether the machine restarted",
                  {"distribution_restarted": init != after_init, "kernel_boot_id_same": boot == before["boot"],
                   "started": again["started"], "nonce_changed": again["nonce"] != got["nonce"]},
                  again["started"] and again["nonce"] != got["nonce"])
        q.stdin.write("stop\n")
        q.stdin.flush()
        q.wait(timeout=60)

    def execute(self) -> int:
        try:
            self.cells_on("windows", 1)
            self.cells_on("wsl", 4)
            self.restart_cell()
        finally:
            for p in self.procs:
                if p.poll() is None:
                    p.kill()
            call(wsl("rm", "-rf", self.wsl_home))
            shutil.rmtree(self.work, ignore_errors=True)
            self.write()
        return 0 if len(self.cells) == 7 and all(c["result"] == "pass" for c in self.cells) else 1

    def write(self) -> None:
        def version(cmd):
            return (call(cmd).stdout.replace("\0", "").splitlines() or [""])[0]
        result = {"run_id": self.run_id, "started": self.started, "finished": datetime.now(timezone.utc).isoformat(),
                  "hosts": {"windows": {"python": sys.version.split()[0]},
                            "wsl": {"distro": DISTRO, "kernel": version(wsl("uname", "-r")),
                                    "python": version(wsl("python3", "--version"))}},
                  "skill_commit": version(["git", "-C", str(SKILL), "rev-parse", "HEAD"]),
                  "uncommitted_changes": version(["git", "-C", str(SKILL), "status", "--porcelain", "."]),
                  "cells": self.cells}
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8",
                                                    newline=chr(10))
        print(self.run_id, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(Run(parser.parse_args().evidence).execute())
