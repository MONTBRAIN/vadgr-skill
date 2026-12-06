"""The command of a fake effect, and a runner that stops at a named step so a test
can kill it there."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def effect(world: str, name: str, how: str) -> int:
    from tests.fake_world import World
    if how == "fail-before":
        return 1
    if how == "slow":
        Path(world).with_name("started").write_text(str(os.getpid()))
        time.sleep(1.5)
    World(Path(world)).do(name)
    return 1 if how == "fail-after" else 0


def runner(root: str, host: str, url: str, stop_at: str) -> int:
    """Perform one effect, and stand still for ever at one step."""
    from commands.machine_lock import host_platform
    from effects import runner as R
    from ledger.store import Ledger
    from tests import fake_world as W

    base = Path(root)
    ledger = Ledger(base / host, host, url)

    def at(step: str) -> None:
        if step == stop_at:
            (base / "stopped").write_text(step)
            time.sleep(600)

    run = R.Runner(base / "home", ledger, host_platform(), guard=lambda: None, authority=lambda k, f, c: None,
                   tools=W.World(base / "world"), kinds=W.KINDS, at=at)
    print(run.perform("thing", {"name": "one", "how": "do"}, "r").state, flush=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "--runner":
        sys.exit(runner(*sys.argv[2:6]))
    sys.exit(effect(*sys.argv[1:4]))
