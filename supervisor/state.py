"""The files under <VADGR_HOME>/supervisor: each one is whole or absent, whatever
moment the power goes."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from ledger.control import write_durably

_WINDOWS = os.name == "nt"        # where a reader can hold a file against its removal
_NAME = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")


class State:
    def __init__(self, home: Path):
        self.folder = Path(home) / "supervisor"

    def path(self, name: str) -> Path:
        if not _NAME.match(name) or ".." in name.split("/"):
            raise ValueError(f"{name!r} is not a state file name")
        return self.folder / name

    def write_text(self, name: str, text: str, patience_s: float = 2.0) -> None:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_durably(path, text, patience_s)

    def write(self, name: str, obj: dict, patience_s: float = 2.0) -> None:
        self.write_text(name, json.dumps(obj, sort_keys=True) + "\n", patience_s)

    def read_text(self, name: str) -> str | None:
        try:
            return self.path(name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def read(self, name: str) -> dict | None:
        try:
            obj = json.loads(self.read_text(name) or "")
        except (ValueError, RecursionError):
            return None
        return obj if isinstance(obj, dict) else None

    def remove(self, name: str, patience_s: float = 2.0) -> None:
        path, deadline = self.path(name), time.monotonic() + patience_s
        while True:
            try:
                return path.unlink(missing_ok=True)
            except PermissionError:
                # On Windows whoever has the file open stops the removal for a moment; anywhere
                # else the error is a refusal that waiting does not change.
                if not _WINDOWS or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)


class RevivalState(State):
    """The files that the launcher shares with the supervisor, under <VADGR_HOME>/revival."""

    def __init__(self, home: Path):
        super().__init__(home)
        self.folder = Path(home) / "revival"
