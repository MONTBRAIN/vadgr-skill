"""Live e2e: the machine lock on two kernels, and the public
status command against GitHub from the Windows host and the WSL host.

The run makes two temporary orphan branches of the real repository, a ledger
and a control branch, and deletes both at the end. On WSL the lock runs with
the platform given as linux: that proves the flock branch on a Linux kernel,
not the WSL host, which has no lock of its own yet.

    python tests/e2e_status.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger, PushOutcome  # noqa: E402
from tests.control_support import VERSION_ONE  # noqa: E402

REMOTE = "https://github.com/MONTBRAIN/vadgr-docs.git"
ABSENT = REMOTE.replace("vadgr-docs", "vadgr-docs-does-not-exist")
WIN, WSL = "vadgr-win-01", "vadgr-wsl-01"
DISTRO = "Ubuntu-24.04"
TAIL = 2                     # the ceiling and the lessons, under the hosts
GH_CREDENTIAL = ["env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                 "GIT_CONFIG_VALUE_0=!gh auth git-credential"]


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "--", *args]


def to_wsl(path: Path) -> str:
    return subprocess.run(["wsl.exe", "-d", DISTRO, "-e", "wslpath", "-a", str(path)],
                          capture_output=True, text=True, check=True).stdout.strip()


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kwargs)


class Run:
    def __init__(self, evidence: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id = f"status-{stamp}"
        self.ledger_branch, self.control_branch = f"e2e-ledger-{stamp}", f"e2e-control-{stamp}"
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        # An idle distribution restarts after some seconds and clears /tmp, so
        # the WSL host works in its home folder, as a real host does.
        home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip()
        self.wsl_work = f"{home}/.vadgr-e2e/{self.run_id}"
        call(wsl("mkdir", "-p", self.wsl_work), check=True)
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    # -- the machine lock ----------------------------------------------------

    def holder(self, where: str, home: str, name: str, mode: str, *extra: str) -> subprocess.Popen:
        worker = SKILL / "tests" / "lock_holder.py"
        if where == "windows":
            cmd = [sys.executable, str(worker), home, "windows", name, mode, *extra]
        else:
            cmd = wsl("python3", "-B", to_wsl(worker), home, "linux", name, mode, *extra)
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def lock_cells(self, where: str, number: int) -> None:
        if where == "windows":
            home = str(self.work / "lock")
            Path(home).mkdir()
            read = lambda n: (Path(home) / n).read_text()  # noqa: E731
            (Path(home) / "counter").write_text("0")
        else:
            home = f"{self.wsl_work}/lock"
            call(wsl("mkdir", "-p", home), check=True)
            call(wsl("sh", "-c", f"printf 0 > {home}/counter"), check=True)
            read = lambda n: call(wsl("cat", f"{home}/{n}"), check=True).stdout  # noqa: E731
        rounds = 100
        racers = [self.holder(where, home, f"vadgr-race-0{n}", "count", str(rounds)) for n in (1, 2)]
        ends = [p.communicate(timeout=300) for p in racers]
        counted = read("counter").strip()
        self.cell(f"E2E-S{number} lock race on {where}",
                  f"two processes raise one unprotected counter {rounds} times each and no raise is lost",
                  {"counter": counted, "exits": [p.returncode for p in racers],
                   "errors": [e.strip()[-300:] for _, e in ends if "Traceback" in e]},
                  counted == str(2 * rounds) and all(p.returncode == 0 for p in racers))

        first = self.holder(where, home, "vadgr-first-01", "hold")
        assert first.stdout.readline().startswith("held")
        named = json.loads(read("machine.holder"))
        second = self.holder(where, home, "vadgr-second-01", "hold")
        time.sleep(3)
        blocked = json.loads(read("machine.holder"))["host_id"] == "vadgr-first-01"
        if where == "windows":
            first.kill()
        else:
            # Killing wsl.exe would leave the Linux process; kill that one.
            call(wsl("kill", "-9", str(named["pid"])), check=True)
        t0 = time.monotonic()
        line = second.stdout.readline()
        waited = round(time.monotonic() - t0, 2)
        now_named = json.loads(read("machine.holder"))["host_id"]
        second.stdin.write("stop\n")
        second.stdin.flush()
        second.communicate(timeout=60)
        first.communicate(timeout=60)
        left = call(wsl("ls", home)).stdout.split() if where != "windows" else [p.name for p in Path(home).iterdir()]
        self.cell(f"E2E-S{number + 1} killed holder on {where}",
                  "the second process waits, takes the lock once the first is killed, and names itself; "
                  "its release removes the holder file",
                  {"second_waited_while_held": blocked, "second_said": line.strip(), "seconds_after_kill": waited,
                   "holder_after": now_named, "files_after_release": sorted(left)},
                  blocked and line.startswith("held") and now_named == "vadgr-second-01"
                  and "machine.holder" not in left)

    # -- status --------------------------------------------------------------

    def ledger(self, host: str) -> Ledger:
        return Ledger(self.work / host, host, REMOTE, branch=self.ledger_branch)

    def owner(self, name: str, text: str | None, subject: str) -> None:
        clone = self.work / "owner"
        if not clone.exists():
            call(["git", "init", "-q", "-b", self.control_branch, str(clone)], check=True)
            for key, value in (("user.name", "e2e-owner"), ("user.email", "e2e-owner@vadgr.invalid"),
                               ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
                call(["git", "config", key, value], cwd=clone, check=True)
            call(["git", "remote", "add", "origin", REMOTE], cwd=clone, check=True)
        if text is None:
            (clone / name).unlink()
        else:
            (clone / name).write_text(text, encoding="utf-8", newline="\n")
        call(["git", "add", "-A"], cwd=clone, check=True)
        call(["git", "commit", "-q", "-m", subject], cwd=clone, check=True)
        call(["git", "push", "-q", "origin", self.control_branch], cwd=clone, check=True)

    def status(self, where: str) -> dict:
        tail = ["--ledger-branch", self.ledger_branch, "--control-branch", self.control_branch]
        if where == "windows":
            cmd = [sys.executable, str(SKILL / "commands" / "status.py"), "--clone", str(self.work / "phone"), *tail]
        else:
            cmd = wsl(*GH_CREDENTIAL, "python3", "-B", to_wsl(SKILL / "commands" / "status.py"),
                      "--clone", f"{self.wsl_work}/phone", *tail)
        r = call(cmd)
        return {"exit": r.returncode, "lines": r.stdout.splitlines(),
                "stderr": r.stderr.replace("\0", "").strip()[-400:]}

    def set_remote(self, url: str, verb: str = "set-url") -> None:
        call(["git", "remote", verb, "origin", url], cwd=self.work / "phone", check=True)
        call(wsl("git", "-C", f"{self.wsl_work}/phone", "remote", verb, "origin", url), check=True)

    def both(self) -> dict:
        return {w: self.status(w) for w in ("windows", "wsl")}

    def status_cells(self) -> None:
        call(["git", "init", "-q", str(self.work / "phone")], check=True)
        call(wsl("git", "init", "-q", f"{self.wsl_work}/phone"), check=True)
        self.set_remote(REMOTE, "add")

        before = self.both()
        self.cell("E2E-S5 no branches yet", "with neither branch on GitHub the command exits 7, and the reason is the branch",
                  before, all(v["exit"] == 7 and v["lines"] == ["LEDGER UNREADABLE, never fetched"]
                              and self.ledger_branch in v["stderr"] and "remote ref" in v["stderr"]
                              for v in before.values()))

        self.owner("hosts.json", json.dumps(VERSION_ONE), "hosts: e2e")
        win, other = self.ledger(WIN), self.ledger(WSL)
        win.create_or_join(Lease(WIN, 1, 0, 900))
        other.create_or_join(None)
        win.append("setup", {"state": "admitted", "reason": ""})
        pushed = [win.push()]
        other.append("setup", {"state": "waiting", "reason": "no archive"})
        pushed.append(other.push())
        assert all(p is PushOutcome.PUSHED for p in pushed), pushed
        got = self.both()
        shape = [r"win-01   \[C\] idle \d+[sm] m1", r"wsl-01   waiting \d+[sm] m1 no archive",
                 r"linux-01 not set up - m1", r"macos-01 not set up - m2"]
        self.cell("E2E-S6 one line per host", "both hosts print the four host lines, the conductor marked",
                  got, all(v["exit"] == 0 and len(v["lines"]) == 4 + TAIL
                           and all(re.fullmatch(s, l) for s, l in zip(shape, v["lines"])) for v in got.values()))

        self.owner("HALT", "", "e2e halt reason")
        halted = self.both()
        self.owner("HALT", None, "clear")
        cleared = self.both()
        want = "HALT by e2e-owner: e2e halt reason"
        self.cell("E2E-S7 HALT", "an empty HALT on GitHub is the first line on both hosts, and is gone once deleted",
                  {"halted": halted, "cleared": cleared},
                  all(v["lines"][0] == want and v["exit"] == 0 for v in halted.values())
                  and not any("HALT" in l for v in cleared.values() for l in v["lines"]))

        claimed = L.claim(other, 1)
        moved = self.both()
        self.cell("E2E-S8 conductor change", "after a claim the mark moves to the new conductor",
                  {"claim": claimed.value, "status": moved},
                  claimed is L.ClaimOutcome.CLAIMED and all(
                      len(v["lines"]) == 4 + TAIL and "[C]" not in v["lines"][0] and "[C]" in v["lines"][1] for v in moved.values()))

        self.owner("hosts.json", "{", "a bad commit")
        bad = self.both()
        self.cell("E2E-S9 bad host map", "one bad commit leaves the last valid map in force", bad,
                  all(v["exit"] == 0 and len(v["lines"]) == 4 + TAIL for v in bad.values()))

        self.set_remote(ABSENT)
        away = self.both()
        self.cell("E2E-S10 unreadable ledger", "a remote that refuses exits 7 and shows the last state with its age",
                  away, all(v["exit"] == 7 and re.fullmatch(r"LEDGER UNREADABLE, state from \d+[sm] ago", v["lines"][0])
                            and len(v["lines"]) == 5 + TAIL for v in away.values()))
        wide = [l for group in (before, got, halted, cleared, moved, bad, away) for v in group.values()
                for l in v["lines"] if len(l) > 40]
        self.cell("E2E-S11 phone screen", "no line of any screen above is longer than 40 columns", {"too_wide": wide},
                  not wide)

    def workflow_cell(self) -> None:
        time.sleep(20)
        runs = {b: json.loads(call(["gh", "run", "list", "--repo", "MONTBRAIN/vadgr-docs", "--branch", b, "--json",
                                    "databaseId,workflowName", "--limit", "50"], check=True).stdout)
                for b in (self.ledger_branch, self.control_branch)}
        self.cell("E2E-S12 no workflow runs", "pushes to both orphan branches start no workflow", runs,
                  not any(runs.values()))

    def execute(self) -> int:
        try:
            self.lock_cells("windows", 1)
            self.lock_cells("wsl", 3)
            self.status_cells()
            self.workflow_cell()
        finally:
            self.cleanup()
            self.write()
        return 0 if len(self.cells) == 12 and all(c["result"] == "pass" for c in self.cells) and self.cleaned else 1

    def cleanup(self) -> None:
        left = []
        for branch in (self.ledger_branch, self.control_branch):
            call(["git", "push", "-q", REMOTE, "--delete", branch], cwd=HERE.parent)
            probe = call(["git", "ls-remote", "--heads", REMOTE, branch], cwd=HERE.parent)
            left.append(probe.returncode != 0 or bool(probe.stdout.strip()))
        self.cleaned = not any(left)
        call(wsl("rm", "-rf", self.wsl_work))
        call(wsl("rmdir", self.wsl_work.rsplit("/", 1)[0]))
        shutil.rmtree(self.work, ignore_errors=True)

    def write(self) -> None:
        def version(cmd):
            return call(cmd).stdout.strip().replace("\0", "")
        result = {
            "run_id": self.run_id, "branches": [self.ledger_branch, self.control_branch],
            "started": self.started, "finished": datetime.now(timezone.utc).isoformat(), "remote": REMOTE,
            "hosts": {"windows": {"python": sys.version.split()[0], "git": version(["git", "--version"]),
                                  "os": version(["cmd", "/c", "ver"])},
                      "wsl": {"distro": DISTRO, "kernel": version(wsl("uname", "-r")),
                              "git": version(wsl("git", "--version")),
                              "python": version(wsl("python3", "--version"))}},
            "skill_commit": version(["git", "-C", str(SKILL), "rev-parse", "HEAD"]),
            "uncommitted_changes": version(["git", "-C", str(SKILL), "status", "--porcelain", "."]),
            "branches_deleted": self.cleaned, "cells": self.cells,
        }
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(self.run_id, "deleted" if self.cleaned else "NOT DELETED", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(Run(parser.parse_args().evidence).execute())
