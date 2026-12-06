"""What a main session says of its ticks, in one file per token that no other process
writes. Every time is monotonic and of one boot."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from supervisor.children import NAME
from supervisor.state import State

FOLDER = "ticks"
# The only declared durations that hold the role.
KINDS = ("own-build", "child-pass", "live-pass", "other")


@dataclass(frozen=True)
class Doing:
    kind: str
    item: str
    since: float
    until: float


@dataclass(frozen=True)
class Ticks:
    token: str
    completed: int = 0
    boot: str = ""
    mono: float | None = None        # of the last completed tick
    assignable: bool = False         # work existed that could be assigned
    unassigned: bool = False         # and that tick left it
    doing: Doing | None = None


def _number(value: Any) -> bool:
    return type(value) in (int, float)


def write(state: State, ticks: Ticks) -> None:
    state.write(f"{FOLDER}/{ticks.token}", {"schema": 1, **asdict(ticks)})


def read(state: State, token: str) -> Ticks:
    none = Ticks(token)
    obj = state.read(f"{FOLDER}/{token}") if NAME.match(token) else None
    if obj is None or obj.get("schema") != 1 or obj.get("token") != token:
        return none
    doing = obj.get("doing")
    ok = (type(obj.get("completed")) is int and obj["completed"] >= 0 and isinstance(obj.get("boot"), str)
          and (obj.get("mono") is None or _number(obj["mono"]))
          and type(obj.get("assignable")) is bool and type(obj.get("unassigned")) is bool)
    if doing is not None:
        ok = (ok and isinstance(doing, dict) and set(doing) == {"kind", "item", "since", "until"}
              and all(isinstance(doing[k], str) for k in ("kind", "item")) and _number(doing["since"]) and _number(doing["until"]))
    if not ok:
        return none
    return Ticks(token, obj["completed"], obj["boot"], obj["mono"], obj["assignable"], obj["unassigned"],
                 None if doing is None else Doing(**doing))
