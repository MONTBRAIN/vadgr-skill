"""The fixed launcher. The revival unit runs it on its cadence; it does no work, it only
ensures that a supervisor of a pair that can run is there. It runs from
a copy of its own, which no pin change replaces.

    python <VADGR_HOME>/revival/app/revival/launcher.py --home <VADGR_HOME>
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.host import load  # noqa: E402
from commands.launch import ALREADY, STARTED, supervise  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.control import DEFAULT_CONSTANTS  # noqa: E402
from supervisor import exits, ticks  # noqa: E402
from supervisor.alive import hung  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.machine import Process, boot_id, end, holders, started  # noqa: E402
from supervisor.pairs import PairStore, Pairs, SkillClone  # noqa: E402
from supervisor.canary import Flag  # noqa: E402
from supervisor.config import read_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from supervisor.agent_cli import AgentCli  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from supervisor.starts import PROVEN, judge  # noqa: E402
from supervisor.state import RevivalState, State  # noqa: E402

ATTEMPTS, MARKER = "attempts", "marker"
# The hung holder limit with no duration declared.
_REPAIR_S = 3.5 * 3600
_EMPTY = {"schema": 1, "pair": None, "count": 0, "counted": [], "free": None, "held": None, "ready": None, "repair": None, "ticks": {}}


def read_attempts(home: Path) -> dict:
    """What cannot be read counts from nothing: a host is never left down for that."""
    obj = RevivalState(home).read(ATTEMPTS)
    return obj if obj is not None and obj.get("schema") == 1 and set(obj) == set(_EMPTY) else dict(_EMPTY)


def read_marker(home: Path) -> dict | None:
    return RevivalState(home).read(MARKER)


def mark(home: Path, kind: str, text: str) -> None:
    there = read_marker(home) or {}
    if (there.get("kind"), there.get("text")) != (kind, text):
        RevivalState(home).write(MARKER, {"schema": 1, "kind": kind, "text": text, "recorded": False,
                                          "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})


def marker_chore(home: Path, record: Callable[[str, dict], None], escalate: Callable[[str, str], None]):
    """A chore of the supervisor: it records the marker, raises it, and removes it."""
    state = RevivalState(home)

    def chore() -> str | None:
        there = read_marker(home)
        if there is None:
            return None
        if not there.get("recorded"):
            record("launcher", {"kind": there.get("kind"), "text": there.get("text"), "at": there.get("at")})
            state.write(MARKER, {**there, "recorded": True})
        escalate(f"launcher-{there.get('kind')}", str(there.get("text")))
        state.remove(MARKER)
        return None
    return chore


def strays(home: Path, platform: str) -> list[Process]:
    """Supervisor processes of this home, by their command lines: for a lock whose
    holder never wrote its name."""
    boot = boot_id(platform)
    mine, here = holders("process.py", platform), holders(str(home), platform)
    if boot is None or mine is None or here is None:
        return []
    return [Process(pid, at, boot) for pid in sorted(set(mine) & set(here)) if pid != os.getpid()
            for at in [started(pid, platform)] if at is not None]


def _session_log(entry: Entry) -> str:
    try:
        return AgentCli(run_tool).log(entry.id) if entry.id else ""
    except Exception:
        return ""                        # unread is no proof of a limit: the start counts


class Launcher:
    def __init__(self, home: Path, platform: str, *, start: Callable[[Path], str | None], constants: dict,
                 monotonic: Callable[[], float], log: Callable[[Entry], str] | None = None):
        self.home, self.platform, self._start = Path(home), platform, start
        # The session's own log: a usage limit ends a session with no exit
        # record, and only the log says so, as the supervisor reads it too.
        self._log = log if log is not None else _session_log
        self._hang, self._limit = constants["supervisor_hang_limit_s"], constants["failed_start_limit"]
        self._enough, self._monotonic = constants["canary_ticks"], monotonic
        self._state, self._flag = State(home), Flag(home)
        self._store = PairStore(home, SkillClone(self.home / "skill"))

    def fire(self) -> str:
        pairs = self._store.read()
        if pairs is None:
            mark(self.home, "format", "the record of the pairs has a format that the launcher does not know")
            return "waiting: an unknown format"
        if pairs.installed is None:
            return "nothing is installed"
        self._boot = boot_id(self.platform)
        self._a = read_attempts(self.home)
        if self._a["pair"] != pairs.installed:
            self._a = {**_EMPTY, "pair": pairs.installed}
        there = self._flag.of(pairs.installed)
        self._counts = there is not None and not there["done"]
        self._proven = (there is not None and there["done"]) or pairs.installed in ((self._state.read(PROVEN) or {}).get("copies") or [])
        said = self._look(pairs)
        self._keep()
        return said

    def _keep(self) -> None:
        raw = RevivalState(self.home).read(ATTEMPTS)
        if raw is not None and raw.get("schema") != 1:
            mark(self.home, "format", "the record of the attempts has a format that the launcher does not know")
            return
        RevivalState(self.home).write(ATTEMPTS, self._a)

    def _count(self, n: int = 1) -> None:
        self._a["count"] += n

    # -- what is there ----------------------------------------------------------

    def _look(self, pairs: Pairs) -> str:
        named = holder(self.home)
        if named is None or not named.alive(self.platform):
            return self._nobody(pairs)
        self._a["free"] = self._a["held"] = None
        if hung(self.home, self.platform, self._hang, self._monotonic):
            if not end(named, self.platform):
                mark(self.home, "hung", "a hung supervisor will not end")
                return "a hung supervisor will not end"
            if not self._proven:
                self._count()
            return "hung and ended; " + (self._restored(pairs, None) or self._started())
        self._sessions(pairs)
        self._phase(named)
        if self._proven:
            self._a["count"] = 0
        return self._restored(pairs, named) or "a supervisor runs"

    def _nobody(self, pairs: Pairs) -> str:
        self._a["ready"] = self._a["repair"] = None
        self._sessions(pairs)
        restored = self._restored(pairs, None)
        if restored is not None:
            return restored
        # Only the start tells whether the lock was free.
        said, free, before = self._started(), {"boot": self._boot}, self._a["free"]
        if said == ALREADY:
            self._a["free"] = None
            return self._unnamed(said)
        self._a["free"], self._a["held"] = free, None
        if before == free:
            self._count()
            now = holder(self.home)
            return self._restored(pairs, now if now is not None and now.alive(self.platform) else None) or said
        return said

    def _unnamed(self, said: str) -> str:
        """The lock is held, and nobody said that it holds it."""
        now, held = self._monotonic(), self._a["held"]
        if held is None or held["boot"] != self._boot:
            self._a["held"] = {"boot": self._boot, "mono": now}
            return said
        if now - held["mono"] <= self._hang:
            return said
        found = strays(self.home, self.platform)
        for process in found:
            end(process, self.platform)
        self._a["held"] = None
        return f"ended {len(found)} without a name; {self._started()}"

    # -- what counts -----------------------------------------------------------

    def _sessions(self, pairs: Pairs) -> None:
        if self._boot is None:
            return                           # every session would look as if of another boot
        for e in Sessions(self.home, self.platform, "", None).mains():
            if e.copy != pairs.installed or e.token in self._a["counted"]:
                continue
            over = e.over or e.boot != self._boot
            record = exits.read(self._state, e.token) if over else None
            if self._counts:
                done = record.ticks if record is not None else 0
                self._a["ticks"] = {**self._a["ticks"], e.token: max(done, ticks.read(self._state, e.token).completed)}
            if not over:
                continue
            self._a["counted"] = [*self._a["counted"], e.token][-200:]
            ending = judge(e, record, boot=self._boot, proven=self._proven and not self._counts, preflight_passed=True,
                           log=self._log(e), counting=self._counts)
            if ending.kind == "failed":
                self._a["ticks"] = {}
                if not self._proven:
                    self._count()
        if self._counts and sum(self._a["ticks"].values()) >= self._enough:
            self._flag.done()
            self._counts, self._proven = False, True

    def _phase(self, named: Process) -> None:
        stamp = self._state.read("alive") or {}
        if Process.from_dict(stamp) != named or stamp.get("nonce") != self._state.read_text("nonce"):
            return
        phase, nonce, now = stamp.get("phase"), stamp.get("nonce"), self._monotonic()
        mains = Sessions(self.home, self.platform, "", None).mains()
        ready = {"nonce": nonce, "session": mains[-1].token if mains else None} if phase == "ready" else None
        if ready is not None and ready == self._a["ready"]:
            self._count()
        self._a["ready"] = ready
        if phase != "repairing":
            self._a["repair"] = None
            return
        repair = self._a["repair"]
        if repair is None or repair["nonce"] != nonce:
            self._a["repair"] = {"nonce": nonce, "mono": now, "told": False}
        elif now - repair["mono"] > _REPAIR_S and not repair["told"]:
            self._a["repair"] = {**repair, "told": True}
            if self._proven:
                mark(self.home, "repairing", "a repair lasts longer than 3.5 hours")
            else:
                self._count()

    # -- what is done --------------------------------------------------------------

    def _started(self) -> str:
        return self._start(self.home) or "the start failed"

    def _restored(self, pairs: Pairs, named: Process | None) -> str | None:
        """What it did at the limit, or None when nothing was restored."""
        if self._a["count"] < self._limit:
            return None
        previous = self._store.previous()
        if self._proven or previous is None:
            why = "it has completed a tick here" if self._proven else "there is no previous pair"
            mark(self.home, "failing", f"the pair {pairs.installed[:8]} does not start; {why}")
            return None
        if named is not None and not end(named, self.platform):
            mark(self.home, "hung", "a supervisor of a failed pair will not end")
            return "a supervisor of a failed pair will not end"
        self._store.write(replace(pairs, installed=previous, refused=pairs.installed))
        self._a = {**_EMPTY, "pair": previous}
        if not self._counts:             # what failed as a canary is said from its flag
            mark(self.home, "restored", f"from the pair {pairs.installed[:8]} to {previous[:8]}")
        return f"restored {previous[:8]}; {self._started()}"


def use_path(home: Path) -> None:
    """A system starts a unit with a PATH of its own, where no tool of the account is."""
    kept = RevivalState(home).read_text("path")
    if kept:
        os.environ["PATH"] = kept


def hold(home: Path, cadence_s: float, *, fire: Callable[[Path], Any], sleep: Callable[[float], None] = time.sleep) -> None:
    """For WSL, whose client must stay open: a firing on the cadence, for ever."""
    while True:
        try:
            fire(home)
        except Exception as exc:
            print(exc, flush=True)
        sleep(cadence_s)


def fire(home: Path) -> bool:
    host, config = load(home), read_config(home)
    if host is None or config is None:
        print("this machine carries no host")
        return False
    constants = LedgerView(home / "ledger", control_branch=config.control_branch).constants()
    print(Launcher(home, host_platform(), start=supervise, constants=constants, monotonic=time.monotonic).fire(), flush=True)
    return True


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="revival/launcher.py")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--hold", action="store_true")
    args = parser.parse_args(argv)
    use_path(args.home)
    if args.hold:
        hold(args.home, DEFAULT_CONSTANTS["revival_cadence_s"], fire=fire)
        return 0
    return 0 if fire(args.home) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
