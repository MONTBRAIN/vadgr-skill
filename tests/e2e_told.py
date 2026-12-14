"""Live e2e: what goes wrong on a host is told until it ends. One real supervisor over local remotes: a
control file with a misspelt constant, a store that refuses the work, a login that ends soon, a session that
dies, a supervisor that is killed and started again, and then everything put right. The screen is read from
another clone, as a person does.

The agent tool is a stand-in that gives the end of its login and starts nothing. The limits are short.

    python tests/e2e_told.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.view import LedgerView  # noqa: E402
from ledger.lease import conductor_record  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.recovery import compared  # noqa: E402
from supervisor.snapshot import Worktree  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.worktrees import Registry  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402
from tests.set_one import full_constants  # noqa: E402

LIMITS = dict(supervisor_cycle_s=1, heartbeat_period_s=5, stale_limit_s=15, wip_snapshot_interval_s=15, reprobe_interval_s=3,
              backoff_initial_s=1, backoff_max_s=2)


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "told-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    w, left = World("vadgr-told-", **LIMITS), -1
    try:
        w.owner_writes("hosts.json", json.dumps(host_map([host(HOST, "m1", "windows", (20000, 20099))])))
        tool = w.bin / "stand_in.py"
        tool.write_text(tool.read_text().replace(
            'print(json.dumps({"loggedIn": True}))',
            'print(json.dumps({"loggedIn": True, "loginExpiresAt": open(book.replace("sessions.json", "login")).read()}))'))

        def login(days: int) -> None:
            (w.bin / "login").write_text(f"{datetime.now(timezone.utc) + timedelta(days=days):%Y-%m-%dT%H:%M:%S.000Z}")

        login(200)
        work = w.home / "worktrees" / "item-1"
        w.git(w.work, "clone", "-q", w.docs.as_uri(), str(work))
        (work / "work.txt").write_text("not pushed yet")
        conductor_record(w.ledger, "assignment", {"item": "item-1", "epoch": 1, "host": HOST, "why": "e2e"})
        w.ledger.push()
        # It answers, takes the beats, and refuses every snapshot.
        refuses = w.storage / "hooks" / "update"
        refuses.write_bytes(b'#!/bin/sh\ncase "$1" in refs/vadgr/wip/*) echo "no room" >&2; exit 1;; esac\n')
        refuses.chmod(0o755)

        w.git(w.work, "clone", "-q", "--branch", "ledger", w.remote.as_uri(), str(w.work / "phone"))
        view = LedgerView(w.work / "phone")

        def told(name: str) -> list[str]:
            view.refresh()
            return [r.body.get("state", "once") for r in view.all_records() if r.kind == "escalation" and r.body["condition"] == name]

        def screen(*name: str) -> list[str]:
            return w.run(str(SKILL / "commands" / "status.py"), *name, "--clone", str(w.work / "phone"))["out"].splitlines()

        def resume() -> dict:
            return w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))

        def has(lines: list[str], *starts: str) -> bool:
            return all(any(line.startswith(start) for line in lines) for start in starts)

        def heads(lines: list[str]) -> list[str]:
            """Without the rest of each reason, which has the paths of this machine."""
            return [line for line in lines if line.startswith((HOST[6:], "snapshots ", "expiry-", "control ", "hosted ", "last end "))]

        def count(lines: list[str]) -> int:
            return next((int(line.partition(": ")[2].partition(",")[0]) for line in lines if line.startswith("reports: ")), 0)

        begun = resume()
        up = w.until(lambda: w.alive().get("phase") == "running", 120)
        before = screen()
        cell("E2E-TD1 nothing is wrong", "the supervisor runs, and the screen has no reports line", {"resume": begun, "screen": before},
             up and count(before) == 0)

        # Only now: a worktree from before the start waits for its resume.
        Registry(w.home).add(Worktree(work, "docs", "item-1", "feat/item-1", 1))
        w.owner_writes("constants.json", json.dumps({**full_constants(), **LIMITS, "stale_limits": 1}))
        login(5)
        now = screen()
        three = w.until(lambda: all(told(n) == ["set"] for n in ("control", "snapshots", "expiry-agent-login")), 240)
        short, whole = screen(), screen(HOST)
        cell("E2E-TD2 three things are wrong", "the screen names the control file at once, and after the stale limit the ledger has one "
             "`set` for each of the three; the screen counts them in one line, with `hosted`, as this world has no settings, "
             "and the host's own shows each with its reason",
             {"at_once": now, "screen": short, "host": heads(whole)}, three and has(now, "NEEDS YOU: 1", "constants.json: stale_limits is")
             and count(short) == 4 and has(whole, "control ", "snapshots ", "expiry-agent-login "))

        book = w.bin / "sessions.json"
        rows = w.sessions()
        for row in rows:
            row["live"], row["state"] = False, "failed"
        book.write_text(json.dumps(rows))

        def ends() -> list[dict]:
            view.refresh()
            return [r.body for r in view.all_records() if r.kind == "session-end"]

        dead = w.until(lambda: bool(ends()), 120)
        whole = screen(HOST)
        cell("E2E-TD3 a session dies before its first tick", "the ledger has its end, and the host's own screen shows it",
             {"ends": ends(), "host": heads(whole)}, dead and ends()[0]["kind"] != "planned" and ends()[0]["ticks"] == 0 and has(whole, "last end "))

        one = w.holder()
        killed = machine.end(one, w.platform)
        w.owner_writes("constants.json", json.dumps({**full_constants(), **LIMITS}))
        again = resume()
        cleared = w.until(lambda: told("control") == ["set", "cleared"], 120)
        # Longer than the stale limit, so a supervisor that forgot would say it a second time.
        second = w.until(lambda: told("snapshots") != ["set"] or told("expiry-agent-login") != ["set"], 45)
        cell("E2E-TD4 a restart", "another supervisor clears what ended meanwhile, and says nothing a second time",
             {"killed": killed, "resume": again, "control": told("control"), "snapshots": told("snapshots"),
              "login": told("expiry-agent-login"), "screen": screen()},
             killed and w.holder() != one and cleared and not second and count(screen()) == 3)

        compared(State(w.home), "docs/item-1/feat/item-1/1", [])       # as the resume of that worktree does
        refuses.unlink()
        login(200)
        over = w.until(lambda: told("snapshots") == told("expiry-agent-login") == ["set", "cleared"], 120)
        stored = w.git(w.storage, "for-each-ref", "--format=%(refname)", "refs/vadgr/wip").splitlines()
        after = screen()
        cell("E2E-TD5 all is put right", "the work is in the store, each condition has its end, and no screen names one of the three",
             {"stored": stored, "screen": after, "host": heads(screen(HOST))}, over and len(stored) == 1
             and not any(line.startswith(("snapshots ", "expiry-", "control ", "constants.json")) for line in [*after, *screen(HOST)]))
    finally:
        log = w.home / "logs" / "supervisor.log"
        logged = log.read_text(errors="replace")[-2000:] if log.exists() else ""
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": w.platform,
                  "supervisors_left": left, "log": logged, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if not left else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 5 and all(c["result"] == "pass" for c in cells) and not left else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
