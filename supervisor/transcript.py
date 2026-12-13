"""The models that answered in a session, from its own transcript. A session can leave the model
that it was started on, so neither its command line nor its status line proves one."""

from __future__ import annotations

import json
from pathlib import Path

from supervisor.meter import FOLDER, SESSION
from supervisor.state import State

_BY_THE_TOOL = "<synthetic>"         # a row that the agent tool wrote itself, as after an error


def _model(line: str) -> str | None:
    """None for a row that is no answer. One that names no model is an error."""
    row = json.loads(line)
    if row["type"] != "assistant":
        return None
    name = row["message"]["model"]
    if not isinstance(name, str):
        raise ValueError("an answer names no model")
    return name


def models(home: Path, session: str) -> list[str] | None:
    """Each model once, or None when the transcript cannot be read."""
    if not SESSION.match(session):
        return None
    path = (State(home).read(f"{FOLDER}/{session}") or {}).get("transcript")
    if not isinstance(path, str) or Path(path).name != f"{session}.jsonl":
        return None
    found = set()
    try:
        lines = Path(path).read_bytes().decode("utf-8").rstrip("\n").split("\n")
        for line in lines[:-1]:
            found.add(_model(line))
        try:
            json.loads(lines[-1])
        except ValueError:
            pass                        # the end of the session cut it
        else:
            found.add(_model(lines[-1]))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    return sorted(found - {None, _BY_THE_TOOL})
