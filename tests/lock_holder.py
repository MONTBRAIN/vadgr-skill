"""Run as a separate process by the machine lock tests and the live run: take
the lock, say so, and hold it until told to stop or killed."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.machine_lock import Holder, MachineLock  # noqa: E402


def main(argv: list[str]) -> int:
    home, platform, name, mode = argv[:4]
    holder = Holder(host_id=name, session="s", cell="c", started_at="2026-11-30T00:00:00Z", pid=os.getpid())
    lock = MachineLock(Path(home), holder, platform=platform, poll_s=0.02)
    if mode == "count":
        # Two racing processes raise one unprotected counter; a lost update
        # proves that both held the lock at once.
        counter = Path(home) / "counter"
        for _ in range(int(argv[4])):
            with lock:
                value = int(counter.read_text())
                time.sleep(0.002)
                counter.write_text(str(value + 1))
        print("done", flush=True)
        return 0
    lock.acquire()
    child = None
    if mode == "child":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=False)
    print("held", child.pid if child else 0, flush=True)
    sys.stdin.readline()
    lock.release()
    print("released", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
