"""Live e2e: a real supervisor and real background sessions that read
SKILL.md and run the loop, in a temporary home with a local ledger. A forwarder on PATH
gives each session the cheapest model and an allow-list of tools in place of bypassed
permissions, and forwards everything else to the real agent tool. It stops and removes
exactly the sessions of its own folder.

    python tests/e2e_loop.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.probes import run_tool  # noqa: E402
from effects.hook import settings  # noqa: E402
from revival.units import link_skill  # noqa: E402
from supervisor import exits, machine, ticks  # noqa: E402
from supervisor.agent_cli import _STARTED, AgentCli  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.pair_world import SKILL, World, head  # noqa: E402

FORWARD = '''
import os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
real = open(os.path.join(here, "real.txt"), encoding="utf-8").read()
args = sys.argv[1:]
if args[:1] == ["--bg"]:
    args = ["--bg", "--model", "haiku", "--permission-mode", "manual", "--strict-mcp-config",
            "--allowedTools", "Bash", "PowerShell", "Read", "Skill", "--", args[-1]]
sys.exit(subprocess.run([real, *args]).returncode)
'''


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "loop-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    real = shutil.which("claude")
    w = World("vadgr-loop-", supervisor_cycle_s=3, lease_renewal_interval_s=5, tick_interval_idle_s=5, session_restart_ticks=3,
              backoff_initial_s=2, backoff_max_s=4)
    state, cli = State(w.home), AgentCli(run_tool)
    (w.bin / "stand_in.py").write_text(FORWARD, encoding="utf-8", newline="\n")
    (w.bin / "real.txt").write_text(real, encoding="utf-8")
    folder = w.home / "agent"
    (folder / ".claude").mkdir(parents=True)
    (folder / ".claude" / "settings.json").write_text(json.dumps(settings(sys.executable, w.home / "skill" / "vadgr-skill", w.home)),
                                                      encoding="utf-8")
    here = Sessions(w.home, w.platform, "", cli)
    left = -1
    removed = False

    def mine(live: bool = True) -> list:
        rows = cli.listing()
        if rows is None:
            raise RuntimeError("the sessions cannot be listed")     # a failed read is no answer
        return [r for r in rows if here._here(r) and (not live or r.live or r.pid is not None)]

    def others() -> set[str]:
        return {r.session_id for r in cli.listing() or [] if r.live and not here._here(r)}

    def token() -> str:
        return state.read_text("main-token") or ""

    def done(t: str) -> int:
        return ticks.read(state, t).completed

    def command(name: str, *a: str) -> dict:
        return w.run(str(SKILL / "commands" / f"{name}.py"), *a, "--home", str(w.home))

    def tells() -> dict:
        a = w.alive()
        return {"phase": a.get("phase"), "reason": a.get("reason"), "sessions": len(mine())}

    def seen() -> list:
        """For a session that does not tick: what its terminal says."""
        rows = mine()
        return [{"state": r.state, "log": cli.log(r.id)[-1500:] if r.id else ""} for r in rows]

    try:
        why = link_skill(w.home, w.home / "skill" / "vadgr-skill")
        if why is not None:
            raise RuntimeError(why)
        before = others()
        begun = command("resume")
        ticked = w.until(lambda: done(token()) >= 1, 240)
        first = token()
        held = w.until(lambda: (state.read("lease") or {}).get("holds") is True, 60)
        cell("E2E-LP1 the loop starts", "a real background session runs the slash command of its prompt, reads the skill, "
             "completes a tick, and the supervisor renews the lease by it",
             {"resume": begun, "ticks": done(first), "holds": held, **tells()},
             begun["exit"] == 0 and ticked and held and w.alive().get("phase") == "running" and len(mine()) == 1)

        planned = w.until(lambda: exits.read(state, first) is not None, 300)
        record = exits.read(state, first)
        second_up = w.until(lambda: token() != first and done(token()) >= 1, 300)
        second = token()
        proven = (state.read("proven") or {}).get("copies") == [w.one]
        cell("E2E-LP2 the planned restart", "at its tick count the session writes a planned exit, the supervisor ends it and "
             "starts the next one, which ticks; the pair is proven and no start failed",
             {"record": record.__dict__ if record else None, "second_ticks": done(second), "proven": proven,
              "failed": state.read("failed-starts"), **tells()},
             planned and record.planned and record.ticks == 3 and second_up and proven and len(mine()) == 1)

        w.owner_writes("HALT", "")
        halted = w.until(lambda: w.alive().get("phase") == "waiting" and "HALT" in w.alive().get("reason", "") and not mine(), 300)
        codes = [r.code for e in Sessions(w.home, w.platform, "", None).mains() for r in [exits.read(state, e.token)] if r]
        n = len(Sessions(w.home, w.platform, "", None).mains())
        time.sleep(15)
        cell("E2E-LP3 HALT", "the session ends by itself with code 3, none is left and none starts",
             {"codes": codes, **tells()},
             halted and 3 in codes and len(Sessions(w.home, w.platform, "", None).mains()) == n and mine() == [])

        (w.owner / "HALT").unlink()
        w.git(w.owner, "add", "-A")
        w.git(w.owner, "commit", "-q", "-m", "clear")
        w.git(w.owner, "push", "-q", "origin", "control")
        again = w.until(lambda: done(token()) >= 1 and w.alive().get("phase") == "running", 300)
        stopped = command("stop")
        ended = w.until(lambda: w.alive().get("phase") == "waiting" and not mine(), 300)
        codes = [r.code for e in Sessions(w.home, w.platform, "", None).mains() for r in [exits.read(state, e.token)] if r]
        start = command("auto_implement")
        goes = w.until(lambda: done(token()) >= 1 and w.alive().get("phase") == "running", 300)
        cell("E2E-LP4 cleared, stopped, started", "the loop goes on when HALT is cleared; `stop` ends it with code 8; "
             "`auto-implement` starts it again under the same supervisor",
             {"again": again, "stop": stopped["exit"], "codes": codes, "start": start["out"].splitlines(), **tells()},
             again and stopped["exit"] == 0 and ended and 8 in codes and start["exit"] == 0
             and "supervisor already running" in start["out"] and goes)

        old, old_token = w.holder(), token()
        machine.end(old, w.platform)
        orphan = len(mine())
        revived = command("resume")
        fresh = w.until(lambda: token() != old_token and done(token()) >= 1 and len(mine()) == 1, 300)
        cell("E2E-LP5 a killed supervisor", "its session is ended by the next supervisor, which starts one of its own that "
             "ticks; never two", {"orphan": orphan, "fresh": fresh, "resume": revived, "new_token": token() != old_token,
                                  "new_holder": w.holder() != old, "ticks": done(token()), "seen": seen(), **tells()},
             orphan == 1 and fresh and w.holder() != old and len(mine()) == 1)

        # A session that is told nothing of a loop, under the same settings, and that the
        # book names as the main session: only the hook can make it go on.
        machine.end(w.holder(), w.platform)
        for row in mine():
            run_tool(["claude", "stop", row.id], 120)
        keeper = Supervisor(w.home, w.platform)
        if not keeper.start():
            raise RuntimeError("the loop lock is held")
        own = Sessions(w.home, w.platform, keeper.nonce, cli)
        call = run_tool(["claude", "--bg", "--model", "haiku", "--permission-mode", "manual", "--strict-mcp-config",
                         "--allowedTools", "Bash", "PowerShell", "--", "Use the Bash tool once to run: sleep 20. Then answer: ok."],
                        120, cwd=str(folder))
        sid = _STARTED.search(call.out).group(1)
        entry = own._new("main")
        own._add(dataclasses.replace(entry, id=sid))
        state.write_text("main-token", entry.token)
        w.until(lambda: own.refresh() or (own.live_main() is not None and own.live_main().process is not None), 60)
        asked = w.until(lambda: state.path(f"turn-ends/{entry.token}").exists(), 120)
        w.until(lambda: next((r.state for r in mine() if r.id == sid), None) == "done", 180)
        count = (state.read(f"turn-ends/{entry.token}") or {}).get("count")
        ticked = done(entry.token)
        keeper.close()
        cell("E2E-LP7 the end of a turn", "a real main session that wants to end its turn is sent back by the hook, with the "
             "command to run", {"asked": asked, "count": count, "ticks_after": ticked}, asked and count >= 1)

        usd = (state.read("spend") or {}).get("usd", 0.0)
        cell("E2E-LP6 what it cost", "the agent's own cost of every session of the folder is counted, and no session of "
             "another folder was touched", {"usd": round(usd, 4), "other_sessions_same": others() == before},
             0 < usd < 2 and before <= others() | before and others() >= before)
    finally:
        named = w.holder()
        if named is not None:
            machine.end(named, w.platform)
        for row in mine(live=False):
            if row.id is not None:
                run_tool(["claude", "stop", row.id], 120)
                run_tool(["claude", "rm", row.id], 120)
        removed = mine(live=False) == []
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": w.platform, "supervisors_left": left, "sessions_removed": removed,
                  "claude": run_tool(["claude", "--version"], 60).out.strip(), "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 and removed else "SOMETHING LEFT", flush=True)
    return 0 if len(cells) == 7 and all(c["result"] == "pass" for c in cells) and left == 0 and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
