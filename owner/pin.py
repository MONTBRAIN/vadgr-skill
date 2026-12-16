"""The owner's skill pin, from the owner's own device: the commit that every host runs,
or that some hosts run first.

    python owner/pin.py --clone DOCUMENTS_CLONE <commit>
    python owner/pin.py --clone DOCUMENTS_CLONE <commit> --host <host id>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ledger.control import validate_pin  # noqa: E402
from commands.host import owners  # noqa: E402
from owner.control import DONE, REFUSED, Control  # noqa: E402

PIN = "skill-pin"


def _commit(text: str) -> str:
    if not re.match(r"\A[0-9a-f]{40}\Z", text):
        raise argparse.ArgumentTypeError("give the whole commit, 40 characters")
    return text


def _json(text: str | None):
    try:
        return json.loads(text or "")
    except (ValueError, RecursionError):
        return None


def main(argv: list[str]) -> int:
    owners("owner/pin.py")
    parser = argparse.ArgumentParser(prog="owner/pin.py")
    parser.add_argument("commit", type=_commit)
    parser.add_argument("--host")
    parser.add_argument("--clone", type=Path, required=True)      # his clone of the documents
    parser.add_argument("--control-branch", default="control")
    args = parser.parse_args(argv)
    control = Control(args.clone, args.control_branch)
    code = control.open()
    if code != DONE:
        return code
    text = control.read(PIN)
    now = _json(text)
    if args.host is None:
        new = {"schema": 1, "every": args.commit, "hosts": {}}
    else:
        named = [h.get("host_id") for h in (_json(control.read("hosts.json")) or {}).get("hosts", [])]
        if args.host not in named:
            print(f"the host map does not name {args.host}", file=sys.stderr)
            return REFUSED
        if text is not None and validate_pin(now):
            print("the pin that is there cannot be read: pin every host first", file=sys.stderr)
            return REFUSED
        now = now or {"every": None, "hosts": {}}
        new = {"schema": 1, "every": now["every"], "hosts": {**now["hosts"], args.host: args.commit}}
    if new == now:
        print("already pinned")
        return DONE
    code = control.write(PIN, json.dumps(new, indent=2) + "\n", f"skill-pin: {args.host or 'every host'} at {args.commit[:12]}")
    if code == DONE:
        print("pinned")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
