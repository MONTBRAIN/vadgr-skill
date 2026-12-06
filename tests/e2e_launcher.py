"""Live e2e: the fixed launcher as a process, from a copy of its own, with
real supervisors of real pairs. A hung supervisor is one that the driver suspends.

    python tests/e2e_launcher.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from revival.launcher import read_attempts, read_marker  # noqa: E402
from supervisor import machine  # noqa: E402
from tests.pair_world import SKILL, World, head  # noqa: E402


def suspend(pid: int) -> None:
    if os.name != "nt":
        os.kill(pid, signal.SIGSTOP)
        return
    import ctypes
    from ctypes import wintypes
    kernel32, ntdll = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x0800, False, pid)          # PROCESS_SUSPEND_RESUME
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    ntdll.NtSuspendProcess(handle)
    kernel32.CloseHandle(wintypes.HANDLE(handle))


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "launcher-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    w = World("vadgr-launch-", supervisor_cycle_s=1, supervisor_hang_limit_s=15, backoff_initial_s=1, backoff_max_s=2)
    app = w.home / "revival" / "app"
    launcher = [str(app / "revival" / "launcher.py"), "--home", str(w.home)]
    left = -1

    def fire() -> dict:
        got = w.run(*launcher)
        return {**got, "count": read_attempts(w.home)["count"], "marker": (read_marker(w.home) or {}).get("kind")}

    try:
        shutil.copytree(SKILL, app, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        a = fire()
        up = w.until(lambda: w.running(w.one), 60)
        first = w.holder()
        b = fire()
        cell("E2E-LA1 nobody", "a firing starts the installed pair, and the next one leaves it alone",
             {"first": a, "second": b, "alive": w.alive().get("phase")},
             a["exit"] == 0 and "started" in a["out"] and up and w.holder() == first and b["count"] == 0
             and b["out"] == "a supervisor runs" and b["marker"] is None)

        racers = [subprocess.Popen([sys.executable, *launcher], cwd=w.work, env=w.env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(4)]
        machine.end(first, w.platform)
        raced = [(p.communicate(timeout=400)[0].strip()[-200:], p.returncode) for p in racers]
        more = fire() if not w.lives() else {"out": "not needed"}
        revived = w.until(lambda: w.running(w.one), 60)
        second = w.holder()
        cell("E2E-LA2 killed, with firings at once", "one new supervisor is up, it holds the lock alone, and no failure of "
             "the pair is counted", {"raced": raced, "more": more, "count": read_attempts(w.home)["count"]},
             revived and second != first and all(code == 0 for _, code in raced) and w.store.read().installed == w.one
             and read_attempts(w.home)["count"] <= 1)

        w.store.completed(w.one)
        (w.home / "supervisor" / "proven").write_text('{"schema": 1, "copies": ["' + w.one + '"]}')
        fire()
        suspend(second.pid)
        early = fire()
        still = second.alive(w.platform)
        time.sleep(17)
        late = fire()
        third_up = w.until(lambda: w.running(w.one), 60)
        third = w.holder()
        cell("E2E-LA3 a hung supervisor", "within the hang limit it is left; past it that process is ended and another is "
             "started; a proven pair counts nothing", {"early": early, "alive_after_early": still, "late": late},
             still and early["out"] == "a supervisor runs" and "hung and ended" in late["out"]
             and not second.alive(w.platform) and third_up and third != second and late["count"] == 0)

        crash = w.commit("crash", lambda skill: (skill / "supervisor" / "process.py").write_text("raise SystemExit(3)\n"))
        machine.end(third, w.platform)
        w.install(crash)
        firings = [fire() for _ in range(5)]
        back = w.until(lambda: w.running(w.one), 60)
        pairs = w.store.read()
        cell("E2E-LA4 a pair that dies at its start", "after the limit the previous pair is the installed one and runs, and "
             "the marker says so", {
                 "firings": [{k: f[k] for k in ("out", "count", "marker")} for f in firings],
                 "installed": pairs.installed == w.one, "order": len(pairs.order)},
             back and pairs.installed == w.one and any("restored" in f["out"] for f in firings))

        said = w.until(lambda: bool(w.recorded("launcher")) and read_marker(w.home) is None, 30)
        cell("E2E-LA5 the marker", "the supervisor that runs next records it once in the ledger and removes it",
             {"ledger": w.recorded("launcher")},
             said and [b["kind"] for b in w.recorded("launcher")] == ["restored"])

        shutil.rmtree(w.home / "ledger" / ".git" / "refs")
        machine.end(w.holder(), w.platform)
        torn = fire()
        healed = w.until(lambda: w.running(w.one), 120)
        fsck = subprocess.run(["git", "fsck", "--full"], cwd=w.home / "ledger", capture_output=True).returncode
        cell("E2E-LA6 a torn ledger", "the launcher needs no ledger: the supervisor is started, repairs it in the same boot, "
             "keeps the torn one aside, and then runs a session",
             {"firing": torn, "phase": w.alive().get("phase"), "reason": w.alive().get("reason"), "fsck": fsck,
              "aside": len(list(w.home.glob("ledger.damaged-*")))},
             torn["exit"] == 0 and "started" in torn["out"] and healed and fsck == 0
             and len(list(w.home.glob("ledger.damaged-*"))) == 1)
    finally:
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": w.platform, "supervisors": len(w.seen), "supervisors_left": left, "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and left == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
