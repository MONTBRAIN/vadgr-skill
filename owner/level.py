"""The owner's ceiling, freeze and mode, from the owner's own device.

    python owner/level.py --clone DOCUMENTS_CLONE ceiling L<0 to 4>
    python owner/level.py --clone DOCUMENTS_CLONE freeze
    python owner/level.py --clone DOCUMENTS_CLONE unfreeze
    python owner/level.py --clone DOCUMENTS_CLONE mode A|B|schedule

Each changes one value of what the record says now, and the same value again writes
nothing. A record that cannot be read says L0 and frozen, or mode A, so a ceiling
written over it stays frozen until he unfreezes it.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.host import owners  # noqa: E402
from commands.level import request  # noqa: E402
from ledger.control import CEILING, MODE, ceiling_of, mode_of  # noqa: E402
from owner.control import DONE, Control  # noqa: E402


def now() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: list[str]) -> int:
    owners("owner/level.py")
    parser = argparse.ArgumentParser(prog="owner/level.py")
    parser.add_argument("words", nargs="+")
    parser.add_argument("--clone", type=Path, required=True)      # his clone of the documents
    parser.add_argument("--control-branch", default="control")
    args = parser.parse_args(argv)
    what, _, value = request(args.words, parser).partition(" ")
    control = Control(args.clone, args.control_branch)
    code = control.open()
    if code != DONE:
        return code
    if what == "mode":
        mode = mode_of(control.read(MODE))
        if mode.mode == value and not mode.why:
            print(f"already mode {value}")
            return DONE
        since = now().strftime("%Y-%m-%dT%H:%M:%SZ")
        name, record, why = MODE, {"schema": 1, "mode": value, "since": since}, f"mode: {value}"
    else:
        ceiling = ceiling_of(control.read(CEILING))
        level = value if what == "ceiling" else ceiling.level
        frozen = {"freeze": True, "unfreeze": False}.get(what, ceiling.frozen)
        if (level, frozen) == (ceiling.level, ceiling.frozen) and not ceiling.why:
            print(f"already ceiling {level}, " + ("frozen" if frozen else "not frozen"))
            return DONE
        name, record = CEILING, {"schema": 1, "ceiling": level, "frozen": frozen}
        why = f"ceiling: {level}" if what == "ceiling" else what
    code = control.write(name, json.dumps(record, indent=2) + "\n", why)
    if code == DONE:
        print(f"written: {json.dumps(record)}")
        if name == CEILING and record["frozen"] and what == "ceiling":
            print("it is frozen: unfreeze lifts it")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
