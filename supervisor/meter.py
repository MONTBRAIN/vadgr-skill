"""The status line of the sessions: it keeps the cost that the agent itself reports, and where
its transcript is, at every message. It never fails a status line, so it prints something and
exits 0 whatever it reads.

    Claude Code gives the session's state on standard input.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from supervisor.state import State  # noqa: E402

FOLDER = "cost"
SESSION = re.compile(r"\A[0-9a-f-]{36}\Z")


def is_usd(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/meter.py")
    parser.add_argument("--home", required=True, type=Path)
    home = parser.parse_args(argv).home
    try:
        obj = json.loads(sys.stdin.read())
        session, usd = obj["session_id"], obj["cost"]["total_cost_usd"]
        if not SESSION.match(session) or not is_usd(usd):
            raise ValueError
        at = obj.get("transcript_path")
        State(home).write(f"{FOLDER}/{session}", {"schema": 1, "session": session, "usd": usd,
                                                  "transcript": at if isinstance(at, str) else ""})
        print(f"vadgr ${usd:.2f}")
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        print("vadgr")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
