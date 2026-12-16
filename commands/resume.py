"""/vadgr resume: the machine's start. It clears nothing, and it exits by
the host's state."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.launch import supervise  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import Probe  # noqa: E402
from commands.screen import ascii_only  # noqa: E402
from supervisor import facts, tokens  # noqa: E402
from supervisor.loop import is_current  # noqa: E402
from supervisor.preflight import check  # noqa: E402
from supervisor.config import read_config  # noqa: E402


def state_of(home: Path, host_id: str) -> tuple[int, str]:
    """The exit code, and what to say. What only the supervisor waits for has no
    code of its own."""
    config = read_config(home)
    if config is None:
        return H.UNREADABLE, "the supervisor's configuration cannot be read: run setup"
    ready = Probe("pass", "")
    verdict = check(facts.inputs(home, host_id, config.control_branch, model=lambda: ready, agent=lambda: ready))
    until = "" if verdict.until is None else f", until {verdict.until:%Y-%m-%d %H:%M}Z"
    return max(verdict.code, 0), verdict.reason + until


def finish(home: Path, host_id: str, said: str | None) -> int:
    if said is None:
        print("the supervisor did not start: see logs/supervisor.log")
        return 1
    print(said)
    code, reason = state_of(home, host_id)
    if reason:
        print(ascii_only(reason))
    return code


def _child(home: Path, token: str) -> int:
    entry = tokens.child(home, host_platform(), token)
    if entry is None:
        print("this is no child session of the supervisor")
        return 1
    print(json.dumps({"kind": entry.kind, "item": entry.item, "duration_s": entry.duration_s, "brief": entry.brief,
                      "nonce": entry.nonce}))
    return 0


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr resume", session=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--supervised", nargs=2, metavar=("NONCE", "TOKEN"))
    group.add_argument("--child", metavar="TOKEN")
    args = parser.parse_args(argv)
    host = H.load(args.home)
    if host is None:
        print("this machine carries no host")
        return H.NO_HOST
    if args.child is not None:
        return _child(args.home, args.child)
    if args.supervised is not None and is_current(args.home, args.supervised[0]):
        why = tokens.main_problem(args.home, host_platform(), *args.supervised)
        print("main session" if why is None else why)
        return 0 if why is None else 1
    return finish(args.home, host.host_id, supervise(args.home))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
