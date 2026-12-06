"""Live e2e: one real background session, cheapest model, with the settings
that setup writes, in a temporary home with a temporary ledger. Its cost is read while it
runs, and the ceiling of the run is a fraction of a cent. The day is GitHub's.

    python tests/e2e_spend.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import Api  # noqa: E402
from effects.hook import settings  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor.agent_cli import _STARTED, AgentCli  # noqa: E402
from supervisor.preflight import held_stop  # noqa: E402
from supervisor.spend import Spend, github_day, reported  # noqa: E402
from tests.pair_world import head  # noqa: E402

HOST = "vadgr-win-01"
CEILING = 0.004
PROMPT = ("Use the Bash tool eight times, one call after another: each time run exactly: sleep 4; echo step. "
          "Then answer done.")


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "spend-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    work = Path(tempfile.mkdtemp(prefix="vadgr-spend-"))
    home, folder, cli = work / "home", work / "home" / "agent", AgentCli(run_tool)
    sid, removed = None, False
    try:
        (folder / ".claude").mkdir(parents=True)
        (folder / ".claude" / "settings.json").write_text(json.dumps(settings(sys.executable, SKILL, home)), encoding="utf-8")
        subprocess.run(["git", "init", "-q", "--bare", str(work / "remote.git")], check=True)
        ledger = Ledger(home / "ledger", HOST, (work / "remote.git").as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        api, limit = Api(run_tool), {"usd": CEILING}
        spend = Spend(home, ledger, today=lambda: github_day(api), ceiling=lambda: limit["usd"], live=lambda: None,
                      now=lambda: datetime.now(timezone.utc))
        day = github_day(api)
        call = run_tool(["claude", "--bg", "--model", "haiku", "--permission-mode", "manual", "--strict-mcp-config",
                         "--allowedTools", "Bash", "--", PROMPT], 120, cwd=str(folder))
        found = _STARTED.search(call.out)
        sid = found.group(1) if found else None
        seen, running_when_stopped = [], None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            time.sleep(1)
            spend.step()
            costs = [usd for usd, _ in reported(home).values()]
            if costs and (not seen or costs[0] != seen[-1]):
                seen.append(costs[0])
            rows = cli.listing() or []
            mine = next((r for r in rows if r.id == sid), None)
            stop = held_stop(ledger.records(HOST), "budget", datetime.now(timezone.utc))
            if stop is not None and running_when_stopped is None:
                running_when_stopped = mine.state if mine is not None else None
            if mine is not None and mine.state == "done":
                break
        for _ in range(3):
            time.sleep(1)
            spend.step()
        costs = [usd for usd, _ in reported(home).values()]
        cell("E2E-SP1 the cost while it runs", "the status line of a real background session gives its growing cost at "
             "several messages, and one session has one file", {"reports": len(seen), "grew": seen == sorted(seen), "files": len(costs)},
             len(seen) >= 4 and seen == sorted(seen) and len(costs) == 1)
        stops = [r.body for r in ledger.records(HOST) if r.kind == "stop"]
        spends = [r.body for r in ledger.records(HOST) if r.kind == "spend"]
        cell("E2E-SP2 the budget stop", "at the ceiling one budget stop until GitHub's next day, written while the session "
             "still worked", {"stops": stops, "spend": spends, "state_then": running_when_stopped, "day": str(day)},
             len(stops) == 1 and stops[0]["until"].startswith(str(day + timedelta(days=1)))
             and running_when_stopped == "working" and day is not None and spends and spends[0]["day"] == str(day))
        transcript = [p for p in (Path.home() / ".claude" / "projects").glob(f"*{work.name.replace('_', '-')}*/*.jsonl")]
        rows = [json.loads(line) for p in transcript for line in p.read_text(encoding="utf-8").splitlines()]
        final = [r["totalCostUSD"] for r in rows if r.get("type") == "cost-state"]
        cell("E2E-SP3 the sum", "the day's sum is the last reported cost, and it is the agent's own final figure when the "
             "transcript has one", {"sum": spend.today_usd, "last": costs[0] if costs else None, "transcript": final[-1:] },
             bool(costs) and abs(spend.today_usd - costs[0]) < 1e-9 and (not final or abs(final[-1] - costs[0]) < 5e-3))
        limit["usd"] = 5.0
        spend.step()
        cell("E2E-SP4 a raised ceiling", "it clears the stop", {"stops": [r.body["state"] for r in ledger.records(HOST) if r.kind == "stop"]},
             held_stop(ledger.records(HOST), "budget", datetime.now(timezone.utc)) is None)
    finally:
        if sid is not None:
            run_tool(["claude", "stop", sid], 120)
            run_tool(["claude", "rm", sid], 120)
        rows = cli.listing()
        removed = rows is not None and not any(r.id == sid for r in rows)
        time.sleep(1)
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": host_platform(), "session_removed": removed,
                  "claude": run_tool(["claude", "--version"], 60).out.strip(), "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2).replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "SESSION LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
