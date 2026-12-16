"""Live e2e: real sessions, cheapest model, through the files that a main
session writes. The child is asked to write its findings itself, with the one command
it is allowed. It stops and removes exactly the sessions it started.

    python tests/e2e_children.py --evidence <dir>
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
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.agent_cli import _STARTED  # noqa: E402
from supervisor.children import Children  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.preflight import Verdict  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from tests.e2e_sessions import CheapCli  # noqa: E402


class ChildCli(CheapCli):
    """A child is cheap too, and may run one command: its own findings."""

    def __init__(self, run, home: Path):
        super().__init__(run)
        self._home = home

    def start(self, prompt, cwd, more=()):
        if "--child" not in prompt:
            return super().start(prompt, cwd, more)
        token = prompt.rpartition(" ")[2]
        (self._home / "found.txt").write_text("the one finding", encoding="utf-8")
        command = (f'"{Path(sys.executable).as_posix()}" "{(SKILL / "supervisor" / "ask.py").as_posix()}" findings {token} '
                   f'--file "{(self._home / "found.txt").as_posix()}" --home "{self._home.as_posix()}"')
        text = f"Use the Bash tool once, to run exactly this, and then answer done: {command}"
        call = self._call(["claude", "--bg", "--model", "haiku", "--permission-mode", "manual", "--strict-mcp-config",
                           "--allowedTools", "Bash", "--", text], cwd=cwd)
        found = _STARTED.search(call.out)
        return (found.group(1), "", False) if call.code == 0 and found else (None, call.why or "no id", call.code not in (None, 0))


def main(evidence: Path) -> int:
    def here(*a: str) -> str:
        # A run that cannot name its build is not a result, so it does not start.
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()

    commit, dirty = here("rev-parse", "HEAD"), here("status", "--porcelain", ".")
    run_id = "children-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-children-")), host_platform()
    home, cells, mine = work / "home", [], []
    home.mkdir()
    (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": "vadgr-win-01"}), encoding="utf-8")
    cli, clock = ChildCli(run_tool, home), {"add": 0.0}

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def others() -> set[str]:
        rows = cli.listing()
        if rows is None:
            raise RuntimeError("the sessions cannot be listed")     # a failed read is no answer
        return {r.session_id for r in rows if r.live and r.id not in mine}

    def ask(*a: str) -> dict:
        r = subprocess.run([sys.executable, "-B", str(SKILL / "supervisor" / "ask.py"), *a, "--home", str(home)], cwd=work,
                           capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        return {"exit": r.returncode, **json.loads(r.stdout)}

    def until(test, limit_s: float) -> bool:
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            sessions.refresh()
            if test():
                return True
            time.sleep(1)
        return False

    def step() -> str | None:
        got = keeper.step()
        for e in sessions._entries():
            if e.id is not None and e.id not in mine:
                mine.append(e.id)
        return got

    supervisor = Supervisor(home, platform)
    try:
        before = others()
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        sessions = Sessions(home, platform, supervisor.nonce, cli)
        keeper = Children(home, sessions, preflight=lambda: Verdict(0, "", None), grace_s=900, longest_s=43200,
                          monotonic=lambda: time.monotonic() + clock["add"])
        first = sessions.start_main()
        if not isinstance(first, Entry):
            raise RuntimeError(first)
        mine.append(first.id)
        until(lambda: sessions.live_main().process is not None, 60)
        brief = work / "brief.md"
        brief.write_text("look at the one thing", encoding="utf-8")

        def request(duration: str, nonce: str) -> dict:
            return ask("child", "--kind", "review", "--item", "item-1", "--duration", duration, "--brief-file", str(brief),
                       "--nonce", nonce, "--token", first.token)

        refused = request("600", "f" * 32)
        asked = request("600", supervisor.nonce)
        waiting = ask("answer", asked["request"])
        step()
        answered = ask("answer", asked["request"])
        token = answered["token"]
        resumed = subprocess.run([sys.executable, "-B", str(SKILL / "commands" / "resume.py"), "--child", token, "--home",
                                  str(home)], cwd=work, capture_output=True, text=True, timeout=60)
        cell("E2E-CH1 asked and started", "another nonce is refused; a request waits and then starts one real child whose "
             "brief is the one given", {"refused": refused, "before": waiting, "after": {**answered, "token": "<token>"},
                                        "child_reads": resumed.stdout.strip()},
             refused["exit"] == 1 and waiting["state"] == "waiting" and answered["state"] == "started" and len(mine) == 2
             and json.loads(resumed.stdout) == {"kind": "review", "item": "item-1", "duration_s": 600,
                                                "brief": "look at the one thing", "nonce": supervisor.nonce})

        read = until(lambda: ask("read", token)["findings"] is not None, 150)
        got = ask("read", token)
        sid = next(e.id for e in sessions.children() if e.token == token)
        cli.stop(sid)
        closed = until(lambda: step() is None and ask("read", token)["state"] == "ended", 60)
        cell("E2E-CH2 findings and end", "the child itself gave its findings while it lived; after its end it reads as ended "
             "and the main session still lives", {"while_live": got, "after": ask("read", token)},
             read and got == {"exit": 0, "state": "live", "findings": "the one finding"} and closed
             and not sessions.ended(sessions.live_main()))

        late = request("60", supervisor.nonce)
        step()
        second = ask("answer", late["request"])["token"]
        until(lambda: sessions.child(second).process is not None, 60)
        clock["add"] += 60 + 900 - 30
        step()
        still = ask("read", second)["state"]
        clock["add"] += 60
        why = step()
        left = machine.holders(second, platform)
        cell("E2E-CH3 past its duration", "a child within its duration and the grace lives; past them it is ended, proved by "
             "its processes, and the main session and every other session live on",
             {"before": still, "reason": why, "after": ask("read", second)["state"], "holders": left,
              "other_sessions_same": others() == before},
             still == "live" and why is None and ask("read", second)["state"] == "overdue" and left == []
             and not sessions.ended(sessions.live_main()) and others() == before)
    finally:
        supervisor.close()
        for sid in mine:
            run_tool(["claude", "stop", sid], 120)
            run_tool(["claude", "rm", sid], 120)
        rows = cli.listing()
        removed = rows is not None and not any(r.id in mine for r in rows)
        time.sleep(1)
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "sessions_removed": removed, "claude": run_tool(["claude", "--version"], 60).out.strip(),
                  "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "SESSIONS LEFT", flush=True)
    return 0 if len(cells) == 3 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
