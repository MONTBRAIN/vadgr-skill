"""The agent's sessions on a host show no connector of the account they are logged in with."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from ledger.control import write_durably

_OFF = "disableClaudeAiConnectors"
_FILE = "~/.claude/settings.json"


def _held(user_home: Path) -> tuple[Path | None, dict | None, int]:
    """The file, what it holds (None when that cannot be read) and its mode."""
    path = None
    try:
        path = (user_home / ".claude" / "settings.json").resolve()      # a link stays a link
        if not path.exists():
            return path, {}, 0o600
        held = json.loads(path.read_text(encoding="utf-8-sig"))
        return path, held if isinstance(held, dict) else None, stat.S_IMODE(path.stat().st_mode)
    except (OSError, ValueError, RuntimeError):
        return path, None, 0o600


def _why(held: dict | None) -> str | None:
    if held is None:
        return f"{_FILE} cannot be read, so the agent's connectors stay on"
    return None if held.get(_OFF) is True else f"{_FILE} leaves the agent's connectors on"


def problem(user_home: Path) -> str | None:
    """Why they are not off."""
    return _why(_held(user_home)[1])


def turn_off(user_home: Path) -> str | None:
    """Writes the agent tool's own setting in the user settings of this account, where it holds for
    every session that the account starts. A reason, or None when the setting is there."""
    path, held, mode = _held(user_home)
    if held is None or held.get(_OFF) is True:
        return _why(held)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_durably(path, json.dumps({**held, _OFF: True}, indent=2) + "\n", mode=mode)
    except OSError:
        return f"{_FILE} cannot be written, so the agent's connectors stay on"
    return None
