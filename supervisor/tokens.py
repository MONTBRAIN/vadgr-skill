"""What a session is, by the tokens in its prompt. Each answer is a
reason, or None when nothing is wrong."""

from __future__ import annotations

from pathlib import Path

from supervisor.loop import holder_alive, is_current
from supervisor.sessions import MAIN_TOKEN, Entry, Sessions
from supervisor.state import State


def main_problem(home: Path, platform: str, nonce: str | None, token: str | None) -> str | None:
    if not is_current(home, nonce):
        return "this nonce is not the one of the supervisor"
    if not holder_alive(home, platform):
        return "the supervisor of this session does not live in this boot"
    if not token or State(home).read_text(MAIN_TOKEN) != token:
        return "another main session holds the role"
    return None


def effect_problem(home: Path, platform: str, nonce: str | None, token: str | None) -> str | None:
    """An effect also needs a recorded process, which could be ended."""
    why = main_problem(home, platform, nonce, token)
    if why is not None:
        return why
    if not Sessions(home, platform, nonce, None).may_act(token):
        return "the process of this session is not recorded yet"
    return None


def child(home: Path, platform: str, token: str) -> Entry | None:
    nonce = State(home).read_text("nonce")
    if not token or not nonce or not holder_alive(home, platform):
        return None
    return Sessions(home, platform, nonce, None).child(token)
