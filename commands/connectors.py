"""The agent's sessions on a host show no connector of the account they are logged in with."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from ledger.control import write_durably

_OFF = "disableClaudeAiConnectors"
_FILE = "~/.claude/settings.json"


def turn_off(user_home: Path) -> str | None:
    """Writes the agent tool's own setting in the user settings of this account, where it holds for
    every session that the account starts. A reason, or None when the setting is there."""
    held, mode = None, 0o600
    try:
        path = (user_home / ".claude" / "settings.json").resolve()      # a link stays a link
        if path.exists():
            held, mode = json.loads(path.read_text(encoding="utf-8-sig")), stat.S_IMODE(path.stat().st_mode)
        else:
            held = {}
    except (OSError, ValueError, RuntimeError):
        pass
    if not isinstance(held, dict):
        return f"{_FILE} cannot be read, so the agent's connectors stay on"
    if held.get(_OFF) is True:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_durably(path, json.dumps({**held, _OFF: True}, indent=2) + "\n", mode=mode)
    except OSError:
        return f"{_FILE} cannot be written, so the agent's connectors stay on"
    return None
