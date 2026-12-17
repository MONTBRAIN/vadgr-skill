"""One session drives the phone at a time, on the machine that has it. The
forced command of the account that other machines log in as. One JSON answer.

    arbiter.py take|release|adb --host <h> --session <s> --nonce <n> [--cell <c>] [-- <adb arguments>]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.machine_lock import close_handle, host_platform, open_exclusive  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.state import State  # noqa: E402

HOLD, WATCHED = "phone-hold", "phone-watched"
_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_VERBS = {"devices", "install", "uninstall", "shell", "exec-out", "pull", "push", "reverse", "forward", "logcat", "get-state"}
_POWER = re.compile(r"\breboot\b|\bsvc\s+power\b|\bpowerctl\b|\bshutdown\b|\b5037\b")
_FILES = {"pull", "push", "install"}
_PORT = re.compile(r"\Atcp:([1-9][0-9]{0,4})\Z")
_PORT_WORDS = {"--list", "--remove", "--remove-all", "--no-rebind"}
_ADB_S, _DEVICES_S = 1800, 30


def device(run) -> tuple[str | None, str]:
    """The serial of the one authorised device, or why there is none. `adb devices` starts the
    bridge machine's server when none runs, on its loopback."""
    call = run(["adb", "devices"], _DEVICES_S)
    if call.code is None:
        return None, f"adb cannot be run: {call.why}"
    if call.code != 0:
        return None, f"the ADB server did not answer: {call.why}"
    rows = [line.split("\t") for line in call.out.splitlines()[1:] if "\t" in line]
    if len(rows) != 1:
        return None, "no phone is attached" if not rows else "more than one device is attached"
    return (rows[0][0], "") if rows[0][1] == "device" else (None, f"the phone is {rows[0][1]}")


def _ports(rest: list[str]) -> bool:
    """Plain decimal ports of a forward or a reverse, so the server's 5037 has no other spelling, as 05037 or
    0x13ad; _POWER refuses the plain one."""
    for word in rest[1:]:
        found = _PORT.match(word)
        if word not in _PORT_WORDS and (found is None or int(found[1]) > 65535):
            return False
    return True


class Arbiter:
    def __init__(self, home: Path, *, boot: Callable[[], str | None] | None = None, monotonic: Callable[[], float] = time.monotonic,
                 stale_s: float = 1200, run=None):
        self._home, self._state, self._platform = Path(home), State(home), host_platform()
        self._boot = boot or (lambda: machine.boot_id(self._platform))
        self._monotonic, self.stale_s, self._run = monotonic, stale_s, run or run_tool

    def holder(self) -> dict | None:
        """None when it is free. One that cannot be read holds it."""
        if not self._state.path(HOLD).exists():
            return None
        return self._state.read(HOLD) or {"host": "", "session": "", "nonce": "", "cell": "", "boot": ""}

    def _alone(self, act: Callable[[], dict]) -> dict:
        folder = self._home / "phone"
        folder.mkdir(parents=True, exist_ok=True)
        handle = open_exclusive(folder / "lock", self._platform, shared=True)
        if handle is None:
            return {"state": "busy", "by": self._named(self.holder())}
        try:
            return act()
        finally:
            close_handle(handle, self._platform)

    @staticmethod
    def _named(held: dict | None) -> dict:
        """Who holds it, as the record names it: never the session, its nonce or the boot."""
        return {"host": (held or {}).get("host"), "cell": (held or {}).get("cell")}

    @staticmethod
    def _same(held: dict, host: str, session: str, nonce: str) -> bool:
        return (held.get("host"), held.get("session"), held.get("nonce")) == (host, session, nonce)

    def take(self, host: str, session: str, nonce: str, cell: str) -> dict:
        if not all(_NAME.match(x) for x in (host, session, nonce, cell)):
            return {"state": "refused", "why": "a name is not plain"}

        def act() -> dict:
            held = self.holder()
            if held is not None and not self._same(held, host, session, nonce):
                return {"state": "busy", "by": self._named(held)}
            self._state.write(HOLD, {"schema": 1, "host": host, "session": session, "nonce": nonce, "cell": cell, "boot": self._boot()})
            return {"state": "held"}
        return self._alone(act)

    def release(self, host: str, session: str, nonce: str) -> dict:
        def act() -> dict:
            held = self.holder()
            if held is not None and not self._same(held, host, session, nonce):
                return {"state": "not yours", "by": self._named(held)}
            self._free()
            return {"state": "free"}
        return self._alone(act)

    def _free(self) -> None:
        self._state.remove(HOLD)
        self._state.remove(WATCHED)

    def adb(self, host: str, session: str, nonce: str, args: list[str]) -> dict:
        held = self.holder()
        if held is None or not self._same(held, host, session, nonce):
            return {"state": "not held", "why": "this session does not hold the phone"}
        rest = args[2:] if args[:1] == ["-s"] and len(args) > 2 and _NAME.match(args[1].replace(":", ".")) else args
        if not rest or rest[0] not in _VERBS or _POWER.search(re.sub(r"[\"'\\]", "", " ".join(rest))):
            return {"state": "refused", "why": "that is not for the holder of the phone"}
        if rest[0] in _FILES and not self._own_files(rest):
            return {"state": "refused", "why": "a file of the holder is in the phone folder alone"}
        if rest[0] in ("forward", "reverse") and not _ports(rest):
            return {"state": "refused", "why": "a forward or a reverse is of plain ports, and never the server's"}
        if rest[0] != "devices":
            serial, why = device(self._run)
            if serial is None:
                return {"state": "refused", "why": why}
            if args[:2] != ["-s", serial]:
                return {"state": "refused", "why": "a command names the one phone of the bridge with -s"}
        call = self._run(["adb", *args], _ADB_S)
        return {"state": "ran", "code": call.code, "out": call.out, "why": call.why}

    def _own_files(self, rest: list[str]) -> bool:
        """The files on this machine that a verb reads or writes: every word of install, all but the
        last of push, and the last of pull, which must be named. Each is in <home>/artifacts/phone."""
        if "--" in rest or (rest[0] == "install" and rest[-1].startswith("-")):
            return False                 # adb reads every word after "--", and the last of install, as a path
        words = [w for w in rest[1:] if not w.startswith("-")]
        local = words if rest[0] == "install" else words[:-1] if rest[0] == "push" else words[-1:] if len(words) >= 2 else []
        folder = (self._home / "artifacts" / "phone").resolve()
        return bool(local) and all(Path(w).resolve().is_relative_to(folder) for w in local)

    def sweep(self, beats: dict) -> str | None:
        """Why it released the hold, judged and freed under the lock; None when it did not."""
        if self.holder() is None:
            return None

        def act() -> dict:
            held = self.holder()
            why = None if held is None else self._left(held, beats.get(held.get("host")))
            if why is not None:
                self._free()
            return {"state": "swept", "why": why}
        got = self._alone(act)
        return got.get("why") if got["state"] == "swept" else None

    def _left(self, held: dict, beat) -> str | None:
        now, boot = self._monotonic(), self._boot()
        if boot is not None and held.get("boot") != boot:
            return "the hold is of an earlier boot of the bridge"
        if beat is not None and beat.nonce and beat.nonce != held.get("nonce"):
            return "its host has another supervisor"
        oid = beat.oid if beat is not None else ""
        was = self._state.read(WATCHED) or {}
        if was.get("oid") != oid or type(was.get("since")) not in (int, float) or was.get("boot") != boot:
            self._state.write(WATCHED, {"schema": 1, "oid": oid, "since": now, "boot": boot})
            return None
        return "the beat of its host is stale" if now - was["since"] > self.stale_s else None


def parser(home: bool) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="phone/arbiter.py", allow_abbrev=False)
    p.add_argument("what", choices=("take", "release", "adb"))
    if home:
        p.add_argument("--home", type=Path, default=None)
    for name in ("host", "session", "nonce"):
        p.add_argument(f"--{name}", required=True)
    p.add_argument("--cell", default="")
    p.add_argument("rest", nargs="*")
    return p


def main(argv: list[str]) -> int:
    # As a forced command, the command line names the home and nothing else, and what the other
    # machine asked for is in the environment, where it can name no home.
    asked = os.environ.get("SSH_ORIGINAL_COMMAND")
    if asked is not None:
        forced = argparse.ArgumentParser(prog="phone/arbiter.py", allow_abbrev=False)
        forced.add_argument("--home", type=Path, default=None)
        home, args = forced.parse_args(argv).home, parser(False).parse_args(shlex.split(asked))
    else:
        args = parser(True).parse_args(argv)
        home = args.home
    who = {"host": args.host, "session": args.session, "nonce": args.nonce}
    from commands.host import default_home
    arbiter = Arbiter(home or default_home())
    got = arbiter.take(**who, cell=args.cell) if args.what == "take" else \
        arbiter.release(**who) if args.what == "release" else arbiter.adb(**who, args=args.rest)
    print(json.dumps(got))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
