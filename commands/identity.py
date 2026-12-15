"""Which host this is: its row in the host map, and the identity file that is
written once."""

from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path
from typing import Callable

from commands import windows_lock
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


def identify(host_map: dict, platform: str, hostname: str | None) -> tuple[dict | None, str]:
    """The map holds a name and a platform once. WSL has the name of its Windows machine."""
    if not hostname:
        return None, "this machine has no host name that setup can read"
    for row in host_map["hosts"]:
        if (row["platform"], row["hostname"].lower()) == (platform, hostname.lower()):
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


def windows_home(row: dict) -> str | None:
    """Why a WSL host may not be set up yet: it shares the machine lock of the Windows host of its machine,
    and only the identity at that host's home says the lock folder is that host's."""
    if row["platform"] != "wsl":
        return None
    found = windows_lock.home_identity()
    if found is None:
        return f"{windows_lock.HOME}\\{IDENTITY_FILE} cannot be read; run setup of the Windows host of this machine first"
    if found.get("platform") != "windows" or found.get("machine_id") != row["machine_id"]:
        return f"{windows_lock.HOME}\\{IDENTITY_FILE} names no Windows host of the machine {row['machine_id']}"
    return None


def keep(home: Path, row: dict) -> str | None:
    """Write the identity once. The reason when another one is there."""
    path = Path(home) / IDENTITY_FILE
    if path.exists():
        return problem(home, row)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_durably(path, json.dumps(_wanted(row), indent=2) + "\n")
    return None
