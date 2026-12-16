"""/vadgr retire: ask the conductor to retire a host that does not come back."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.gone import retired  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402

FAILED = 1


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr retire")
    parser.add_argument("host")
    parser.add_argument("reason")
    args = parser.parse_args(argv)
    reason = " ".join(args.reason.split())
    if not reason:
        parser.error("give the reason")
    host, code = H.opened(args.home, mapped=True)
    if host is None:
        return code
    view = LedgerView(host.ledger.clone, control_branch=H.control_branch(args.home))
    try:
        view.refresh()
        records, rows = view.all_records(), (view.host_map() or {"hosts": []})["hosts"]
    except LedgerUnreachable as exc:
        print(f"the ledger cannot be reached: {exc}")
        return H.UNREADABLE
    if args.host not in [h["host_id"] for h in rows]:
        print(f"the host map does not name {args.host}")
        return FAILED
    # Each word is recorded, also of a retired host: an admission may run on it now, and answers what is older.
    code = host.add("retire-request", {"host": args.host, "reason": reason})
    said = f"asked again: {args.host} is retired already" if args.host in retired(records) else f"asked: the conductor retires {args.host}"
    print(said if code == H.OK else "asked here; the ledger cannot be reached")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
