"""Live e2e: real effects on GitHub through the runner, killed between
the effect and its completion and reconciled, from the Windows host and the WSL host.

Only effects that leave nothing behind are made: an orphan branch, which starts no
workflow, pushed and deleted. The lookups of the other kinds are read against real
pull requests. The temporary ledger branch is deleted.

    python tests/e2e_effects.py --evidence <dir>

With --lookups it runs the lookups alone, on this host: GitHub is only read, and
nothing is pushed.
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
from commands.protections import Api  # noqa: E402
from effects.kinds import KINDS  # noqa: E402
from effects.runner import Runner  # noqa: E402
from effects.tools import Tools  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402

DISTRO = "Ubuntu-24.04"
REPO = "MONTBRAIN/vadgr-docs"
URL = f"https://github.com/{REPO}.git"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                          stdin=subprocess.DEVNULL, env=env, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def tools(home: Path) -> Tools:
    return Tools(Api(run_tool), worktree=lambda repo: str(home / "work"), push_url=lambda repo: URL)


def runner(home: Path, branch: str, host: str, at=lambda step: None, guard=lambda: None) -> Runner:
    ledger = Ledger(home / "ledger", host, URL, branch=branch)
    ledger.create_or_join(Lease(host, 1, 0, 900))
    return Runner(home, ledger, host_platform(), guard=guard, authority=lambda k, f, c: None, tools=tools(home), at=at)


def fields(home: Path, host: str) -> dict:
    commit = call(["git", "rev-parse", "HEAD"], cwd=home / "work", check=True).stdout.strip()
    return {"repo": REPO, "branch": f"{host}/e2e", "commit": commit}


def stopped(home: Path, branch: str, host: str, step: str) -> int:
    """A runner that stands still at one step, to be killed there."""
    def at(now: str) -> None:
        if now == step:
            (home / f"stopped-{step}").write_text(step)
            time.sleep(600)

    runner(home, branch, host, at).perform("push-branch", fields(home, host), "e2e")
    return 0


def remote_branch(host: str) -> str:
    # From a folder of no repository, and a failure is never an absence.
    r = call(["git", "ls-remote", "--heads", URL, f"{host}/e2e"], cwd=tempfile.gettempdir(), check=True)
    return r.stdout.split("\t")[0]


def lookups(home: Path) -> dict:
    """What each lookup says of real pull requests. It only reads."""
    t = tools(home)
    pull = json.loads(call(["gh", "api", f"repos/{REPO}/pulls/206"], check=True).stdout)
    look = lambda kind, **x: KINDS[kind].look(t, {"repo": REPO, **x}).state  # noqa: E731
    owner = pull["head"]["user"]["login"]
    found = {
        "open_206": look("open-pull-request", owner=owner, branch=pull["head"]["ref"], base="master", title="x", body="x"),
        "open_none": look("open-pull-request", owner=owner, branch="no-such-branch", base="master", title="x", body="x"),
        "edited_206": look("edit-pull-request", number="206", title=pull["title"], body=pull["body"]),
        "not_edited": look("edit-pull-request", number="206", title="another", body=pull["body"]),
        "closed_206": look("close-pull-request", number="206"),
        "review_none": look("submit-review", number="206", head=pull["head"]["sha"], host="vadgr-none-01", gate="code-review",
                            findings="0", model="claude-fable-5-2"),
        "comment_none": look("comment", number="206", body="no such comment"),
        "issue_none": look("issue", label="vadgr-escalation", title="x", of="x", assignee="-", body="x"),
        "no_repository": KINDS["comment"].look(t, {"repo": "MONTBRAIN/no-such", "number": "1", "body": "x"}).state,
    }
    return {"lookups": found, "state_of_206": pull["state"]}


def worker(home: Path, branch: str, host: str) -> dict:
    work = home / "work"
    work.mkdir(parents=True)
    for a in (("init", "-q"), ("config", "user.name", host), ("config", "user.email", f"{host}@vadgr.invalid"),
              ("config", "commit.gpgsign", "false"), ("commit", "-q", "--allow-empty", "-m", "e2e")):
        call(["git", *a], cwd=work, check=True)
    f = fields(home, host)
    out: dict = {}
    r = runner(home, branch, host)
    forbidden = runner(home, branch, host, guard=lambda: "HALT by the e2e").perform("push-branch", f, "e2e")
    out["forbidden"] = [forbidden.state, forbidden.why, remote_branch(host)]
    unlisted = r.perform("merge", {"repo": REPO, "number": "206"}, "e2e")
    out["unlisted"] = [unlisted.state, unlisted.why]
    default = r.perform("push-branch", {**f, "branch": "master"}, "e2e")
    out["default_branch"] = [default.state, default.why]

    for step in ("intent", "acted"):
        p = subprocess.Popen([sys.executable, "-B", str(HERE), "--stop-at", step, "--home", str(home), "--branch", branch,
                              "--host", host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 120
        while not (home / f"stopped-{step}").exists() and time.monotonic() < deadline and p.poll() is None:
            time.sleep(0.05)
        p.kill()
        p.wait()
        on_github = remote_branch(host) == f["commit"]
        again = runner(home, branch, host)
        results = [x.state for x in again.reconcile()]
        records = [x.kind for x in again._ledger.records(host) if x.kind in ("intent", "completion")]
        out[f"killed_at_{step}"] = {"branch_there_when_killed": on_github, "reconciled": results,
                                    "branch_there_after": remote_branch(host) == f["commit"], "records": records,
                                    "open": len(again._open())}
        gone = again.perform("delete-branch", {"repo": REPO, "branch": f["branch"]}, "e2e")
        out[f"killed_at_{step}"]["deleted"] = [gone.state, remote_branch(host)]
    twice = runner(home, branch, host)
    out["twice"] = [twice.perform("push-branch", f, "e2e").state, twice.perform("push-branch", f, "e2e").state]
    out["cleaned"] = [twice.perform("delete-branch", {"repo": REPO, "branch": f["branch"]}, "e2e").state, remote_branch(host)]

    return {**out, **lookups(home)}


class Run:
    def __init__(self, evidence: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id, self.branch = f"effects-{stamp}", f"e2e-ledger-{stamp}"
        self.hosts = {"windows": f"e2e-win-{stamp.lower()}", "wsl": f"e2e-wsl-{stamp.lower()}"}
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()
        self.cleaned = False

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def on(self, where: str) -> dict:
        tail = ["--worker", "--branch", self.branch, "--host", self.hosts[where], "--home"]
        if where == "windows":
            r = call([sys.executable, "-B", str(HERE), *tail, str(self.work / "h")])
        else:
            home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
            here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
            r = call(wsl("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                         "GIT_CONFIG_VALUE_0=!gh auth git-credential", "bash", "-lc", 'exec python3 -B "$@"', "sh", here,
                         *tail, home))
            call(wsl("rm", "-rf", home))
        try:
            return json.loads(r.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": r.stderr[-1800:]}

    def left(self) -> list[str]:
        r = call(["git", "ls-remote", "--heads", URL, self.branch, *(f"{h}/e2e" for h in self.hosts.values())],
                 cwd=HERE.parent)
        assert r.returncode == 0, r.stderr
        return [line.split("\t")[1] for line in r.stdout.splitlines()]

    def lookups(self, number: int, where: str, got: dict) -> None:
        want = {"open_206": "done", "open_none": "absent", "edited_206": "done", "not_edited": "absent",
                "closed_206": "absent" if got.get("state_of_206") == "open" else "done",
                "review_none": "absent", "comment_none": "absent", "issue_none": "absent", "no_repository": "unknown"}
        self.cell(f"E2E-RC{number} lookups on {where}", "each lookup tells the truth about a real pull request",
                  {k: got[k] for k in ("lookups", "state_of_206", "error") if k in got}, got.get("lookups") == want)

    def write(self, **more) -> None:
        remove_tree(self.work)
        result = {"run_id": self.run_id, "started": self.started,
                  "finished": datetime.now(timezone.utc).isoformat(), "remote": URL, **more,
                  "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                  "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                  "cells": self.cells}
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline=chr(10))

    def read_only(self) -> int:
        """The lookups of this host alone: nothing is pushed, so nothing is left to delete."""
        try:
            self.lookups(4 if host_platform() == "windows" else 8, host_platform(), lookups(self.work))
        finally:
            self.write(only="lookups")
            print(self.run_id, "read only", flush=True)
        return 0 if [c["result"] for c in self.cells] == ["pass"] else 1

    def execute(self) -> int:
        try:
            for n, where in enumerate(("windows", "wsl")):
                got = self.on(where)
                pick = lambda *keys: {k: got.get(k) for k in (*keys, "error") if k in got}  # noqa: E731
                self.cell(f"E2E-RC{4 * n + 1} refusals on {where}", "a forbidden moment, an unlisted effect and a default "
                          "branch make nothing", pick("forbidden", "unlisted", "default_branch"),
                          got.get("forbidden", [""])[0] == "refused" and got["forbidden"][2] == ""
                          and got.get("unlisted", [""])[0] == "refused" and got.get("default_branch", [""])[0] == "refused")
                a, b = got.get("killed_at_intent", {}), got.get("killed_at_acted", {})
                self.cell(f"E2E-RC{4 * n + 2} killed and reconciled on {where}", "killed after its intent the effect is "
                          "made by the reconciliation; killed after the effect it is only completed; each once",
                          pick("killed_at_intent", "killed_at_acted"),
                          a.get("branch_there_when_killed") is False and a.get("reconciled") == ["done"]
                          and a.get("branch_there_after") is True and a.get("records") == ["intent", "completion"]
                          and b.get("branch_there_when_killed") is True and b.get("reconciled") == ["done"]
                          and b.get("records", [])[-2:] == ["intent", "completion"] and a.get("open") == b.get("open") == 0)
                self.cell(f"E2E-RC{4 * n + 3} twice and deleted on {where}", "the same wish twice is done twice and made "
                          "once, and the deletion is read back", pick("twice", "cleaned"),
                          got.get("twice") == ["done", "done"] and got.get("cleaned") == ["done", ""]
                          and a.get("deleted") == ["done", ""] and b.get("deleted") == ["done", ""])
                self.lookups(4 * n + 4, where, got)
        finally:
            for name in self.left():
                call(["git", "push", "-q", URL, f":{name}"], cwd=HERE.parent)
            self.cleaned = self.left() == []
            self.write(branches_deleted=self.cleaned)
            print(self.run_id, "deleted" if self.cleaned else f"LEFT {self.left()}", flush=True)
        return 0 if len(self.cells) == 8 and all(c["result"] == "pass" for c in self.cells) and self.cleaned else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--lookups", action="store_true", help="read GitHub alone, push nothing")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--stop-at")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--branch")
    parser.add_argument("--host")
    args = parser.parse_args()
    if args.stop_at:
        sys.exit(stopped(args.home, args.branch, args.host, args.stop_at))
    if args.worker:
        print(json.dumps(worker(args.home, args.branch, args.host)), flush=True)
        sys.exit(0)
    run = Run(args.evidence)
    sys.exit(run.read_only() if args.lookups else run.execute())
