"""A process that outlives the one that starts it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def start(args: list[str], log) -> subprocess.Popen:
    options = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT}
    if os.name != "nt":
        return subprocess.Popen(args, start_new_session=True, **options)
    # A hidden console and not none at all: with none, each tool it starts would
    # open a window of its own.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # Out of the job of the caller, whose end would end it.
        return subprocess.Popen(args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except PermissionError:
        return subprocess.Popen(args, creationflags=flags, **options)


def log_of(home: Path, name: str):
    path = Path(home) / "logs" / f"{name}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists():
            os.replace(path, path.with_name(path.name + ".previous"))
        return open(path, "wb")
    except OSError:
        return open(os.devnull, "wb")        # a running supervisor holds it open
