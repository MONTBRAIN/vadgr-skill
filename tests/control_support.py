"""A remote that has both the ledger and the control branch, for the tests that
read the two together."""

from __future__ import annotations

import json
from pathlib import Path

from tests.support import RemoteCase, git


def host(host_id: str, machine: str, platform: str, ports: tuple[int, int], role: str = "primary",
         hostname: str | None = None) -> dict:
    # By default a machine's name in upper case; a guest passes its own.
    return {"host_id": host_id, "machine_id": machine, "hostname": hostname or machine.upper(), "platform": platform,
            "profile": "cli" if platform == "wsl" else "native",
            "architecture": "arm64" if platform == "macos" else "x86_64",
            "role": role, "port_range": list(ports)}


def host_map(hosts: list[dict]) -> dict:
    machines = sorted({h["machine_id"] for h in hosts})
    return {"schema": 1, "machine_account": "vadgr-bot", "phone_bridge_machine": machines[-1],
            "machines": [{"machine_id": m} for m in machines], "hosts": hosts}


VERSION_ONE = host_map([
    host("vadgr-win-01", "m1", "windows", (20000, 20099)),
    host("vadgr-wsl-01", "m1", "wsl", (20100, 20199)),
    host("vadgr-linux-01", "m1", "linux", (20200, 20299), hostname="M1-GUEST"),
    host("vadgr-macos-01", "m2", "macos", (20000, 20099)),
])


class ControlCase(RemoteCase):
    def setUp(self) -> None:
        super().setUp()
        self.control = self.tmp / "owner"
        git(self.tmp, "init", "-q", "-b", "control", str(self.control))
        git(self.control, "config", "user.name", "The Owner")
        git(self.control, "config", "user.email", "owner@example.invalid")
        git(self.control, "config", "commit.gpgsign", "false")
        git(self.control, "config", "core.autocrlf", "false")
        git(self.control, "remote", "add", "origin", self.remote_url)
        self.owner_writes("hosts.json", json.dumps(VERSION_ONE), "hosts: version one")

    def owner_writes(self, name: str, text: str | None, subject: str) -> None:
        path = self.control / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        git(self.control, "add", "-A")
        git(self.control, "commit", "-q", "-m", subject)
        git(self.control, "push", "-q", "origin", "control")

    def any_clone(self, name: str = "phone") -> Path:
        clone = self.tmp / name
        git(self.tmp, "init", "-q", str(clone))
        git(clone, "remote", "add", "origin", self.remote_url)
        return clone
