"""Live e2e on native Windows: real background sessions through
Sessions, with the cheapest model and manual permissions, in a temporary home.
It stops and removes exactly the sessions it started.

    python tests/e2e_sessions.py --evidence <dir>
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
from unittest import mock

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.agent_cli import _STARTED, AgentCli  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402


class CheapCli(AgentCli):
    """The same calls, with a start that may do nothing by itself."""

    def start(self, prompt, cwd, more=()):
        # The tokens stay on the command line; the words ask for nothing that
        # needs a permission, which would leave the session `blocked`.
        prompt = f"Reply with the one word ready. Ignore this label: {prompt.removeprefix('/')}"
        call = self._run(["claude", "--bg", "--model", "haiku", "--permission-mode", "manual", "--strict-mcp-config",
                          prompt], 120, cwd=cwd)
        found = _STARTED.search(call.out)
        return (found.group(1), "") if call.code == 0 and found else (None, call.why or "no id")


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                          stdin=subprocess.DEVNULL, **kwargs)


def main(evidence: Path) -> int:
    run_id = "sessions-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    platform, home = host_platform(), Path(tempfile.mkdtemp(prefix="vadgr-sess-"))
    cli = CheapCli(run_tool)
    cells: list[dict] = []
    mine: list[str] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def others() -> set[str]:
        return {r.session_id for r in cli.listing() or [] if r.live and r.id not in mine}

    try:
        before = others()
        s = Sessions(home, platform, "n" * 32, cli)
        t0 = time.monotonic()
        first = s.start_main()
        assert isinstance(first, Entry), first
        mine.append(first.id)
        early = {"process": s.live_main().process is not None, "may_act": s.may_act(first.token)}
        deadline = time.monotonic() + 60
        while s.live_main().process is None and time.monotonic() < deadline:
            time.sleep(0.5)
            s.refresh()
        entry = s.live_main()
        appeared = round(time.monotonic() - t0, 1)
        cell("E2E-X1 start", "the session starts; it may act only once its process is recorded",
             {"id": bool(first.id), "before_the_process": early, "process_after_s": appeared,
              "may_act": s.may_act(first.token)},
             early["may_act"] is False and entry.process is not None and s.may_act(first.token))
        holders = machine.holders(first.token, platform)
        cell("E2E-X2 token", "the recorded process holds the token on its command line",
             {"holders": len(holders or []), "recorded_is_one": entry.process.pid in (holders or [])},
             entry.process.pid in (holders or []))
        row, deadline = None, time.monotonic() + 90
        while (row is None or row.state != "done") and time.monotonic() < deadline:
            time.sleep(2)
            row = next((r for r in cli.listing() or [] if r.id == first.id), None)
        cell("E2E-X3 done is not ended", "a session that finished its turn is listed, runs, and is not ended",
             {"state": row.state if row else None, "ended": s.ended(entry)},
             row is not None and row.state == "done" and row.live and s.ended(entry) is False)
        with mock.patch.object(cli, "stop", lambda sid: False), \
                mock.patch("supervisor.sessions.end_process", lambda p, platform: False):
            why = s.start_main()
        cell("E2E-X4 no second main", "while the first cannot be ended no second one starts, and the first may no "
             "longer act", {"reason": why if isinstance(why, str) else "STARTED", "may_act": s.may_act(first.token),
                            "sessions_here": sum(s._here(r) and r.live for r in cli.listing() or [])},
             isinstance(why, str) and not s.may_act(first.token)
             and sum(s._here(r) and r.live for r in cli.listing() or []) == 1)
        second = s.start_main()
        assert isinstance(second, Entry), second
        mine.append(second.id)
        gone = machine.holders(first.token, platform)
        cell("E2E-X5 replaced", "a restart ends the first, proved by its processes, and starts one other",
             {"first_holders": gone, "different": second.id != first.id}, gone == [] and second.id != first.id)
        later = Sessions(home, platform, "m" * 32, cli)
        swept = later.sweep(spare_main=False)
        time.sleep(2)
        left = machine.holders(second.token, platform)
        cell("E2E-X6 a later supervisor", "it ends the session of the earlier one, and nothing else is touched",
             {"reasons": swept, "holders": left, "other_sessions_same": others() == before},
             swept == [] and left == [] and others() == before)
    finally:
        for sid in mine:
            call([shutil.which("claude"), "stop", sid])
            call([shutil.which("claude"), "rm", sid])
        rows = cli.listing()
        removed = rows is not None and not any(r.id in mine for r in rows)
        shutil.rmtree(home, ignore_errors=True)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "sessions_removed": removed,
                  "claude": call([shutil.which("claude"), "--version"]).stdout.strip(),
                  "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                  "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                  "cells": cells}
        (out / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "SESSIONS LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
