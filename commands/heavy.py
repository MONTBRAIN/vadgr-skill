"""A session holds the machine lock for one heavy cell, and the screen with it for
a visual one. One JSON answer.

    heavy.py take --cell <id> --duration <s> [--screen]
    heavy.py check | release
        each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import desktop  # noqa: E402
from commands import host as H  # noqa: E402
from commands.machine_lock import Holder, MachineLock, host_platform, read_holder  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402
from supervisor import detached, tokens  # noqa: E402
from supervisor.config import read_config  # noqa: E402
from supervisor.machine import Process  # noqa: E402
from supervisor.machine import end as end_process  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402

ANSWER_S, _POLL_S, _LOOK_S, _SESSION_S = 60.0, 0.1, 1.0, 5.0
_BUSY = 3
_CAME_BACK = "the screen went to another account and came back"
_DEAD = "the process that held the lock ended before the release"
_STALLED = "the process that held the lock did not answer the release, and was ended"


class Refused(Exception):
    pass


def key_of(token: str) -> str:
    """What names a session here. Its token is in no file and no command line of the hold:
    the supervisor can prove an end by finding no process that has the token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def record_of(key: str) -> str:
    return f"heavy/{key}"


def request_of(key: str) -> str:
    return f"heavy/{key}.release"


# -- the process that holds it -------------------------------------------------------

@dataclass(frozen=True)
class Order:
    key: str
    take: str                        # which take this is, so that no answer is of another
    cell: str
    limit_s: int
    screen: bool
    session: Process
    platform: str
    host: str


class Holding:
    """Only the holder of the lock writes the record, so no session writes over another's."""

    def __init__(self, home: Path, order: Order, *, look: Callable[[], desktop.Seen] | None = None,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic):
        self.home, self.order = Path(home), order
        self._look_at, self._sleep, self._monotonic = look or (lambda: desktop.seen(order.platform)), sleep, monotonic
        self._state = State(home)
        self._me = Process.me(order.platform)

    def _look(self) -> desktop.Seen:
        return self._look_at() if self.order.screen else desktop.Seen(None, "")

    def _say(self, state: str, why: str = "", over: bool = False) -> None:
        self._state.write(record_of(self.order.key), {
            "schema": 1, "take": self.order.take, "cell": self.order.cell, "screen": self.order.screen, "state": state,
            "why": why, "over": over, "holder": self._me.to_dict()})

    def run(self) -> int:
        if self._me is None:
            return 1                 # nobody could prove that it lives
        o = self.order
        lock = MachineLock(self.home, Holder(o.host, o.key, o.cell, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                             os.getpid()), platform=o.platform)
        if not lock.acquire(timeout_s=0):
            return _BUSY
        try:
            self._hold()
        finally:
            lock.release()
        return 0

    def _ended(self) -> bool:
        try:
            return not self.order.session.alive(self.order.platform)
        except OSError:
            return False             # not knowing is no proof

    def _hold(self) -> None:
        first = self._look()
        if first.why is not None:
            return self._say("blocked", first.why, over=True)
        self._say("held")
        start = self._monotonic()
        asked_of_session, lost = start, ""
        while True:
            self._sleep(_LOOK_S)
            # The request is read before the screen, so the last look is of after it.
            asked = self._state.read_text(request_of(self.order.key)) == self.order.take
            now, seen = self._monotonic(), self._look()
            if not lost and (seen.why is not None or seen.mark != first.mark):
                lost = seen.why or _CAME_BACK
                self._say("void", lost)
            if asked:
                return self._say("void" if lost else "free", lost, over=True)
            if now - start >= self.order.limit_s:
                return self._say("void", lost or "the hold passed its limit", over=True)
            if now - asked_of_session >= _SESSION_S:
                asked_of_session = now
                if self._ended():
                    # No session has this token again, so nobody would read the record.
                    return self._state.remove(record_of(self.order.key))


def _command(home: Path, o: Order) -> list[str]:
    return [sys.executable, "-B", str(Path(__file__).resolve()), "hold", "--home", str(home), "--key", o.key, "--take", o.take,
            "--cell", o.cell, "--limit", str(o.limit_s), "--platform", o.platform, "--host", o.host,
            "--pid", str(o.session.pid), "--started", o.session.started, "--boot", o.session.boot,
            *(["--screen"] if o.screen else [])]


# -- a session ------------------------------------------------------------------------

@dataclass(frozen=True)
class Record:
    take: str
    cell: str
    screen: bool
    state: str
    why: str
    over: bool
    holder: Process


def read(home: Path, key: str) -> Record | None:
    obj = State(home).read(record_of(key)) or {}
    holder = Process.from_dict(obj.get("holder"))
    if holder is None or not all(isinstance(obj.get(k), str) for k in ("take", "cell", "state", "why")) \
            or type(obj.get("screen")) is not bool or type(obj.get("over")) is not bool:
        return None
    return Record(*(obj[k] for k in ("take", "cell", "screen", "state", "why", "over")), holder=holder)


def _session(home: Path, platform: str, nonce: str, token: str) -> Process:
    """The process of a main session or of a closing child of this supervisor."""
    if tokens.main_problem(home, platform, nonce, token) is None:
        entry = Sessions(home, platform, nonce, None).live_main()
    else:
        entry = tokens.child(home, platform, token)
        if entry is None or entry.kind != "closing" or entry.nonce != nonce:
            raise Refused("only a main session or a closing child of this supervisor takes the machine lock")
    if entry is None or entry.process is None:
        raise Refused("the process of this session is not recorded yet")
    return entry.process


def take(home: Path, host: H.Host, platform: str, args: argparse.Namespace) -> dict:
    session, config = _session(home, platform, args.nonce, args.token), read_config(home)
    if config is None:
        raise Refused("the supervisor's configuration cannot be read")
    view = LedgerView(host.ledger.clone, control_branch=config.control_branch)
    view.refresh()
    if view.halted() is not None:
        raise Refused("HALT is in force")
    constants = view.constants()
    if not 0 < args.duration <= constants["longest_declared_duration_s"]:
        raise Refused("the duration is not one that may be declared")
    if platform == "wsl":
        return {"state": "blocked", "why": "the way of a WSL host to the lock of Windows is not built yet"}
    key = key_of(args.token)
    mine = read(home, key)
    if mine is not None and not mine.over and mine.holder.alive(platform):
        same = mine.state == "held" and (mine.cell, mine.screen) == (args.cell, args.screen)
        return {"state": "held"} if same else {"state": "busy", "by": {"cell": mine.cell}, "why": "this session holds it: release it first"}
    order = Order(key, secrets.token_hex(8), args.cell, args.duration + constants["supervisor_restart_past_declared_s"], args.screen,
                  session, platform, host.host_id)
    with detached.log_of(home, "heavy") as log:
        holder = detached.start(_command(home, order), log)
    deadline = time.monotonic() + ANSWER_S
    while time.monotonic() < deadline:
        # The end is read before the record, so a holder that wrote and ended is still heard.
        code, got = holder.poll(), read(home, key)
        if got is not None and got.take == order.take:
            if got.over:
                State(home).remove(record_of(key))
            return {"state": got.state, "why": got.why}
        if code == _BUSY:
            by = read_holder(home)
            return {"state": "busy", "by": {"cell": by.cell if by is not None else ""}}
        if code is not None:
            return {"state": "error", "why": f"the process that holds the lock ended with {code}"}
        time.sleep(_POLL_S)
    holder.kill()                    # or it could take the lock later, for a session that was told no
    return {"state": "error", "why": "the process that holds the lock gave no answer"}


def _now(home: Path, platform: str, key: str) -> tuple[Record | None, dict]:
    got = read(home, key)
    if got is None or got.state == "blocked":
        return got, {"state": "not held"}
    if not got.over and not got.holder.alive(platform):
        return got, {"state": "not held", "cell": got.cell, "why": _DEAD}
    return got, {"state": got.state, "cell": got.cell, "why": got.why}


def check(home: Path, platform: str, key: str) -> dict:
    got, answer = _now(home, platform, key)
    return {**answer, "state": "not held"} if answer["state"] == "free" else answer


def release(home: Path, platform: str, key: str) -> dict:
    state, (first, answer) = State(home), _now(home, platform, key)
    if first is None:
        return answer
    if not first.over:
        state.write_text(request_of(key), first.take)
    deadline = time.monotonic() + ANSWER_S
    stalled = False
    while first.holder.alive(platform):
        if time.monotonic() >= deadline:
            # Left alone, it would answer this request in the middle of a later cell.
            if not end_process(first.holder, platform):
                return {"state": "error", "cell": first.cell, "why": "the process that holds the lock does not end"}
            stalled = True
            break
        time.sleep(_POLL_S)
    last, answer = _now(home, platform, key)
    if stalled:
        answer = {"state": "not held", "cell": first.cell, "why": _STALLED}
    if last is not None and last.take == first.take:
        state.remove(record_of(key))
        state.remove(request_of(key))
    return answer


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="commands/heavy.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("take", "check", "release", "hold")}
    for name, p in made.items():
        p.add_argument("--home", type=Path, default=H.default_home())
        if name != "hold":
            p.add_argument("--nonce", required=True)
            p.add_argument("--token", required=True)
        if name in ("take", "hold"):
            p.add_argument("--cell", required=True)
            p.add_argument("--screen", action="store_true")
    made["take"].add_argument("--duration", required=True, type=int)
    for name in ("key", "take", "platform", "host", "started", "boot"):
        made["hold"].add_argument(f"--{name}", required=True)
    for name in ("limit", "pid"):
        made["hold"].add_argument(f"--{name}", required=True, type=int)
    args = parser.parse_args(argv)
    if args.what == "hold":
        return Holding(args.home, Order(args.key, args.take, args.cell, args.limit, args.screen,
                                        Process(args.pid, args.started, args.boot), args.platform, args.host)).run()
    host = None
    if args.what == "take":          # the others need no ledger, so a broken one keeps no lock
        host, code = H.opened(args.home)
        if host is None:
            return code
    platform, key = host_platform(), key_of(args.token)
    try:
        if host is not None:
            got = {"cell": args.cell, **take(args.home, host, platform, args)}
        else:
            got = (check if args.what == "check" else release)(args.home, platform, key)
    except (Refused, LedgerUnreachable) as exc:
        got = {"state": "refused", "why": str(exc)}
    except OSError as exc:
        got = {"state": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["state"] == ("free" if args.what == "release" else "held") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
