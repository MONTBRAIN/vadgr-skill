"""/vadgr retry: ask for a re-probe of a blocked item or cell."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402

_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")


def now() -> datetime:
    return datetime.now(timezone.utc)


def _target(text: str) -> str:
    if not _NAME.match(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not the name of an item or a cell")
    return text


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr retry")
    parser.add_argument("target", type=_target)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    code = host.add("retry-requested", {"target": args.target})
    print("asked" if code == H.OK else "recorded here; the ledger cannot be reached")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
