"""/vadgr retry: ask for a re-probe of a blocked item or cell."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.gone import retired  # noqa: E402
from commands.screen import ago, ascii_only  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402
from supervisor.blocked import blocked, next_look  # noqa: E402
from supervisor.config import read_config  # noqa: E402

WAITS = 6                        # for a hand that only the owner has
_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")


def now() -> datetime:
    return datetime.now(timezone.utc)


def _target(text: str) -> str:
    if not _NAME.match(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not the name of an item or a cell")
    return text


def _answer(view: LedgerView, target: str) -> int:
    """What the last look found, and when the next one is. A request makes none come sooner."""
    try:
        view.refresh()
    except LedgerUnreachable:
        print("the ledger cannot be read")
        return H.UNREADABLE
    records, interval = view.all_records(), view.constants()["reprobe_interval_s"]
    gone = retired(records)              # nobody can end one of those
    rows = [row for row in blocked(records) if target in (row.item, row.cell) and row.host not in gone]
    for row in rows:
        then = next_look(row, interval)
        left, looked = None if then is None else int((then - now()).total_seconds()), "at a time that cannot be read"
        if left is not None:
            looked = f"{ago(max(0, interval - left))} ago"
        print(ascii_only(f"{row.item} {row.cell}".rstrip() + (f" waits for you, {row.owner}: " if row.owner else " is blocked: ") + row.why))
        print(f"looked {looked}, next look {f'in {ago(left)}' if left is not None and 0 < left <= interval else 'now'}")
    if not rows:
        print(f"{target} is not blocked")
    return WAITS if any(row.owner for row in rows) else H.OK


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr retry")
    parser.add_argument("target", type=_target)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home, mapped=True)
    if host is None:
        return code
    code = host.add("retry-requested", {"target": args.target})
    print("asked" if code == H.OK else "recorded here; the ledger cannot be reached")
    if code != H.OK:
        return code
    config = read_config(args.home)
    return _answer(LedgerView(host.ledger.clone, control_branch=config.control_branch if config is not None else "control"), args.target)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
