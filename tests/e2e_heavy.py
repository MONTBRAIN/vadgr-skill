"""Live e2e of the heavy hold: a real supervisor, a main session and a closing child of the
stand-in agent tool with a real process each, and `commands/heavy.py` called the way a session
calls it. It reads which session has the screen, and changes nothing about it. The cell that
needs a person to switch accounts is `not run`, and so is all but one of them on a WSL host.

    python tests/e2e_heavy.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.machine_lock import Holder, MachineLock  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.pair_world import SKILL, World, head  # noqa: E402


def on_the_console() -> bool:
    """Of this process, by the system's own two calls and not by the code under test."""
    if os.name != "nt":
        return True
    import ctypes
    from ctypes import wintypes
    mine, kernel32 = wintypes.DWORD(), ctypes.WinDLL("kernel32")
    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(mine)):
        raise OSError("the session of this process cannot be read")
    return mine.value == kernel32.WTSGetActiveConsoleSessionId()


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "heavy-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, result: bool | str) -> None:
        result = result if isinstance(result, str) else "pass" if result else "fail"
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": result})
        print(f"{cell_id}: {result} {datetime.now():%H:%M:%S}", flush=True)

    w = World("vadgr-heavy-", supervisor_cycle_s=1, heartbeat_period_s=2, stale_limit_s=20, restart_grace_s=15,
              lease_renewal_interval_s=1, stuck_threshold_s=86400, stuck_grace_s=5)
    seen: list = []
    bodies: dict[str, subprocess.Popen] = {}
    left = -1

    def state(name: str) -> str:
        return (State(w.home).read_text(name) or "").strip()

    def live():
        named = holder(w.home)
        if named is not None and named not in seen:
            seen.append(named)
        return named if named is not None and named.alive(w.platform) else None

    def call(script: str, *a: str) -> dict:
        got = w.run(str(SKILL / script), *a, "--home", str(w.home))
        try:
            return {"exit": got["exit"], **json.loads(got["out"])}
        except ValueError:
            return {"exit": got["exit"], "err": got["err"]}

    def heavy(what: str, session: str, *more: str) -> dict:
        return call("commands/heavy.py", what, "--nonce", state("nonce"), "--token", session, *more)

    def take(session: str, name: str, *more: str) -> dict:
        return heavy("take", session, "--cell", name, "--duration", "600", *more)

    def recorded(session: str) -> bool:
        """The supervisor has recorded the process that stands for this session."""
        return any(e.token == session and e.process is not None for e in Sessions(w.home, w.platform, state("nonce"), None)._entries())

    def body(session: str) -> bool:
        """The stand-in tool starts no process, so each session is given one that its listing names."""
        bodies[session] = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
        rows = w.sessions()
        for row in rows:
            if session in row.get("prompt", ""):
                row["pid"] = bodies[session].pid
        (w.bin / "sessions.json").write_text(json.dumps(rows))
        return w.until(lambda: recorded(session), 60)

    def free() -> bool:
        lock = MachineLock(w.home, Holder("e2e", "e2e", "e2e", "t", os.getpid()), platform="linux" if w.platform == "wsl" else w.platform)
        got = lock.acquire(timeout_s=0)
        if got:
            lock.release()
        return got

    def named_holder():
        folder = State(w.home).path("heavy")
        rows = [json.loads(p.read_text(encoding="utf-8")) for p in folder.iterdir() if p.suffix == ""] if folder.is_dir() else []
        return next((machine.Process.from_dict(r["holder"]) for r in rows if not r["over"]), None)

    try:
        w.ledger.append("setup", {"state": "admitted", "reason": ""})
        w.ledger.push()
        w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))
        up = w.until(lambda: live() is not None and state("main-token") != "", 120)
        main_session = state("main-token")
        early = take(main_session, "HV-0")
        ready = body(main_session)
        cell("E2E-HV0 a session whose process is not recorded", "it is refused, with nothing held",
             {"supervisor": up, "take": early, "recorded_later": ready, "free": free()},
             up and ready and early.get("state") == "refused" and "process" in early.get("why", "") and free())
        wsl = w.platform == "wsl"
        if wsl:
            got = take(main_session, "HV-1")
            cell("E2E-HVW a WSL host", "its take is blocked and names the lock of Windows", {"take": got, "free": free()},
                 got.get("state") == "blocked" and "Windows" in got.get("why", "") and free())
        else:
            brief = w.work / "brief.md"
            brief.write_text("a heavy cell", encoding="utf-8")
            asked = call("supervisor/ask.py", "child", "--kind", "closing", "--item", "item-1", "--duration", "600",
                         "--brief-file", str(brief), "--nonce", state("nonce"), "--token", main_session)
            answered: dict = {}
            w.until(lambda: answered.update(call("supervisor/ask.py", "answer", asked.get("request", "x" * 32)))
                    or answered.get("state") != "waiting", 60)
            child = answered.get("token", "")
            told = call("commands/resume.py", "--child", child)
            child_ready = body(child)

            first = take(main_session, "HV-1")
            holding, lock_free = named_holder(), free()
            secret = machine.holders(main_session, w.platform)
            cell("E2E-HV1 a hold outlives its command", "the take answers held and ends; another process holds the lock, and no command "
                 "line holds the token", {"take": first, "holder_lives": holding is not None and holding.alive(w.platform),
                                          "lock_free": lock_free, "processes_with_the_token": len(secret or [])},
                 first.get("state") == "held" and holding is not None and holding.alive(w.platform) and not lock_free and secret == [])

            second, not_yours, still = take(child, "HV-2"), heavy("release", child), heavy("check", main_session)
            cell("E2E-HV2 a second session", "a real closing child, which was told the nonce, is busy with the cell of the main session, "
                 "and its release changes nothing",
                 {"child": answered.get("state"), "told_the_nonce": told.get("nonce") == state("nonce"), "take": second,
                  "release": not_yours, "check_of_the_holder": still},
                 child_ready and told.get("nonce") == state("nonce") and second.get("state") == "busy"
                 and second.get("by") == {"cell": "HV-1"} and not_yours.get("state") == "not held" and still.get("state") == "held")

            released, after = heavy("release", main_session), free()
            third = take(child, "HV-3")
            cell("E2E-HV3 the release", "free, the lock is free at once, and the child takes it",
                 {"release": released, "lock_free": after, "take_of_the_child": third},
                 released.get("state") == "free" and released.get("exit") == 0 and after and third.get("state") == "held")

            bodies[child].kill()
            bodies[child].wait(30)
            ended = w.until(free, 30)
            what = heavy("release", child)
            cell("E2E-HV4 a session that dies", "the lock is free within seconds, and the cell has no result",
                 {"lock_free": ended, "release": what}, ended and what.get("state") == "not held" and what.get("exit") == 1)

            fourth = take(main_session, "HV-5")
            holding = named_holder()
            killed = holding is not None and machine.end(holding, w.platform)
            what = heavy("release", main_session)
            cell("E2E-HV5 a holder that is killed", "the release says not held, never free",
                 {"take": fourth, "killed": killed, "release": what},
                 fourth.get("state") == "held" and killed and what.get("state") == "not held" and what.get("exit") == 1)

            here = on_the_console()
            visual = take(main_session, "HV-6", "--screen")
            lock_free = free()
            end = heavy("release", main_session)
            good = (visual.get("state") == "held" and not lock_free and end.get("state") == "free") if here else \
                (visual.get("state") == "blocked" and bool(visual.get("why")) and lock_free and end.get("state") == "not held")
            cell("E2E-HV6 a visual cell", "held only while this session is on the console; otherwise blocked with the reason, and nothing is "
                 "held", {"this_session_on_the_console": here, "take": visual, "lock_free": lock_free, "release": end}, good)
        cell("E2E-HV7 a screen that leaves during a hold", "the owner switches to his account during a visual hold, and the release is void",
             {"why": "it needs a person who switches accounts at this machine"}, "not run")
    finally:
        for p in bodies.values():
            p.kill()
            p.wait(30)
        for named in (holder(w.home), named_holder()):
            if named is not None:
                machine.end(named, w.platform)
        try:
            left = w.end() + len([p for p in seen if p.alive(w.platform)])
        except OSError as exc:
            left = len([p for p in seen if p.alive(w.platform)])
            cells.append({"id": "cleanup", "expected": "the work folder is removed", "observed": {"error": str(exc)}, "result": "fail"})
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": w.platform,
                  "supervisors_left": left, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 else "SOMETHING LEFT", flush=True)
    ran = [c for c in cells if c["result"] != "not run"]
    return 0 if len(ran) == (2 if w.platform == "wsl" else 7) and all(c["result"] == "pass" for c in ran) and left == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
