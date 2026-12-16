"""The owner's halt, from the owner's own device.

    python owner/halt.py --clone DOCUMENTS_CLONE "<reason>"
    python owner/halt.py --clone DOCUMENTS_CLONE --clear
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.host import owners  # noqa: E402
from owner.control import DONE, Control  # noqa: E402


def main(argv: list[str]) -> int:
    owners("owner/halt.py")
    parser = argparse.ArgumentParser(prog="owner/halt.py")
    parser.add_argument("reason", nargs="?")
    parser.add_argument("--clear", action="store_true")
    parser.add_argument("--clone", type=Path, required=True)      # his clone of the documents
    parser.add_argument("--control-branch", default="control")
    args = parser.parse_args(argv)
    reason = " ".join((args.reason or "").split())
    if args.clear == bool(reason):
        parser.error("give a reason, or --clear")
    control = Control(args.clone, args.control_branch)
    code = control.open()
    if code != DONE:
        return code
    halted = control.read("HALT") is not None
    if halted != args.clear:
        print("already halted" if halted else "not halted")
        return DONE
    code = control.write("HALT", None if args.clear else "", reason or "clear HALT")
    if code == DONE:
        print("cleared" if args.clear else "halted")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
