"""The exit records: written by a session at its end, one file per token that no
other process writes, and read by the supervisor."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from supervisor.state import State

FOLDER = "exits"
_TOKEN = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class ExitRecord:
    token: str
    code: int
    reason: str
    planned: bool
    ticks: int                   # completed before this end
    reset_at: str | None         # of a rate limit


def write(state: State, record: ExitRecord) -> None:
    if not _TOKEN.match(record.token):
        raise ValueError("this is not a session token")
    state.write(f"{FOLDER}/{record.token}", {"schema": 1, **asdict(record)})


def read(state: State, token: str) -> ExitRecord | None:
    if not _TOKEN.match(token):
        return None
    obj = state.read(f"{FOLDER}/{token}")
    if obj is None or obj.get("schema") != 1 or obj.get("token") != token:
        return None
    if (type(obj.get("code")) is not int or type(obj.get("ticks")) is not int or obj["ticks"] < 0
            or type(obj.get("planned")) is not bool or not isinstance(obj.get("reason"), str)
            or not isinstance(obj.get("reset_at"), (str, type(None)))):
        return None
    return ExitRecord(token, obj["code"], obj["reason"], obj["planned"], obj["ticks"], obj["reset_at"])


def prune(state: State, keep: set[str]) -> None:
    folder = state.folder / FOLDER
    if folder.is_dir():
        for path in folder.iterdir():
            if path.name not in keep:
                path.unlink(missing_ok=True)
