"""The hook at the end of a turn: a main session goes on until its exit record is there,
and a child until its findings are. It refuses three times for one tick and no more, so
that a script that cannot run burns nothing; the supervisor then ends the idle session
. Whatever it cannot read lets the turn end.

    Claude Code gives the event on standard input; exit 2 refuses, with the reason on
    standard error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.machine_lock import host_platform  # noqa: E402
from supervisor import children, exits, ticks  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import child, main_problem  # noqa: E402

FOLDER, MOST = "turn-ends", 3
_SKILL = Path(__file__).resolve().parents[1]


def _may_refuse(state: State, token: str, tick: int) -> bool:
    """Counted before it is used, for the tick that the session is in."""
    name = f"{FOLDER}/{token}"
    there = state.read(name) if state.path(name).exists() else {"tick": tick, "count": 0}
    if there is None or type(there.get("count")) is not int or type(there.get("tick")) is not int:
        return False
    count = there["count"] if there["tick"] == tick else 0
    state.write(name, {"schema": 1, "tick": tick, "count": count + 1})
    return count < MOST


def _entry(home: Path, session: object) -> Entry | None:
    nonce = State(home).read_text("nonce") or ""
    found = Sessions(home, host_platform(), nonce, None)
    return next((e for e in [*found.mains(), *found.every_child()]
                 if isinstance(session, str) and session and e.session_id == session and not e.over), None)


def refusal(home: Path, event: dict) -> str | None:
    home, state, platform = Path(home), State(home), host_platform()
    entry = _entry(home, event.get("session_id"))
    if entry is None:
        return None
    if entry.role == "child":
        if child(home, platform, entry.token) is None or state.path(f"{children.FINDINGS}/{entry.token}").exists():
            return None
        if not _may_refuse(state, entry.token, 0):
            return None
        return f'give your findings first: "{_SKILL / "supervisor" / "ask.py"}" findings {entry.token} --file <file>'
    if main_problem(home, platform, entry.nonce, entry.token) is not None or exits.read(state, entry.token) is not None:
        return None
    if not _may_refuse(state, entry.token, ticks.read(state, entry.token).completed):
        return None
    return (f'the loop goes on until a script says leave, end or exit: "{_SKILL / "supervisor" / "tick.py"}" begin '
            f"--nonce {entry.nonce} --token {entry.token}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/turn.py")
    parser.add_argument("--home", required=True, type=Path)
    home = parser.parse_args(argv).home
    try:
        event = json.loads(sys.stdin.read())
        why = refusal(home, event) if isinstance(event, dict) else None
    except (ValueError, OSError, RecursionError):
        return 0
    if why is None:
        return 0
    print(why, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
