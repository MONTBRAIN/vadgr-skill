"""Live e2e: the commands as real processes, against a local bare
repository. The oracle is the repository and the ledger files, read with git by the
driver, and never what a command prints alone.

    python tests/e2e_stop.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger, PushOutcome  # noqa: E402
from supervisor.preflight import held_stop  # noqa: E402

HOST = "vadgr-win-01"


def main(evidence: Path) -> int:
    def here(*a: str) -> str:
        # A run that cannot name its build is not a result, so it does not start.
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()

    commit, dirty = here("rev-parse", "HEAD"), here("status", "--porcelain", ".")
    run_id = "stop-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work = Path(tempfile.mkdtemp(prefix="vadgr-stop-"))
    remote, home, owner, people = work / "remote.git", work / "home", work / "owner", work / "people"
    env = {**os.environ, "HOME": str(people), "USERPROFILE": str(people)}
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=400,
                              stdin=subprocess.DEVNULL, env=env, **kwargs)

    def git(cwd: Path, *a: str) -> str:
        r = call(["git", *a], cwd=cwd)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def command(name: str, *a: str) -> dict:
        r = call([sys.executable, "-B", str(SKILL / "commands" / f"{name}.py"), *a, "--home", str(home)], cwd=work)
        return {"exit": r.returncode, "out": r.stdout.splitlines(), "err": r.stderr[-300:]}

    def owners_command(*a: str) -> list[str]:
        return [sys.executable, "-B", str(SKILL / "owner" / "halt.py"), *a, "--clone", str(owner)]

    def owners(*a: str) -> dict:
        r = call(owners_command(*a), cwd=work)
        return {"exit": r.returncode, "out": r.stdout.splitlines(), "err": r.stderr[-300:]}

    def on_remote(kind: str) -> list[dict]:
        text = git(remote, "show", f"ledger:{records}")
        return [r["body"] for r in map(json.loads, text.split("\n")[:]) if r["kind"] == kind]

    def control() -> list[str]:
        return git(remote, "ls-tree", "--name-only", "control").splitlines()

    try:
        people.mkdir()
        home.mkdir()
        git(work, "init", "-q", "--bare", str(remote))
        git(work, "init", "-q", "-b", "control", str(owner))
        for a in (("config", "user.name", "e2e"), ("config", "user.email", "e2e@vadgr.invalid"),
                  ("config", "commit.gpgsign", "false"), ("remote", "add", "origin", remote.as_uri())):
            git(owner, *a)
        (owner / "hosts.json").write_text("{}", encoding="utf-8")
        git(owner, "add", "-A")
        git(owner, "commit", "-q", "-m", "hosts")
        git(owner, "push", "-q", "origin", "control")
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        mine = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        mine.create_or_join(Lease(HOST, 1, 0, 900))
        records = mine.own_file().relative_to(mine.clone).as_posix()

        a, b = command("stop"), command("stop")
        cell("E2E-ST1 stop, twice", "both exit 0 and the remote holds one stop record", {"first": a, "second": b,
             "remote": on_remote("stop")}, a["exit"] == b["exit"] == 0 and len(on_remote("stop")) == 1)

        away = work / "away.git"
        remote.rename(away)
        o = command("stop", "--until", "2h")
        local = held_stop(mine.records(HOST), "owner", datetime.now(timezone.utc))
        away.rename(remote)
        pushed = mine.push()
        cell("E2E-ST2 stop without the remote", "exit 7, this host's own records hold the stop at once, and the next push "
             "delivers it", {"command": o, "local": local, "remote": on_remote("stop")},
             o["exit"] == 7 and local is not None and local["until"] is not None and pushed is PushOutcome.PUSHED
             and len(on_remote("stop")) == 2)

        r = command("retry", "item-1")
        cell("E2E-ST3 retry", "one event on the remote", {"command": r, "remote": on_remote("retry-requested")},
             r["exit"] == 0 and on_remote("retry-requested") == [{"target": "item-1"}])

        place = {"item": "item-1", "epoch": 1}
        L.conductor_record(mine, "assignment", {**place, "host": HOST, "repos": []})
        mine.append("item", {**place, "state": "blocked", "head": "", "from": "planned", "why": "no phone", "phase": 0, "iteration": 1,
                             "repo": "ORG/product", "minor": "1.0.0"})
        mine.push()
        blocked = command("retry", "item-1")
        mine.append("look", {**place, "cell": "", "found": "still no phone", "owner": "phone"})
        mine.push()
        waits = command("retry", "item-1")
        cell("E2E-ST7 retry of blocked work", "exit 0 while it waits for nobody, and 6 with the reason once a look says that the "
             "owner's phone is missing; each is one event", {"blocked": blocked, "waits": waits, "remote": on_remote("retry-requested")},
             blocked["exit"] == 0 and any("is blocked: no phone" in line for line in blocked["out"]) and waits["exit"] == 6
             and any("waits for you, phone: still no phone" in line for line in waits["out"]) and len(on_remote("retry-requested")) == 3)

        h = command("halt", "a bad release")
        cell("E2E-ST4 halt on a host", "the request is recorded, the owner's command is named, and the control branch is "
             "untouched", {"command": h, "control": control()}, h["exit"] == 0 and control() == ["hosts.json"]
             and len(on_remote("halt-requested")) == 1 and any("owner/halt.py" in line for line in h["out"]))

        (people / "vadgr").mkdir()
        (people / "vadgr" / "host.json").write_text("{}", encoding="utf-8")
        refused = owners("a bad release")
        before = control()
        (people / "vadgr" / "host.json").unlink()
        head = git(owner, "rev-parse", "HEAD")
        done = owners("a bad release")
        again = command("halt", "again")
        cell("E2E-ST5 the owner's halt", "refused on a host; from another device HALT is on the branch beside the host map, "
             "the checkout is untouched, and a host then says it is already halted",
             {"on a host": refused, "before": before, "done": done, "control": control(), "host": again},
             refused["exit"] == 1 and before == ["hosts.json"] and done["exit"] == 0 and control() == ["HALT", "hosts.json"]
             and git(owner, "rev-parse", "HEAD") == head and git(owner, "status", "--porcelain") == ""
             and again["exit"] == 0 and len(on_remote("halt-requested")) == 1)

        cleared = owners("--clear")
        left = control()
        both = [subprocess.Popen(owners_command(f"at once {i}"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env=env, stdin=subprocess.DEVNULL, cwd=work) for i in range(2)]
        ends = [(p.communicate(timeout=400)[0][-300:], p.returncode) for p in both]
        subjects = [s for s in git(remote, "log", "--format=%s", "control").splitlines() if s.startswith("at once")]
        cell("E2E-ST6 clear, and two at once", "cleared; then two owner's halts at once make one commit",
             {"cleared": cleared, "left": left, "ends": ends, "commits": subjects},
             cleared["exit"] == 0 and left == ["hosts.json"] and len(subjects) == 1 and "HALT" in control()
             and any(code == 0 for _, code in ends) and all(code in (0, 1, 7) for _, code in ends))
    finally:
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "skill_commit": commit, "uncommitted_changes": dirty,
                  "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, flush=True)
    return 0 if len(cells) == 7 and all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
