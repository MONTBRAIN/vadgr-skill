"""/vadgr stop: stop this host and leave the others running."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from supervisor.preflight import held_stop  # noqa: E402

_UNITS = {"m": 60, "h": 3600, "d": 86400}
_LONGEST_S = 366 * 86400


def now() -> datetime:
    return datetime.now(timezone.utc)


def _duration(text: str) -> int:
    found = re.match(r"^([0-9]+)([mhd])$", text)
    seconds = int(found.group(1)) * _UNITS[found.group(2)] if found else 0
    if not 0 < seconds <= _LONGEST_S:
        raise argparse.ArgumentTypeError(f"{text!r} is not a duration such as 30m, 2h or 3d")
    return seconds


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr stop")
    parser.add_argument("--until", type=_duration)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home, mapped=True)
    if host is None:
        return code
    until = None if args.until is None else (now() + timedelta(seconds=args.until)).strftime("%Y-%m-%dT%H:%M:%SZ")
    held = held_stop(host.ledger.records(host.host_id), "owner", now())
    if held is not None and held.get("until") == until:
        print("already stopped")
        return H.OK
    code = host.add("stop", {"stop": "owner", "state": "set", "until": until, "reason": "stopped by the owner"})
    print("stopped" if code == H.OK else "stopped here; the ledger cannot be reached")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
