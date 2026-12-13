"""Which host this is: its row in the host map, and the identity file that is
written once."""

from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path
from typing import Callable

from ledger.control import write_durably

IDENTITY_FILE = "host.json"


def os_hostname(platform: str, *, gethostname: Callable[[], str] = socket.gethostname,
                etc_hostname: Path = Path("/etc/hostname")) -> str | None:
    """The name the owner sets and the network does not change."""
    if platform == "windows":
        # The whole DNS host name, as the tailnet shows it. COMPUTERNAME is the
        # NetBIOS name, cut at 15 characters.
        try:
            return gethostname() or None
        except OSError:
            return None
    if platform == "macos":
        try:
            r = subprocess.run(["scutil", "--get", "HostName"], capture_output=True, text=True, timeout=20,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return (r.stdout.strip() or None) if r.returncode == 0 else None
    try:
        lines = etc_hostname.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    names = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return names[0] if names else None


def identify(host_map: dict, platform: str, hostname: str | None, host_id: str | None) -> tuple[dict | None, str]:
    if not hostname:
        return None, "this machine has no host name that setup can read"
    if platform == "wsl" and host_id is None:
        return None, "in WSL the host id comes from the Windows setup, as --host-id"
    if platform != "wsl" and host_id is not None:
        return None, "--host-id is only for WSL"
    for row in host_map["hosts"]:
        if row["platform"] != platform or row["hostname"].lower() != hostname.lower():
            continue
        if host_id is None or row["host_id"] == host_id:
            return row, ""
    return None, "the host map names no such host on this machine"


def _wanted(row: dict) -> dict:
    return {"schema": 1, "host_id": row["host_id"], "machine_id": row["machine_id"], "platform": row["platform"]}


def problem(home: Path, row: dict) -> str | None:
    """Why the identity that is written is not this host's."""
    path = Path(home) / IDENTITY_FILE
    if not path.exists():
        return f"{IDENTITY_FILE} is not there"
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"{IDENTITY_FILE} is there and cannot be read"
    return None if found == _wanted(row) else f"{IDENTITY_FILE} already names another host"


def keep(home: Path, row: dict) -> str | None:
    """Write the identity once. The reason when another one is there."""
    path = Path(home) / IDENTITY_FILE
    if path.exists():
        return problem(home, row)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_durably(path, json.dumps(_wanted(row), indent=2) + "\n")
    return None
