"""Live e2e: the public network command with the real Tailscale,
GitHub CLI, agent CLI and ADB port, from the Windows host and the WSL host.

The host map of this run holds real device names, so the ledger and control
branches live in a local bare repository, and the evidence replaces every
name with the part it plays. Nothing is pushed to GitHub.

    python tests/e2e_network.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands import probes  # noqa: E402
from ledger.control import validate_hosts  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402

DISTRO = "Ubuntu-24.04"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "--", *args]


def to_wsl(path: Path) -> str:
    return call(["wsl.exe", "-d", DISTRO, "-e", "wslpath", "-a", str(path)], check=True).stdout.strip()


def adb_port_open() -> bool:
    try:
        socket.create_connection(("127.0.0.1", 5037), timeout=1).close()
        return True
    except OSError:
        return False


class Run:
    def __init__(self, evidence: Path):
        self.run_id = "network-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.remote = self.work / "remote.git"
        call(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()
        self.secrets: dict[str, str] = {}

    def redact(self, text: str) -> str:
        for name in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(name, f"<{self.secrets[name]}>")
        return text

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def control(self, obj: dict) -> None:
        clone = self.work / "owner"
        if not clone.exists():
            call(["git", "init", "-q", "-b", "control", str(clone)], check=True)
            for key, value in (("user.name", "e2e"), ("user.email", "e2e@vadgr.invalid"),
                               ("commit.gpgsign", "false")):
                call(["git", "config", key, value], cwd=clone, check=True)
            call(["git", "remote", "add", "origin", self.remote.as_uri()], cwd=clone, check=True)
        assert validate_hosts(obj) == [], validate_hosts(obj)
        (clone / "hosts.json").write_text(json.dumps(obj), encoding="utf-8")
        call(["git", "add", "-A"], cwd=clone, check=True)
        call(["git", "commit", "-q", "-m", "hosts"], cwd=clone, check=True)
        call(["git", "push", "-q", "origin", "control"], cwd=clone, check=True)

    def network(self, where: str = "windows") -> dict:
        script = SKILL / "commands" / "network.py"
        clone = self.work / f"phone-{where}"
        if not clone.exists():
            call(["git", "init", "-q", str(clone)], check=True)
        if where == "windows":
            call(["git", "remote", "add", "origin", self.remote.as_uri()], cwd=clone)
            cmd = [sys.executable, str(script), "--clone", str(clone)]
        else:
            # A clone on the Windows disk is not owned by the WSL user, so git
            # needs these two folders named as safe, for this call only.
            call(["git", "remote", "add", "origin", "file://" + to_wsl(self.remote)], cwd=clone)
            safe = ["env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=safe.directory", "GIT_CONFIG_VALUE_0=*"]
            # -e and not --, which would expand "$0" in a shell of its own; a
            # login shell, because the agent CLI is in the user's own path.
            cmd = ["wsl.exe", "-d", DISTRO, "-e", *safe, "bash", "-lc", 'exec python3 -B "$0" --clone "$1"',
                   to_wsl(script), to_wsl(clone)]
        r = call(cmd)
        return {"exit": r.returncode, "lines": r.stdout.splitlines(),
                "stderr": r.stderr.replace("\0", "").strip()[-300:]}

    def shown(self, screen: dict) -> dict:
        # A foreign node's line is its name, so only the count is kept.
        lines = [l for l in screen["lines"] if not l.endswith(" not a host") or l.startswith(("here:", "+"))]
        return {"exit": screen["exit"], "lines": [self.redact(l) for l in lines],
                "foreign_lines": len(screen["lines"]) - len(lines), "stderr": self.redact(screen["stderr"])}

    def execute(self) -> int:
        try:
            self.cells_on_this_network()
        finally:
            shutil.rmtree(self.work, ignore_errors=True)
            self.write()
        return 0 if len(self.cells) == 9 and all(c["result"] == "pass" for c in self.cells) else 1

    def cells_on_this_network(self) -> None:
        adb_before = adb_port_open()
        tailnet = probes.tailnet(probes.run_tool)
        assert tailnet.here is not None, tailnet.probe
        here = tailnet.here.name
        names = [n.name.lower() for n in tailnet.peers]
        unique = [n for n in tailnet.peers if names.count(n.name.lower()) == 1 and n.name.lower() != here.lower()
                  and n.addresses]
        said = {}
        for n in sorted(unique, key=lambda n: not n.online):
            r = call(["tailscale", "ping", "--c", "1", "--timeout", "5s", "--until-direct=false", n.addresses[0]])
            said.setdefault(r.returncode == 0, n)
            if len(said) == 2:
                break
        assert set(said) == {True, False}, "this tailnet needs one node that answers and one that does not"
        for i, n in enumerate(tailnet.peers):
            self.secrets[n.name] = f"node-{i}"
        self.secrets.update({here: "this-machine", said[True].name: "answering", said[False].name: "silent"})
        login = call(["gh", "api", "user", "--jq", ".login"], check=True).stdout.strip()
        self.secrets[login] = "login"
        account = json.loads(call([shutil.which("claude"), "auth", "status", "--json"]).stdout)
        private = [str(account[k]) for k in ("email", "orgName", "orgId") if account.get(k)] + [login]
        texts, screens = [], []

        def full_map(machine_account: str, bridge: str = "m4") -> dict:
            obj = host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099)),
                            host("vadgr-wsl-01", "m1", "wsl", (20100, 20199)),
                            host("vadgr-linux-01", "m2", "linux", (20000, 20099)),
                            host("vadgr-macos-01", "m3", "macos", (20000, 20099)),
                            host("vadgr-win-02", "m4", "windows", (20000, 20099), "backup")])
            obj["machine_account"], obj["phone_bridge_machine"] = machine_account, bridge
            names = {"m1": here, "m2": said[True].name, "m3": said[False].name, "m4": "vadgr-absent-e2e"}
            for row in obj["hosts"]:
                row["hostname"] = names[row["machine_id"]]
            return obj

        def run(where="windows") -> dict:
            screen = self.network(where)
            screens.append(screen["lines"])
            texts.append("\n".join(screen["lines"]) + screen["stderr"])
            return screen

        self.control(full_map(login))
        led = Ledger(self.work / "led", "vadgr-win-01", self.remote.as_uri())
        led.create_or_join(Lease("vadgr-win-01", 1, 0, 900))
        led.append("event", {})
        led.push()

        s = run()
        lines = s["lines"]
        self.cell("E2E-N1 machines", "this machine and the node that answers a ping are `answers`, the node that does "
                  "not is `silent`, and a name no node has is `not on tailnet`", self.shown(s),
                  s["exit"] == 0 and all(any(l.startswith(w) for l in lines) for w in
                                         (" win-01   answers", " wsl-01   answers", " linux-01 answers", " macos-01 silent",
                                          " win-02   not on tailnet")))
        self.cell("E2E-N2 conductor and fold", "the conductor with its fencing number, and the two hosts of one "
                  "computer under one machine", {"lines": self.shown(s)["lines"]},
                  lines[0] == "conductor win-01 #1" and lines[1:3] == ["m1", lines[2]]
                  and lines[2].startswith(" win-01") and lines[3].startswith(" wsl-01") and lines[4] == "m2")
        self.cell("E2E-N3 connectors", "tailnet, GitHub and agent pass with this machine's own logins",
                  {"lines": [l for l in lines if l.startswith(("here:", "      agent"))]},
                  "here: tailnet pass github pass" in lines and "      agent pass" in lines)
        self.cell("E2E-N4 foreign nodes", "every other node of the tailnet is counted or listed as not a host",
                  {"foreign_lines": self.shown(s)["foreign_lines"], "counted": [l for l in lines if l.startswith("+")]},
                  (lambda n: f"+{n} not a host" in lines or self.shown(s)["foreign_lines"] == n)(
                      len([x for x in tailnet.peers if x.name.lower() not in
                           {here.lower(), said[True].name.lower(), said[False].name.lower()}])))

        self.control(full_map("vadgr-no-such-account"))
        wrong = run()
        self.cell("E2E-N5 wrong account", "a working login that is not the machine account is a GitHub fail",
                  self.shown(wrong), "here: tailnet pass github fail" in wrong["lines"])

        self.control(full_map(login, bridge="m1"))
        phone = run()
        want = probes.phone().result
        self.cell("E2E-N6 phone", "on the bridge machine the phone is probed, and with no ADB server it fails",
                  {"line": [l for l in phone["lines"] if l.startswith("phone")], "direct_probe": want},
                  f"phone m1 {want}" in phone["lines"])
        adb_after = adb_port_open()
        self.cell("E2E-N7 no server started", "the ADB port is as it was before the run",
                  {"open_before": adb_before, "open_after": adb_after}, adb_before == adb_after)

        # An idle distribution restarts, and Tailscale in it then needs a while.
        alive = subprocess.Popen(["wsl.exe", "-d", DISTRO, "-e", "sleep", "300"])
        state, deadline = None, time.monotonic() + 60
        while state != "Running" and time.monotonic() < deadline:
            try:
                state = json.loads(call(wsl("tailscale", "status", "--json")).stdout).get("BackendState")
            except ValueError:
                state = None
            time.sleep(1)
        there = run("wsl")
        alive.kill()
        word = "pass" if state == "Running" else "fail"
        self.cell("E2E-N8 WSL host", "the command runs on the WSL host, and its tailnet line is what Tailscale in WSL "
                  "says", {"tailscale_in_wsl": state, **self.shown(there)},
                  there["exit"] == 0 and any(l.startswith(f"here: tailnet {word}") or
                                             (word == "pass" and l == "here: not a host") for l in there["lines"]))
        leaked = [i for i, p in enumerate(private) for t in texts if p.lower() in t.lower()]
        wide = [1 for lines in screens for l in lines if len(l) > 40]
        long = [1 for lines in screens if not 0 < len(lines) <= 15]
        self.cell("E2E-N9 privacy and size", "no screen shows the account's email, organisation or login, and none is "
                  "empty, wider than 40 columns or longer than 15 lines",
                  {"private_values_shown": len(leaked), "too_wide": len(wide), "too_long": len(long)},
                  not leaked and not wide and not long)

    def write(self) -> None:
        def version(cmd):
            return call(cmd).stdout.strip().replace("\0", "").splitlines()[:1]
        result = {
            "run_id": self.run_id, "started": self.started, "finished": datetime.now(timezone.utc).isoformat(),
            "remote": "a local bare repository",
            "hosts": {"windows": {"python": sys.version.split()[0], "git": version(["git", "--version"]),
                                  "tailscale": version(["tailscale", "version"]),
                                  "gh": version(["gh", "--version"]),
                                  "claude": version([shutil.which("claude"), "--version"])},
                      "wsl": {"distro": DISTRO, "git": version(wsl("git", "--version")),
                              "python": version(wsl("python3", "--version")),
                              "tailscale": version(wsl("tailscale", "version"))}},
            "skill_commit": version(["git", "-C", str(SKILL), "rev-parse", "HEAD"])[0],
            "uncommitted_changes": version(["git", "-C", str(SKILL), "status", "--porcelain", "."]),
            "cells": self.cells,
        }
        text = self.redact(json.dumps(result, indent=2)) + "\n"
        (self.evidence / "results.json").write_text(text, encoding="utf-8", newline=chr(10))
        print(self.run_id, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(Run(parser.parse_args().evidence).execute())
