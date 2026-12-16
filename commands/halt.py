"""/vadgr halt on a host: record the request and name the owner's command. A host
credential that could write HALT could also delete it."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.screen import ascii_only  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402


def now() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr halt")
    parser.add_argument("reason", nargs="?")
    parser.add_argument("--clear", action="store_true")
    args = parser.parse_args(argv)
    if args.clear == bool(args.reason and args.reason.strip()):
        parser.error("give a reason, or --clear")
    host, code = H.opened(args.home, mapped=True)
    if host is None:
        return code
    view = LedgerView(host.ledger.clone, ledger_branch=host.ledger.branch, control_branch=H.control_branch(args.home))
    readable = True
    try:
        view.refresh()
        halted = view.halted() is not None
    except LedgerUnreachable:
        readable, halted = False, args.clear
    if readable and halted != args.clear:
        print("already halted" if halted else "not halted")
        return H.OK
    code = host.add("halt-requested", {"set": not args.clear, "reason": args.reason or ""})
    # The reason comes from a host and the owner pastes the line into a shell:
    # only letters, digits, spaces and plain marks stay, inert in sh, PowerShell and cmd.
    quoted = "" if args.clear else "".join(c if c.isalnum() or c in " .,:_-" else " " for c in ascii_only(args.reason))
    quoted = quoted.lstrip(" -") or "no reason given"   # never read as an option, such as --clear
    print("the owner runs this from his clone of the skill, with his clone of the documents, never from a host:")
    print("  python owner/halt.py --clone DOCUMENTS_CLONE " + ("--clear" if args.clear else f'"{quoted}"'))
    return code if readable else H.UNREADABLE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
