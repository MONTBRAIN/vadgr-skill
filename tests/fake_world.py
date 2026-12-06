"""A world kept in one file, that effects change through a real child process, so a
runner can be killed at any step and the world still be read."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from effects.kinds import Found, Kind  # noqa: E402

CHILD = str(Path(__file__).resolve().parent / "effect_child.py")


class World:
    """Each effect appends its name to the file; a lookup counts it."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def did(self) -> list[str]:
        try:
            return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]
        except FileNotFoundError:
            return []

    def do(self, name: str) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(name) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    @property
    def mute(self) -> Path:
        return self.path.with_name("mute")     # while it exists, a lookup cannot tell


def look(tools, fields) -> Found:
    if tools.mute.exists():
        return Found("unknown", "the world does not answer")
    return Found("done", "seen") if fields["name"] in tools.did() else Found("absent", "")


def command(tools, fields) -> list[str]:
    return [sys.executable, "-B", CHILD, str(tools.path), fields["name"], fields.get("how", "do")]


KINDS = {
    "thing": Kind("thing", ("name", "how"), False, look, command),
    "once": Kind("once", ("name", "how"), True, look, command),
}


def wait_for(test, seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while not test() and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(test())
