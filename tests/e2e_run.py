"""Live e2e: the runner's command line, as a session calls it, with the
tokens of a held loop lock. The ledger and the control branch are in a local bare
repository; the effects are real ones on GitHub that leave nothing behind, an orphan
branch pushed and deleted. The oracle is `git ls-remote` on GitHub.

    python tests/e2e_run.py --evidence <dir>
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
from effects.kinds import key  # noqa: E402
from effects.leaving import GATES  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402

REPO = "MONTBRAIN/vadgr-docs"
URL = f"https://github.com/{REPO}.git"


def main(evidence: Path) -> int:
    def here(*a: str) -> str:
        # A run that cannot name its build is not a result, so it does not start.
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()

    commit_of_skill, dirty = here("rev-parse", "HEAD"), here("status", "--porcelain", ".")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id, host, other = f"run-{stamp}", f"e2e-run-{stamp.lower()}", "e2e-other"
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-run-")), host_platform()
    remote, home, owner, repo = work / "remote.git", work / "home", work / "owner", work / "home" / "repos" / "vadgr-docs"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "PYTHONDONTWRITEBYTECODE": "1"}
    if platform == "wsl":
        env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "!gh auth git-credential"}
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def git(cwd: Path, *a: str) -> str:
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, timeout=300, env=env,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def on_github(name: str) -> str:
        return git(Path(tempfile.gettempdir()), "ls-remote", "--heads", URL, name).split("\t")[0]

    branch = f"{host}/e2e"
    supervisor = None
    cleaned = False
    try:
        home.mkdir()
        repo.mkdir(parents=True)
        git(work, "init", "-q", "--bare", str(remote))
        git(work, "init", "-q", "-b", "control", str(owner))
        for where, name in ((owner, "owner"), (repo, host)):
            if where == repo:
                git(repo, "init", "-q")
            for a in (("config", "user.name", name), ("config", "user.email", f"{name}@vadgr.invalid"),
                      ("config", "commit.gpgsign", "false")):
                git(where, *a)
        git(owner, "remote", "add", "origin", remote.as_uri())
        (owner / "hosts.json").write_text("{}", encoding="utf-8")

        def owner_writes(*a: str) -> None:
            git(owner, "add", "-A")
            git(owner, "commit", "-q", "-m", "e2e halt")
            git(owner, "push", "-q", "origin", "control")

        owner_writes()
        git(repo, "commit", "-q", "--allow-empty", "-m", "e2e")
        commit = git(repo, "rev-parse", "HEAD")
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": host}), encoding="utf-8")
        write_config(home, Config(remote.as_uri(), "control", [Clone("repos/vadgr-docs", URL, None)], REPO))
        ledger = Ledger(home / "ledger", host, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(host, 1, 0, 900))
        supervisor = Supervisor(home, platform)
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        sessions, token = Sessions(home, platform, supervisor.nonce, None), "a" * 32
        sessions._add(Entry("main", token, machine.boot_id(platform), supervisor.nonce, "t", id="1",
                            process=machine.Process.me(platform)))
        supervisor.state.write_text("main-token", token)

        def assign(holder: str, epoch: int) -> None:
            L.conductor_record(ledger, "assignment", {"item": "item-1", "host": holder, "epoch": epoch, "repos": [REPO]})

        def command(*a: str, token: str = token) -> list[str]:
            return [sys.executable, str(SKILL / "effects" / "run.py"), *a, "--nonce", supervisor.nonce, "--token", token,
                    "--home", str(home)]

        def run(*a: str, **kw) -> dict:
            r = subprocess.run(command(*a, **kw), cwd=work, capture_output=True, text=True, timeout=600, env=env,
                               stdin=subprocess.DEVNULL)
            try:
                return {"exit": r.returncode, "answer": json.loads(r.stdout)}
            except ValueError:
                return {"exit": r.returncode, "answer": None, "err": r.stderr[-500:]}

        def push(epoch: int = 3, name: str = branch) -> list[str]:
            return ["do", "push-branch", "--field", f"repo={REPO}", "--field", f"branch={name}", "--field",
                    f"commit={commit}", "--reason", "e2e", "--item", "item-1", "--epoch", str(epoch)]

        def delete(epoch: int = 3) -> list[str]:
            return ["do", "delete-branch", "--field", f"repo={REPO}", "--field", f"branch={branch}", "--reason", "e2e",
                    "--item", "item-1", "--epoch", str(epoch)]

        def state(answer: dict) -> str:
            return (answer["answer"] or {}).get("state", "none")

        # What a session has by then: the gates of that commit, and an archive that keeps it. The other driver
        # of this check, e2e_leaving.py, has the refusals.
        for gate in GATES:
            ledger.append("gate", {"item": "item-1", "epoch": 3, "gate": gate, "head": commit, "result": "pass", "why": "e2e"})
        L.conductor_record(ledger, "judgement", {"what": "archived", "item": "item-1", "host": host, "ref": "refs/vadgr/archive/e2e", "commit": commit})

        assign(host, 3)
        one, two, there = run(*push()), run(*push()), on_github(branch)
        gone = run(*delete())
        cell("E2E-RN1 an effect", "a push is done once and is on GitHub; the same again is done; a deletion is read back",
             {"first": one, "second": two, "there": there == commit, "deleted": gone, "after": on_github(branch)},
             one["exit"] == two["exit"] == gone["exit"] == 0 and there == commit and on_github(branch) == "")

        def intents() -> int:
            return len([r for r in ledger.records(host) if r.kind == "intent"])

        earlier = intents()
        wrong = {"token": run(*push(), token="f" * 32), "epoch": run(*push(2)), "branch": run(*push(3, f"{other}/e2e"))}
        (owner / "HALT").write_text("")
        owner_writes()
        wrong["HALT"] = run(*push())
        (owner / "HALT").unlink()
        owner_writes()
        seen = [on_github(branch), on_github(f"{other}/e2e")]
        cell("E2E-RN2 refusals", "another token, an old epoch, another host's branch and HALT make nothing and write no "
             "intent", {**wrong, "on_github": seen, "intents": [earlier, intents()]},
             all(state(w) == "refused" and w["exit"] == 1 for w in wrong.values()) and seen == ["", ""] and intents() == earlier)

        def intent_open() -> bool:
            text = git(remote, "show", f"ledger:{ledger.own_file().relative_to(ledger.clone).as_posix()}")
            rows = [json.loads(line) for line in text.split("\n") if line]
            mine = [r["kind"] for r in rows if r["body"].get("key") == k]
            return bool(mine) and mine[-1] == "intent"

        def killed(after_s: float) -> dict:
            p = subprocess.Popen(command(*push()), cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                                 stdin=subprocess.DEVNULL)
            deadline = time.monotonic() + 120
            while not intent_open() and p.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(after_s)
            ended = p.poll() is not None
            p.kill()
            p.wait()
            return {"had_ended": ended, "there_when_killed": on_github(branch) == commit}

        def reconciled() -> dict:
            deadline = time.monotonic() + 120
            while True:
                got = run("reconcile")
                if not any(r["state"] == "busy" for r in got["answer"] or []) or time.monotonic() > deadline:
                    return got
                time.sleep(1)

        k = key("push-branch", {"repo": REPO, "branch": branch, "commit": commit})
        kills = []
        for after in (0.0, 0.6, 1.4):
            got = killed(after)
            got["reconciled"] = reconciled()
            got["there_after"] = on_github(branch) == commit
            got["open_after"] = intent_open()
            run(*delete())
            got["deleted"] = on_github(branch) == ""
            kills.append(got)
        cell("E2E-RN3 killed inside the effect", "whatever moment the kill takes, the reconciliation leaves the branch on "
             "GitHub once and no open intent", {"kills": kills},
             all(g["there_after"] and g["open_after"] is False and g["reconciled"]["exit"] == 0 and g["deleted"]
                 for g in kills) and any(not g["had_ended"] for g in kills))

        last = killed(0.0)
        was_there = on_github(branch) == commit
        assign(other, 4)
        settled = reconciled()
        states = [r["state"] for r in settled["answer"] or []]
        cell("E2E-RN4 killed, and the item moved away", "nothing is completed under the lost epoch: what happened is recorded "
             "and what did not happen is void", {"kill": last, "there": was_there, "reconciled": settled,
                                                 "after": on_github(branch) == commit},
             not last["had_ended"] and states == (["done"] if was_there else ["void"])
             and (on_github(branch) == commit) == was_there)

        assign(host, 5)
        run(*delete(5))
        cell("E2E-RN5 the new epoch", "the same host under a new epoch may act again", {"after": on_github(branch)},
             on_github(branch) == "")
    finally:
        if supervisor is not None:
            supervisor.close()
        if on_github(branch):
            git(Path(tempfile.gettempdir()) if not repo.exists() else repo, "push", "-q", URL, f":{branch}")
        cleaned = on_github(branch) == "" and on_github(f"{other}/e2e") == ""
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "branches_deleted": cleaned, "skill_commit": commit_of_skill,
                  "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "deleted" if cleaned else "BRANCHES LEFT", flush=True)
    return 0 if len(cells) == 5 and all(c["result"] == "pass" for c in cells) and cleaned else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
