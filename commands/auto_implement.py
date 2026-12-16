"""/vadgr auto-implement: the owner's start. It clears this host's own
stop, and never enables a host."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.gone import ENABLED_FILE, OFF_MAP, out_here  # noqa: E402
from commands.launch import supervise  # noqa: E402
from commands.resume import finish  # noqa: E402
from supervisor.preflight import NOT_ENABLED, held_stop  # noqa: E402


def main(argv: list[str]) -> int:
    args = H.parser("/vadgr auto-implement").parse_args(argv)
    host = H.load(args.home)
    if host is None:
        print("this machine carries no host")
        return H.NO_HOST
    out = out_here(host.ledger, H.control_branch(args.home)) if host.ledger is not None else None
    if out == OFF_MAP:
        print(out)
        return H.NO_HOST
    if out is not None or not (args.home / ENABLED_FILE).exists():
        print(out or "this host is not enabled: run /vadgr setup --readmit")
        return NOT_ENABLED
    if host.ledger is not None and held_stop(host.ledger.records(host.host_id), "owner",
                                             datetime.now(timezone.utc)) is not None:
        host.add("stop", {"stop": "owner", "state": "cleared", "until": None, "reason": ""})
    return finish(args.home, host.host_id, supervise(args.home))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
