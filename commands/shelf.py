"""The folder that other hosts copy from, and the one account that reads it, on a Linux host. It is
outside the home of the host, so that account needs no way through it."""

from __future__ import annotations

import json
import os
from pathlib import Path

from commands.probes import Run
from commands.toolchain import Missing

ACCOUNT, HOME = "vadgr-artifacts", Path("/var/lib/vadgr-artifacts")
_PLACE, _TIMEOUT_S = HOME / "artifacts", 60


def needs(run: Run, platform: str, homes: tuple[Path, ...], uid: int | None = None) -> list[Missing]:
    """`homes`: what others on this machine may not read, since that account runs commands."""
    if platform != "linux":
        return []
    uid, home, place, found = os.getuid() if uid is None else uid, HOME.as_posix(), _PLACE.as_posix(), []

    def need(why: str, *commands: list[str]) -> None:
        found.append(Missing(ACCOUNT, f"{ACCOUNT}: {why}", [["sudo", "-n", *c] for c in commands], True, False))

    row = run(["getent", "passwd", ACCOUNT], _TIMEOUT_S).out.strip().split(":")
    if len(row) != 7:
        # Tailscale SSH starts the command of a copy through the shell of the account.
        need("there is no such account", ["useradd", "--system", "--no-create-home", "--home-dir", home, "--shell", "/bin/sh", ACCOUNT])
    elif row[5:] != [home, "/bin/sh"]:
        need("its home or its shell is another", ["usermod", "--home", home, "--shell", "/bin/sh", ACCOUNT])
    if run(["stat", "-c", "%u %a", home, place], _TIMEOUT_S).out.split("\n")[:2] != ["0 755", f"{uid} 755"]:
        need("its folder is not there, or others can change it", ["install", "-d", "-o", "root", "-g", "root", "-m", "0755", home],
             ["install", "-d", "-o", str(uid), "-m", "0755", place])
    shown = [line for line in run(["stat", "-c", "%a %n", *map(str, homes)], _TIMEOUT_S).out.splitlines() if line.partition(" ")[0][-1:] == "0"]
    if len(shown) != len(homes):
        found.append(Missing(ACCOUNT, f"{ACCOUNT}: others can read the files of this host", [["chmod", "o-rwx", *map(str, homes)]], False, False))
    prefs = run(["tailscale", "debug", "prefs"], _TIMEOUT_S)
    try:
        on = json.loads(prefs.out).get("RunSSH") is True
    except (ValueError, AttributeError, RecursionError):
        on = False
    if not on:
        need("no other host can reach it, since Tailscale SSH is off", ["tailscale", "set", "--ssh"])
    return found


def show(path: Path) -> None:
    """Lets the account read that file, whatever the umask of this session is."""
    path.parent.chmod(0o755)
    path.chmod(0o644)
