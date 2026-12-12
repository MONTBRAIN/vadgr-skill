"""The agent's sessions on a host show no connector of the account they are logged in with."""

from __future__ import annotations

import json
from pathlib import Path

from ledger.control import write_durably

_OFF = "disableClaudeAiConnectors"


def turn_off(user_home: Path) -> str | None:
    """Writes the agent tool's own setting in the user settings of this account, where it holds for
    every session that the account starts. A reason, or None when the setting is there."""
    path = user_home / ".claude" / "settings.json"
    try:
        held = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    except (OSError, ValueError, RecursionError):
        held = None
    if not isinstance(held, dict):
        return "the agent's user settings cannot be read, so its connectors stay on"
    if held.get(_OFF) is True:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_durably(path, json.dumps({**held, _OFF: True}, indent=2) + "\n")
    except OSError:
        return "the agent's user settings cannot be written, so its connectors stay on"
    return None
