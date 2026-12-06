"""What status and network share: printable text, ages, names, the HALT banner
and the treatment of a ledger that cannot be read."""

from __future__ import annotations

import argparse
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from commands.view import Halt, LedgerView
from ledger.records import Record
from ledger.store import LedgerUnreachable

WIDTH, HEIGHT = 40, 15
NAME_WIDTH = 8


def ascii_only(text: str) -> str:
    """Printable ASCII only: text from a record, a commit or the network is
    untrusted, and a terminal escape in it would act on the owner's screen."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in plain)


def fit(lines: list[str], width: int) -> list[str]:
    return [ascii_only(line)[:width] for line in lines]


def ago(age_s: int) -> str:
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if age_s >= size:
            return f"{age_s // size}{unit}"
    return f"{age_s}s"


def age_of(records: list[Record], now: datetime) -> tuple[int | None, bool]:
    """The age of the latest record, and whether it could be read: no record
    at all is readable and has no age."""
    if not records:
        return None, True
    try:
        then = datetime.strptime(records[-1].at or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None, False
    # A host clock ahead of the reader's is not a negative age.
    return max(0, int((now - then).total_seconds())), True


def age_text(ages: list[tuple[int | None, bool]]) -> str:
    """The newest of several ages."""
    known = [age for age, _ in ages if age is not None]
    if known:
        return ago(min(known))
    return "-" if all(readable for _, readable in ages) else "?"


def short(host_id: str) -> str:
    return host_id.removeprefix("vadgr-")


def halt_lines(halt: Halt | None) -> list[str]:
    return [f"HALT by {halt.who}: {halt.why}"] if halt is not None else []


def cut(lines: list[str], room: int, noun: str) -> list[str]:
    """As many lines as fit, the last one saying how many do not."""
    if len(lines) <= room:
        return lines
    return lines[:room - 1] + [f"+{len(lines) - (room - 1)} {noun}"]


def run_command(prog: str, argv: list[str], show: Callable[[LedgerView, int], tuple[list[str], bool]]) -> int:
    """`show` returns the lines that fit a height, and whether a valid host map
    was there."""
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("--clone", required=True, type=Path)
    parser.add_argument("--ledger-branch", default="ledger")
    parser.add_argument("--control-branch", default="control")
    args = parser.parse_args(argv)
    view = LedgerView(args.clone, ledger_branch=args.ledger_branch, control_branch=args.control_branch)
    label, height = [], HEIGHT
    try:
        view.refresh()
    except LedgerUnreachable as exc:
        # Not on the screen: a git message does not fit a phone.
        print(ascii_only(str(exc)), file=sys.stderr)
        at = view.fetched_at()
        if at is None:
            print("LEDGER UNREADABLE, never fetched")
            return 7
        label = [f"LEDGER UNREADABLE, state from {ago(max(0, int((view.now() - at).total_seconds())))} ago"]
        height -= 1
    lines, has_map = show(view, height)
    print("\n".join(label + lines))
    if label:
        return 7
    return 0 if has_map else 1
