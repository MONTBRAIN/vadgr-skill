"""Run as a separate process by the concurrency tests: join the ledger,
then append and push records, so two real processes race on one remote."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger, PushOutcome  # noqa: E402


def main(argv: list[str]) -> int:
    mode, clone, host, url = argv[:4]
    led = Ledger(Path(clone), host, url)
    if mode == "create":
        outcome = led.create_or_join(Lease(holder=host, fencing_number=1, sequence=0, duration_s=900))
        print(outcome)
        return 0
    count = int(argv[4])
    led.create_or_join(None)
    for n in range(count):
        led.append("event", {"n": n})
        while led.push() is not PushOutcome.PUSHED:
            pass
    print("done", led.pending())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
