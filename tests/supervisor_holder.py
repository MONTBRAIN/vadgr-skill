"""Run as a separate process by the supervisor tests and the live run."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from supervisor.loop import Supervisor  # noqa: E402
from supervisor.state import State  # noqa: E402


def main(argv: list[str]) -> int:
    mode, home, platform = argv[:3]
    if mode == "write":
        # Rewrite one file for ever, so a kill lands inside a write.
        state, n = State(Path(home)), 0
        print("writing", flush=True)
        while True:
            n += 1
            state.write("big", {"n": n, "fill": "x" * 200000, "end": n})
    supervisor = Supervisor(Path(home), platform)
    started = supervisor.start()
    print(json.dumps({"started": started, "nonce": supervisor.nonce,
                      "pid": supervisor.process.pid if started else None}), flush=True)
    if mode == "try" or not started:
        if started:
            supervisor.close()
        return 0 if started else 1
    sys.stdin.readline()
    supervisor.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
