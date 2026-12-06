"""Live e2e: the cycle with the real agent tool, cheapest model and
manual permissions, in a temporary home with a temporary ledger. It stops and removes
exactly the sessions it started.

    python tests/e2e_cycle.py --evidence <dir>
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
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import exits, machine  # noqa: E402
from supervisor.alive import Stamp  # noqa: E402
from supervisor.cycle import Cycle, Parts, say_enabled  # noqa: E402
from supervisor.heartbeat import Heartbeat  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.preflight import HALTED, Verdict  # noqa: E402
from supervisor.recovery import Recovery  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.starts import Backoff, Starts  # noqa: E402
from tests.e2e_sessions import CheapCli  # noqa: E402

GO = Verdict(0, "", None)


def main(evidence: Path) -> int:
    def here(*a: str) -> str:
        # A run that cannot name its build is not a result, so it does not start.
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()

    commit, dirty = here("rev-parse", "HEAD"), here("status", "--porcelain", ".")
    run_id = "cycle-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-cycle-")), host_platform()
    home, cli, cells, mine = work / "home", CheapCli(run_tool), [], []
    world = {"verdict": GO, "enabled": True}
    told, phases = [], []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def others() -> set[str]:
        rows = cli.listing()
        if rows is None:
            raise RuntimeError("the sessions cannot be listed")     # a failed read is no answer
        return {r.session_id for r in rows if r.live and r.id not in mine}

    def supervise() -> tuple[Supervisor, Cycle, Parts, Heartbeat]:
        supervisor = Supervisor(home, platform)
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        stamp = Stamp(supervisor.state, supervisor.process, supervisor.nonce, "copy-1")
        beats = Heartbeat(lambda phase: phases.append(phase.name), lambda: stamp.phase, 3600)
        ledger = Ledger(home / "ledger", "vadgr-win-01", remote.as_uri(), lock_path=home / "ledger.lock")
        parts = Parts(
            state=supervisor.state, sessions=Sessions(home, platform, supervisor.nonce, cli), stamp=stamp,
            recovery=Recovery(home, platform, worktree_keys=lambda: [], clones=[home / "ledger"],
                              git_running=lambda: False, reclone=lambda repo: "not here", touch=lambda: stamp.touch()),
            preflight=lambda: world["verdict"], starts=Starts(supervisor.state, "copy-1"), backoff=Backoff(4, 60),
            ticks=lambda token: 0, log=lambda entry: cli.log(entry.id) if entry.id else "",
            boot=lambda: machine.boot_id(platform), beat=beats.beat_now,
            escalate=lambda condition, why: told.append((condition, why)),
            chores={"enabled": lambda: say_enabled(ledger, world["enabled"], datetime.now(timezone.utc))},
            failed_limit=3, grace_s=1200, now=lambda: datetime.now(timezone.utc), monotonic=time.monotonic)
        return supervisor, Cycle(parts), parts, beats

    def once(cycle: Cycle, parts: Parts) -> dict:
        phase = cycle.once()
        entry = parts.sessions.live_main()
        if entry is not None and entry.id is not None and entry.id not in mine:
            mine.append(entry.id)
        return {"phase": phase.name, "reason": phase.reason, "until": phase.until}

    def until(test, cycle: Cycle, parts: Parts, limit_s: float = 60) -> dict:
        deadline = time.monotonic() + limit_s
        while True:
            seen = once(cycle, parts)
            if test(seen) or time.monotonic() > deadline:
                return seen
            time.sleep(1)

    beats = supervisor = None
    try:
        remote = work / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        before = others()
        supervisor, cycle, parts, beats = supervise()
        first = once(cycle, parts)                       # the recovery has no sound ledger clone yet
        cell("E2E-CY1 recovery", "with no sound ledger clone the phase is repairing, nothing starts, and it is escalated",
             {"phase": first, "told": [c for c, _ in told], "sessions": len(mine)},
             first["phase"] == "repairing" and [c for c, _ in told] == ["recovery"] and mine == [])
        Ledger(home / "ledger", "vadgr-win-01", remote.as_uri(), lock_path=home / "ledger.lock").create_or_join(
            Lease("vadgr-win-01", 1, 0, 900))
        second = once(cycle, parts)
        until(lambda seen: parts.sessions.live_main().process is not None, cycle, parts)
        one = parts.sessions.live_main()
        cell("E2E-CY2 start", "once it is sound one real session starts, its process is recorded, and no second starts",
             {"phase": second, "process": one.process is not None, "sessions": len(mine)},
             second["phase"] == "running" and one.process is not None and len(mine) == 1)

        ended = machine.end(one.process, platform)       # from outside, as a crash would
        cli.stop(one.id)
        after = until(lambda seen: seen["phase"] != "running", cycle, parts)
        cell("E2E-CY3 a crash", "a session ended from outside before its first tick is one failed start and a backoff",
             {"ended": ended, "phase": after, "failed": parts.starts.failed, "sessions": len(mine)},
             after["phase"] == "waiting" and after["until"] is not None and parts.starts.failed == 1 and len(mine) == 1)

        again = until(lambda seen: seen["phase"] == "running", cycle, parts)
        until(lambda seen: parts.sessions.live_main().process is not None, cycle, parts)
        two = parts.sessions.live_main()
        cell("E2E-CY4 the next session", "after the backoff one other session starts", {"phase": again, "sessions": len(mine)},
             again["phase"] == "running" and len(mine) == 2 and two.token != one.token)

        supervisor.close()                               # this supervisor ends, its session lives on
        supervisor, cycle, parts, _ = supervise()
        world["verdict"], world["enabled"] = Verdict(HALTED, "HALT by the owner: test", None), False
        halted = once(cycle, parts)
        until(lambda seen: machine.holders(two.token, platform) == [], cycle, parts, 30)
        left = machine.holders(two.token, platform)
        cell("E2E-CY5 a later supervisor under HALT", "it ends the earlier one's session, starts none, counts no failure, "
             "and says in the ledger that the host is not enabled",
             {"phase": halted, "holders": left, "failed": parts.starts.failed, "sessions": len(mine),
              "stops": subprocess.run(["git", "grep", "-c", "not-enabled", "ledger"], cwd=remote, capture_output=True,
                                      text=True).stdout.strip()},
             halted["phase"] == "waiting" and left == [] and parts.starts.failed == 1 and len(mine) == 2
             and subprocess.run(["git", "grep", "-q", "not-enabled", "ledger"], cwd=remote).returncode == 0)

        world["verdict"], world["enabled"] = GO, True
        until(lambda seen: seen["phase"] == "running", cycle, parts)
        until(lambda seen: parts.sessions.live_main().process is not None, cycle, parts)
        three = parts.sessions.live_main()
        exits.write(parts.state, exits.ExitRecord(three.token, 0, "", True, 3, None))
        cli.stop(three.id)
        planned = until(lambda seen: len(mine) == 4, cycle, parts)
        cell("E2E-CY6 a planned exit", "a planned exit with ticks proves the copy and the next session starts with no wait",
             {"phase": planned, "proven": parts.starts.proven, "failed": parts.starts.failed, "sessions": len(mine),
              "other_sessions_same": others() == before},
             planned["phase"] == "running" and len(mine) == 4 and parts.starts.proven and parts.starts.failed == 0
             and others() == before)
    finally:
        if beats is not None:
            beats.stop()
        if supervisor is not None:
            supervisor.close()
        for sid in mine:
            run_tool(["claude", "stop", sid], 120)
            run_tool(["claude", "rm", sid], 120)
        rows = cli.listing()
        removed = rows is not None and not any(r.id in mine for r in rows)
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "sessions_removed": removed,
                  "claude": run_tool(["claude", "--version"], 60).out.strip(), "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "SESSIONS LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
