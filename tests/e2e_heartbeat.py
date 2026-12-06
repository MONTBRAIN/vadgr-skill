"""Live e2e: heartbeats to GitHub from the Windows host and the WSL
host, each read by the other, and a real supervisor whose cycle hangs while
its heartbeat goes on, found hung and ended. Its test refs are deleted.

    python tests/e2e_heartbeat.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands import register  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.alive import Phase, Stamp, hung  # noqa: E402
from supervisor.heartbeat import Heartbeat  # noqa: E402
from supervisor.loop import Supervisor, holder, holder_alive  # noqa: E402

DISTRO = "Ubuntu-24.04"
# A stand-in for the snapshot store, which the owner creates; the
# product pushes its beats there, never to this repository.
URL = "https://github.com/MONTBRAIN/vadgr-docs.git"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, env=env, **kwargs)


def tried(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    for attempt in range(4):
        try:
            r = call(cmd, **kwargs)
            if r.returncode == 0:
                return r
        except subprocess.TimeoutExpired:
            pass
        time.sleep(5 * (attempt + 1))
    return call(cmd, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def worker(mode: str, home: Path, platform: str, host: str, seconds: float) -> int:
    """A supervisor that stamps once and whose cycle then does nothing at all,
    while its heartbeat goes on."""
    if mode == "judge":
        # If it ever stops, the evidence says where.
        faulthandler.dump_traceback_later(150, exit=True)
        # A second process of the same host, as the revival is.
        before = hung(home, platform, seconds)
        named = holder(home)
        deadline = time.monotonic() + 60
        while not hung(home, platform, seconds) and time.monotonic() < deadline:
            time.sleep(0.2)
        found, alive = hung(home, platform, seconds), holder_alive(home, platform)
        ended = machine.end(named, platform) if found and named else False
        print(json.dumps({"hung_at_first": before, "hung_later": found, "alive_when_hung": alive, "ended": ended,
                          "alive_after": holder_alive(home, platform),
                          "lock_free": Supervisor(home, platform).start()}), flush=True)
        return 0
    s = Supervisor(home, platform)
    assert s.start()
    stamp = Stamp(s.state, s.process, s.nonce, "e2e")
    stamp.set(Phase("running"))
    beat = Heartbeat(lambda p: register.heartbeat(URL, host, p.name, p.reason, nonce=s.nonce), lambda: stamp.phase, 6)
    beat.start()
    print(json.dumps({"nonce": s.nonce, "pid": s.process.pid}), flush=True)
    time.sleep(seconds)
    return 0


class Run:
    def __init__(self, evidence: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id = f"heartbeat-{stamp}"
        self.hosts = {"windows": f"e2e-win-{stamp.lower()}", "wsl": f"e2e-wsl-{stamp.lower()}"}
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.wsl_home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
        self.wsl_here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def command(self, where: str, mode: str, seconds: float) -> list[str]:
        home = str(self.work / "home") if where == "windows" else self.wsl_home
        tail = ["--worker", mode, "--home", home, "--platform", where, "--host", self.hosts[where],
                "--seconds", str(seconds)]
        if where == "windows":
            return [sys.executable, "-B", str(HERE), *tail]
        return wsl("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                   "GIT_CONFIG_VALUE_0=!gh auth git-credential", "python3", "-B", self.wsl_here, *tail)

    def beat(self, host: str, reader: str) -> dict:
        """The host's beat as the other host reads it from GitHub."""
        script = (f"d=$(mktemp -d) && cd $d && git init -q && git fetch -q {URL} refs/vadgr/heartbeat/{host}:refs/b && "
                  "git cat-file blob refs/b:heartbeat.json; rm -rf $d")
        if reader == "wsl":
            r = call(wsl("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                         "GIT_CONFIG_VALUE_0=!gh auth git-credential", "bash", "-c", script))
        else:
            d = tempfile.mkdtemp(dir=self.work)
            call(["git", "init", "-q"], cwd=d)
            call(["git", "fetch", "-q", URL, f"refs/vadgr/heartbeat/{host}:refs/b"], cwd=d)
            r = call(["git", "cat-file", "blob", "refs/b:heartbeat.json"], cwd=d)
        try:
            return json.loads(r.stdout)
        except ValueError:
            return {}

    def cells_on(self, where: str, first: int) -> None:
        other = "wsl" if where == "windows" else "windows"
        # Its cycle hangs from the start, and the limit is 45 seconds here.
        p = subprocess.Popen(self.command(where, "hang", 240), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            got = json.loads(p.stdout.readline())
            judge = subprocess.Popen(self.command(where, "judge", 45), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            seen: list[dict] = []
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and len({b.get("at") for b in seen if b}) < 3:
                seen.append(self.beat(self.hosts[where], other))
                time.sleep(1)
            beats = [b for b in seen if b]
            ats = sorted({b["at"] for b in beats})
            self.cell(f"E2E-W{first} heartbeat of {where}", "the other host reads at least three different beats, with "
                      "the phase and the nonce of this supervisor", {"times": ats, "last": beats[-1] if beats else None},
                      len(ats) >= 3 and all(b["nonce"] == got["nonce"] and b["phase"] == "running" for b in beats))
            out, err = judge.communicate(timeout=180)
            verdict = json.loads(out.splitlines()[-1]) if out.strip() else {"error": err[-2500:]}
            self.cell(f"E2E-W{first + 1} hang on {where}", "while beats still came, the stopped cycle is found hung after "
                      "the limit, the process is ended, and the lock is free", verdict,
                      verdict.get("hung_at_first") is False and verdict.get("hung_later") is True
                      and verdict.get("alive_when_hung") is True and verdict.get("ended") is True
                      and verdict.get("alive_after") is False and verdict.get("lock_free") is True)
        finally:
            if p.poll() is None:
                p.kill()
            p.communicate()

    def refs(self) -> list[str]:
        r = tried(["git", "ls-remote", URL, *(f"refs/vadgr/heartbeat/{h}" for h in self.hosts.values())], cwd=HERE.parent)
        assert r.returncode == 0, r.stderr
        return [l.split("\t")[1] for l in r.stdout.splitlines()]

    def execute(self) -> int:
        alive = subprocess.Popen(wsl("sleep", "900"))
        try:
            self.cells_on("windows", 1)
            self.cells_on("wsl", 3)
        finally:
            alive.kill()
            for ref in self.refs():
                tried(["git", "push", "-q", URL, f":{ref}"], cwd=HERE.parent)
            self.cleaned = self.refs() == []
            call(wsl("rm", "-rf", self.wsl_home))
            shutil.rmtree(self.work, ignore_errors=True)
            self.write()
        return 0 if len(self.cells) == 4 and all(c["result"] == "pass" for c in self.cells) and self.cleaned else 1

    def write(self) -> None:
        def version(cmd):
            return (call(cmd).stdout.replace("\0", "").splitlines() or [""])[0]
        result = {"run_id": self.run_id, "started": self.started, "finished": datetime.now(timezone.utc).isoformat(),
                  "remote": URL, "refs_deleted": self.cleaned,
                  "hosts": {"windows": {"python": sys.version.split()[0], "git": version(["git", "--version"])},
                            "wsl": {"distro": DISTRO, "git": version(wsl("git", "--version")),
                                    "python": version(wsl("python3", "--version"))}},
                  "skill_commit": version(["git", "-C", str(SKILL), "rev-parse", "HEAD"]),
                  "uncommitted_changes": version(["git", "-C", str(SKILL), "status", "--porcelain", "."]),
                  "cells": self.cells}
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8",
                                                    newline=chr(10))
        print(self.run_id, "deleted" if self.cleaned else "NOT DELETED", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--worker")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--platform")
    parser.add_argument("--host")
    parser.add_argument("--seconds", type=float)
    args = parser.parse_args()
    if args.worker:
        sys.exit(worker(args.worker, args.home, args.platform, args.host, args.seconds))
    sys.exit(Run(args.evidence).execute())
