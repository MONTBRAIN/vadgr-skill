"""The models that answered in a session, from its own transcript. A session can leave the model
that it was started on, so neither its command line nor its status line proves one."""

from __future__ import annotations

import json
from pathlib import Path

from supervisor.meter import FOLDER, SESSION
from supervisor.state import State

_BY_THE_TOOL = "<synthetic>"         # a row that the agent tool wrote itself, as after an error


def _model(row: dict) -> str | None:
    """None for a row that is no answer. One that names no model is an error."""
    if row["type"] != "assistant":
        return None
    name = row["message"]["model"]
    if not isinstance(name, str):
        raise ValueError("an answer names no model")
    return name


def models(home: Path, session: str) -> list[str] | None:
    """Each model once, or None when the transcript cannot be read. It is read line by line, since
    one of a long session is hundreds of megabytes."""
    if not SESSION.match(session):
        return None
    path = (State(home).read(f"{FOLDER}/{session}") or {}).get("transcript")
    if not isinstance(path, str) or Path(path).name != f"{session}.jsonl":
        return None
    found = set()
    try:
        with open(path, "rb") as lines:
            for line in lines:
                try:
                    row = json.loads(line.decode("utf-8"))
                except ValueError:
                    if line.endswith(b"\n"):
                        raise
                    continue            # the end of the session cut this last one
                found.add(_model(row))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    return sorted(found - {None, _BY_THE_TOOL})
