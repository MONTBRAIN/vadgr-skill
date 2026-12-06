"""Live e2e: the revival unit of this system, installed under a name of its
own, fired by the system alone, and removed. HALT holds on the test's control branch, so
no agent session can start whatever tool is on the system's PATH.

    python tests/e2e_units.py --unit windows|linux|wsl --evidence <dir>
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.probes import run_tool  # noqa: E402
from revival import units  # noqa: E402
from supervisor import machine  # noqa: E402
from tests.pair_world import World, head  # noqa: E402

CADENCE_S = 60


def main(kind: str, evidence: Path) -> int:
    commit, dirty = head()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"units-{kind}-{stamp}"
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    w = World("vadgr-unit-", supervisor_cycle_s=2)
    w.owner_writes("HALT", "")
    name = f"e2e-{stamp.lower()}"
    unit = units.Unit(kind, name, w.home, run_tool, cadence_s=CADENCE_S, user_home=Path.home())
    # The systemd files have one name: they are not to be there before.
    mine = [Path.home() / ".config" / "systemd" / "user" / f"vadgr-revival.{n}" for n in ("service", "timer")]
    if kind == "linux" and any(p.exists() for p in mine):
        raise SystemExit("a revival unit of this account is there already")
    left, removed, gone = -1, "not removed", False

    def holding() -> list[int]:
        return [p for p in machine.holders("--hold", w.platform) or [] if p in (machine.holders(str(w.home), w.platform) or [])]

    try:
        why = units.copy_app(w.store.folder(w.one), w.home) or units.keep_path(w.home)
        if why is not None:
            raise RuntimeError(why)
        before = unit.problem()
        installed = unit.install()
        again = unit.install()
        up = w.until(w.lives, 3 * CADENCE_S)
        first = w.holder()
        waits = w.until(lambda: w.alive().get("phase") == "waiting", 30)
        cell(f"E2E-UN1 {kind}", "absent before, installed twice as one, read back, and the system alone starts the "
             "supervisor, which waits under HALT",
             {"before": before, "first": installed, "second": again, "alive": w.alive().get("phase"),
              "reason": w.alive().get("reason")},
             before is not None and installed is None and again is None and up and waits and unit.problem() is None
             and "HALT" in w.alive().get("reason", ""))

        ended = machine.end(first, w.platform)
        if kind == "wsl":
            # It fires every 15 minutes: the held client itself is ended, and the task starts it again.
            held = holding()
            for pid in held:
                at = machine.started(pid, w.platform)
                if at is not None:
                    machine.end(machine.Process(pid, at, machine.boot_id(w.platform)), w.platform)
            observed = {"held": len(held)}
        else:
            observed = {}
        revived = w.until(lambda: w.lives() and w.holder() != first, 3 * CADENCE_S)
        second = w.holder()
        cell(f"E2E-UN2 {kind} killed", "a supervisor that was killed is there again within two cadences, by the system alone",
             {**observed, "killed": ended, "revived": revived, "other": second != first}, ended and revived)

        time.sleep(CADENCE_S + 15)
        same = w.holder()
        if kind == "windows":
            state = run_tool(["schtasks", "/Query", "/TN", f"vadgr\\{name}", "/FO", "CSV", "/NH", "/V"], 60).out
            alone = len([p for p in machine.holders("launcher.py", w.platform) or []
                         if p in (machine.holders(str(w.home), w.platform) or [])]) == 0
            observed, ok = {"launchers_left": not alone, "query": bool(state)}, alone
        elif kind == "linux":
            state = run_tool(["systemctl", "--user", "show", "vadgr-revival.service", "-p", "ActiveState", "-p", "Result"], 60).out
            observed, ok = {"service": state.split()}, "Result=success" in state and "ActiveState=active" not in state
        else:
            observed, ok = {"holding": len(holding())}, len(holding()) >= 1
        cell(f"E2E-UN3 {kind} outlives", "after one more cadence it is the same supervisor, and it outlives the launcher "
             "that started it (on WSL the held client stays instead)", {**observed, "same": same == second,
                                                                         "alive": second.alive(w.platform)},
             ok and same == second and second.alive(w.platform))

        removed = unit.remove()
        for pid in holding():
            at = machine.started(pid, w.platform)
            if at is not None:
                machine.end(machine.Process(pid, at, machine.boot_id(w.platform)), w.platform)
        gone = unit.problem() is not None
        machine.end(second, w.platform)
        stays = not w.until(w.lives, CADENCE_S + 20)
        cell(f"E2E-UN4 {kind} removed", "it reads back as absent, and nothing starts any more",
             {"removed": removed, "absent": gone, "nothing_started": stays}, removed is None and gone and stays)
    finally:
        if not gone:
            unit.remove()
        for pid in holding():
            at = machine.started(pid, w.platform)
            if at is not None:
                machine.end(machine.Process(pid, at, machine.boot_id(w.platform)), w.platform)
        if kind == "linux":
            for path in mine:
                path.unlink(missing_ok=True)
            subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=60)
        clean = unit.problem() is not None
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": w.platform, "supervisors_left": left, "unit_removed": clean, "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        text = w.hidden(result).replace(os.environ.get("COMPUTERNAME", "<no name>"), "<machine>")
        (out / "results.json").write_text(text, encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 and clean else "SOMETHING LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) and left == 0 and clean else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--unit", required=True, choices=("windows", "linux", "wsl"))
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    sys.exit(main(args.unit, args.evidence))
