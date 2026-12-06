"""Live e2e: `auto-implement` and `resume` as a person runs them, real
processes, a local bare repository, and a supervisor killed and started again. The
agent tool on PATH is a stand-in that starts nothing: other drivers run the real one.
The GitHub quota and the model service are the real ones.

    python tests/e2e_process.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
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
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine, process  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import VERSION_ONE  # noqa: E402

HOST = "vadgr-win-01"
# The agent tool, as measured: it keeps its sessions in one file.
STAND_IN = '''
import json, os, sys
book = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions.json")
rows = json.load(open(book)) if os.path.exists(book) else []
args = sys.argv[1:]
if args[:2] == ["agents", "--json"]:
    print(json.dumps([r for r in rows if r["live"] or "--all" in args]))
elif args[:1] == ["--bg"]:
    sid = f"{len(rows) + 0xa0b0c0d0:08x}"
    rows.append({"id": sid, "cwd": os.getcwd(), "kind": "background", "sessionId": "u" + sid, "state": "working",
                 "live": True, "prompt": args[-1]})
    json.dump(rows, open(book, "w"))
    print("backgrounded - " + sid)
elif args[:1] == ["stop"]:
    for r in rows:
        if r["id"] == args[1]:
            r["live"], r["state"] = False, "done"
    json.dump(rows, open(book, "w"))
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True}))
else:
    print("stand-in " + " ".join(args))
'''


def main(evidence: Path) -> int:
    def here(*a: str) -> str:
        # A run that cannot name its build is not a result, so it does not start.
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()

    commit, dirty = here("rev-parse", "HEAD"), here("status", "--porcelain", ".")
    run_id = "process-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-process-")), host_platform()
    remote, home, owner, bin_ = work / "remote.git", work / "home", work / "owner", work / "bin"
    store = work / "store.git"          # the snapshot store, where the beats go
    env = {**os.environ, "PATH": str(bin_) + os.pathsep + os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def git(cwd: Path, *a: str) -> str:
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def command(name: str, *a: str) -> dict:
        r = subprocess.run([sys.executable, str(SKILL / "commands" / f"{name}.py"), *a, "--home", str(home)], cwd=work,
                           capture_output=True, text=True, timeout=400, stdin=subprocess.DEVNULL, env=env)
        return {"exit": r.returncode, "out": r.stdout.splitlines(), "err": r.stderr[-400:]}

    def owner_writes(name: str, text: str | None, why: str) -> None:
        (owner / name).write_text(text) if text is not None else (owner / name).unlink()
        git(owner, "add", "-A")
        git(owner, "commit", "-q", "-m", why)
        git(owner, "push", "-q", "origin", "control")

    def alive() -> dict:
        return State(home).read("alive") or {}

    def sessions() -> list[dict]:
        path = bin_ / "sessions.json"
        return json.loads(path.read_text()) if path.exists() else []

    def until(test, limit_s: float) -> bool:
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            if test():
                return True
            time.sleep(0.5)
        return False

    def beat() -> dict:
        git(store, "rev-parse", f"refs/vadgr/heartbeat/{HOST}")
        return json.loads(git(store, "show", f"refs/vadgr/heartbeat/{HOST}:heartbeat.json"))

    mine: list = []
    try:
        for folder in (home, bin_):
            folder.mkdir()
        (bin_ / "stand_in.py").write_text(STAND_IN, encoding="utf-8", newline="\n")
        if platform == "windows":
            (bin_ / "claude.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n')
        else:
            (bin_ / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/stand_in.py" "$@"\n')
            (bin_ / "claude").chmod(0o755)
        git(work, "init", "-q", "--bare", str(remote))
        git(work, "init", "-q", "--bare", str(store))
        git(work, "init", "-q", "-b", "control", str(owner))
        for a in (("config", "user.name", "e2e"), ("config", "user.email", "e2e@vadgr.invalid"),
                  ("config", "commit.gpgsign", "false"), ("remote", "add", "origin", remote.as_uri())):
            git(owner, *a)
        owner_writes("hosts.json", json.dumps(VERSION_ONE), "hosts")
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        process.write_config(home, process.Config(remote.as_uri(), "control", [], store_url=store.as_uri()))
        ledger = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))

        refused = command("auto_implement")
        cell("E2E-PR1 not enabled", "auto-implement exits 4, names setup --readmit, and starts nothing",
             {"command": refused, "holder": holder(home) is not None},
             refused["exit"] == 4 and any("setup --readmit" in line for line in refused["out"]) and holder(home) is None)

        (home / "enabled").write_text("{}")
        stopped = command("stop")
        waiting = command("resume")
        one = holder(home)
        mine.append(one)
        up = until(lambda: alive().get("phase") == "waiting", 60)
        cell("E2E-PR2 resume under a stop", "exit 8, a supervisor is up, and it waits with no session",
             {"stop": stopped, "resume": waiting, "alive": alive(), "sessions": len(sessions())},
             stopped["exit"] == 0 and waiting["exit"] == 8 and up and one.alive(platform) and sessions() == [])

        cleared = command("auto_implement")
        nonce = State(home).read_text("nonce")
        running = until(lambda: alive().get("phase") == "running", 150)
        first = sessions()
        beaten = until(lambda: beat()["phase"] == "running", 60)
        cell("E2E-PR3 auto-implement", "exit 0, it says that one already runs, the same supervisor starts one session "
             "within its next cycles, and the heartbeat in the snapshot store says running",
             {"command": cleared, "sessions": [s["prompt"].replace(nonce, "<nonce>")[:40] for s in first], "beat": beat()},
             cleared["exit"] == 0 and "supervisor already running" in cleared["out"] and running and len(first) == 1
             and first[0]["prompt"].startswith(f"/vadgr resume --supervised {nonce} ") and beaten and holder(home) == one)

        racers = [subprocess.Popen([sys.executable, str(SKILL / "commands" / "resume.py"), "--home", str(home)], cwd=work,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
                                   stdin=subprocess.DEVNULL) for _ in range(4)]
        raced = [(p.communicate(timeout=400)[0].strip(), p.returncode) for p in racers]
        cell("E2E-PR4 four starts at once", "each exits 0, one supervisor, one nonce, one session",
             {"ends": raced, "sessions": len(sessions())},
             all(code == 0 for _, code in raced) and holder(home) == one and State(home).read_text("nonce") == nonce
             and len(sessions()) == 1)

        killed = machine.end(one, platform)
        again = command("resume")
        two = holder(home)
        mine.append(two)
        changed = State(home).read_text("nonce")
        taken = until(lambda: len(sessions()) == 2 and not sessions()[0]["live"], 150)
        cell("E2E-PR5 killed and started again", "a new supervisor with a new nonce ends the session of the one before and "
             "starts one of its own", {"killed": killed, "resume": again, "sessions": [s["live"] for s in sessions()]},
             killed and again["exit"] == 0 and two != one and two.alive(platform) and changed != nonce and taken
             and [s["live"] for s in sessions()] == [False, True])

        machine.end(two, platform)
        for path in (home / "ledger" / ".git" / "objects").rglob("*"):
            if path.is_file():
                path.chmod(stat.S_IWRITE | stat.S_IREAD)
                path.write_bytes(b"\0" * path.stat().st_size)      # as a cut leaves a file it did not write
        (home / "supervisor" / "boot").write_text("an earlier boot")
        torn = command("resume")
        three = holder(home)
        mine.append(three)
        healed = until(lambda: alive().get("phase") == "running" and len(sessions()) == 3, 200)
        cell("E2E-PR6 a torn ledger after a restart", "resume starts the supervisor, which clones the ledger again, keeps "
             "the torn one aside, and only then starts a session",
             {"resume": torn, "aside": len(list(home.glob("ledger.damaged-*"))), "alive": alive().get("phase"),
              "fsck": subprocess.run(["git", "fsck", "--full"], cwd=home / "ledger", capture_output=True).returncode},
             three.alive(platform) and healed and len(list(home.glob("ledger.damaged-*"))) == 1
             and subprocess.run(["git", "fsck", "--full"], cwd=home / "ledger", capture_output=True).returncode == 0)

        owner_writes("HALT", "", "a bad release")
        halted = command("resume")
        sessions_before = len(sessions())
        cell("E2E-PR7 HALT", "resume exits 3 and says who and why", {"resume": halted},
             halted["exit"] == 3 and any("a bad release" in line for line in halted["out"])
             and len(sessions()) == sessions_before)
    finally:
        for named in mine:
            if named is not None:
                machine.end(named, platform)
        left = [p for p in mine if p is not None and p.alive(platform)]
        log = (home / "logs" / "supervisor.log")
        logged = log.read_text(errors="replace")[-2000:] if log.exists() else ""
        time.sleep(1)
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "supervisors_left": len(left), "log": logged, "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if not left else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 7 and all(c["result"] == "pass" for c in cells) and not left else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
