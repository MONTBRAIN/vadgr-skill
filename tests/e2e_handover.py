"""Live e2e: real pairs of real commits, real supervisors, a local bare
repository, and the owner's real pin command. The agent tool on PATH is a stand-in whose
sessions answer an exit request at the next listing, or, on a commit that is marked bad,
end before their first tick.

    python tests/e2e_handover.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from ledger.control import DEFAULT_CONSTANTS  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.pairs import PairStore, SkillClone  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import VERSION_ONE  # noqa: E402

HOST = "vadgr-win-01"
STAND_IN = '''
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
home = open(os.path.join(here, "home.txt"), encoding="utf-8").read()
book = os.path.join(here, "sessions.json")
rows = json.load(open(book)) if os.path.exists(book) else []
args = sys.argv[1:]
if args[:2] == ["agents", "--json"]:
    for r in rows:
        if r["live"] and os.path.exists(os.path.join(home, "supervisor", "exit-request")):
            token = r["prompt"].split()[-1]
            os.makedirs(os.path.join(home, "supervisor", "exits"), exist_ok=True)
            with open(os.path.join(home, "supervisor", "exits", token), "w") as fh:
                json.dump({"schema": 1, "token": token, "code": 0, "reason": "", "planned": True, "ticks": 1,
                           "reset_at": None}, fh)
            r["live"], r["state"] = False, "done"
    json.dump(rows, open(book, "w"))
    print(json.dumps([r for r in rows if r["live"] or "--all" in args]))
elif args[:1] == ["--bg"]:
    sid = f"{len(rows) + 0xa0b0c0d0:08x}"
    bad = os.path.exists(os.path.join(home, "skill", "vadgr-skill", "BAD"))
    rows.append({"id": sid, "cwd": os.getcwd(), "kind": "background", "sessionId": "u" + sid, "state": "working",
                 "live": not bad, "prompt": args[-1]})
    json.dump(rows, open(book, "w"))
    print("backgrounded - " + sid)
elif args[:1] == ["stop"]:
    for r in rows:
        if r["id"] == args[1]:
            r["live"], r["state"] = False, "done"
    json.dump(rows, open(book, "w"))
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True}))
'''


def main(evidence: Path) -> int:
    def here(*a: str) -> str:
        # A run that cannot name its build is not a result, so it does not start.
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()

    commit_of_skill, dirty = here("rev-parse", "HEAD"), here("status", "--porcelain", ".")
    packed = subprocess.run(["git", "-C", str(SKILL), "-c", "core.autocrlf=false", "archive", "--format=zip", "HEAD", "."],
                            capture_output=True, check=True).stdout
    run_id = "handover-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-hand-")), host_platform()
    remote, docs, source = work / "remote.git", work / "docs.git", work / "source"
    home, owner, bin_, people = work / "home", work / "owner", work / "bin", work / "people"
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

    def commit(name: str, change) -> str:
        change()
        git(source, "add", "-A")
        git(source, "commit", "-q", "-m", name)
        git(source, "push", "-q", "origin", "HEAD:refs/heads/main")
        return git(source, "rev-parse", "HEAD")

    def owner_writes(name: str, text: str) -> None:
        (owner / name).write_text(text)
        git(owner, "add", "-A")
        git(owner, "commit", "-q", "-m", name)
        git(owner, "push", "-q", "origin", "control")

    def pin(commit: str) -> int:
        return subprocess.run([sys.executable, str(SKILL / "owner" / "pin.py"), commit, "--clone", str(owner)], cwd=work,
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                              env={**env, "HOME": str(people), "USERPROFILE": str(people)}).returncode

    def resume() -> int:
        return subprocess.run([sys.executable, str(SKILL / "commands" / "resume.py"), "--home", str(home)], cwd=work,
                              capture_output=True, text=True, timeout=400, stdin=subprocess.DEVNULL, env=env).returncode

    def alive() -> dict:
        return State(home).read("alive") or {}

    def sessions() -> list[dict]:
        try:
            return json.loads((bin_ / "sessions.json").read_text())
        except (OSError, ValueError):
            return []

    def live() -> int:
        return sum(s["live"] for s in sessions())

    def until(test, limit_s: float) -> bool:
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            named = holder(home)
            if named is not None and named not in seen:
                seen.append(named)
            if test():
                return True
            time.sleep(0.2)
        return False

    def on(commit: str):
        def test() -> bool:
            a, named = alive(), holder(home)
            return (a.get("copy") == commit and a.get("phase") == "running" and live() == 1 and named is not None
                    and named.alive(platform) and a.get("pid") == named.pid and clone.head() == commit)
        return test

    def recorded(kind: str) -> list[dict]:
        return [r.body for r in ledger.records(HOST) if r.kind == kind]

    def state() -> dict:
        p = store.read()
        return {"copy": alive().get("copy", "")[:8], "phase": alive().get("phase"), "reason": alive().get("reason"),
                "installed": (p.installed or "")[:8], "order": [c[:8] for c in p.order], "refused": (p.refused or "")[:8],
                "skill": (clone.head() or "")[:8], "live": live(), "sessions": len(sessions())}

    seen: list = []
    try:
        for folder in (home, bin_, people, source / "vadgr-skill"):
            folder.mkdir(parents=True)
        (bin_ / "stand_in.py").write_text(STAND_IN, encoding="utf-8", newline="\n")
        (bin_ / "home.txt").write_text(str(home), encoding="utf-8")
        if platform == "windows":
            (bin_ / "claude.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n')
        else:
            (bin_ / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/stand_in.py" "$@"\n')
            (bin_ / "claude").chmod(0o755)
        for bare in (remote, docs):
            git(work, "init", "-q", "--bare", "-b", "main", str(bare))
        for repo, branch, url in ((owner, "control", remote), (source, "main", docs)):
            git(work, "init", "-q", "-b", branch, str(repo))
            for a in (("config", "user.name", "e2e"), ("config", "user.email", "e2e@vadgr.invalid"),
                      ("config", "commit.gpgsign", "false"), ("config", "core.autocrlf", "false"),
                      ("remote", "add", "origin", url.as_uri())):
                git(repo, *a)
        zipfile.ZipFile(io.BytesIO(packed)).extractall(source / "vadgr-skill")
        skill = source / "vadgr-skill"
        mark = skill / "supervisor" / "alive.py"
        text = (skill / "supervisor" / "process.py").read_text(encoding="utf-8")
        one = commit("one", lambda: None)
        two = commit("two", lambda: mark.write_text(mark.read_text(encoding="utf-8") + "# two\n", encoding="utf-8", newline="\n"))
        crash = commit("crash", lambda: (skill / "supervisor" / "process.py").write_text("raise SystemExit(3)\n"))
        good = commit("good", lambda: (skill / "supervisor" / "process.py").write_text(text, encoding="utf-8", newline="\n"))
        bad = commit("bad", lambda: (skill / "BAD").write_text("its sessions never tick\n"))
        git(work, "clone", "-q", docs.as_uri(), str(home / "skill"))
        clone = SkillClone(home / "skill")
        store = PairStore(home, clone)
        owner_writes("hosts.json", json.dumps(VERSION_ONE))
        owner_writes("constants.json", json.dumps({**DEFAULT_CONSTANTS, "supervisor_cycle_s": 1, "backoff_initial_s": 1,
                                                   "backoff_max_s": 2, "supervisor_hang_limit_s": 20}))
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        (home / "enabled").write_text("{}")
        write_config(home, Config(remote.as_uri(), "control", [Clone("skill", docs.as_uri(), None)]))
        ledger = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        if clone.fetch() or store.build(one):
            raise RuntimeError("the first pair cannot be built")
        store.install(one)

        pinned, code = pin(one), resume()
        up = until(on(one), 90)
        first = holder(home)
        cell("E2E-HO1 the installed pair", "resume starts the installed copy, the skill clone is at its commit, and one "
             "session runs", {"pin": pinned, "resume": code, **state()}, pinned == 0 and code == 0 and up)

        pin(two)
        moved = until(on(two), 120)
        second = holder(home)
        cell("E2E-HO2 a new pin", "the session ends by its planned exit, the new copy acknowledges and takes the lock, the "
             "old process ends, and one session runs on the new commit", state(),
             moved and second != first and not first.alive(platform) and store.read().installed == two
             and store.read().order == [one] and not State(home).path("exit-request").exists())

        pin(crash)
        refused = until(lambda: store.read().refused == crash and on(two)(), 120)
        cell("E2E-HO3 a copy that crashes", "it is not acknowledged: the same supervisor goes on with its own pair, refuses "
             "that pin, and says so in the ledger", {**state(), "ledger": recorded("handover-failed")},
             refused and holder(home) == second and store.read().installed == two
             and [b["to"] for b in recorded("handover-failed")] == [crash])

        pin(good)
        asked = until(lambda: State(home).path("exit-request").exists(), 60)
        killed = machine.end(second, platform)
        there = store.read().installed
        code = resume()
        healed = until(on(good), 150)
        third = holder(home)
        cell("E2E-HO4 killed in the middle", "a supervisor killed inside a handover leaves one pair that starts, and the "
             "handover completes", {"asked": asked, "killed": killed, "installed_when_killed": there[:8], **state()},
             asked and killed and there in (two, good) and code == 0 and healed)

        pin(bad)
        back = until(lambda: bool(recorded("rollback")) and on(good)(), 180)
        fourth = holder(home)
        ran = [s for s in sessions()]
        cell("E2E-HO5 a pair whose sessions never tick", "after the failed-start limit it goes back to the pair that last "
             "completed a tick, refuses that pin, and says so in the ledger",
             {**state(), "ledger": recorded("rollback"), "sessions": len(ran)},
             back and store.read().refused == bad and store.read().installed == good and fourth != third
             and recorded("rollback") == [{"from": bad, "to": good, "pin": bad}])

        time.sleep(8)
        stays = on(good)()
        pin(two)
        again = until(on(two), 120)
        cell("E2E-HO6 the pin changes", "it stayed on its pair while that pin held, and takes the next one", state(),
             stays and again and store.read().installed == two)
    finally:
        named = holder(home)
        for process in [*seen, *([named] if named is not None else [])]:
            machine.end(process, platform)
        left = [p for p in seen if p.alive(platform)]
        time.sleep(1)
        logs = {p.name: p.read_text(errors="replace")[-1200:] for p in (home / "logs").glob("*.log*")} if home.exists() else {}
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "supervisors": len(seen), "supervisors_left": len(left), "logs": logs,
                  "skill_commit": commit_of_skill, "uncommitted_changes": dirty, "cells": cells}
        shown = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            shown = shown.replace(json.dumps(path)[1:-1], "<work>")
        shown = shown.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(shown + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if not left else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and not left else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
