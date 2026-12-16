"""An agent CLI with the behaviour measured on 2026-11-30, and a process table for it."""

from __future__ import annotations

import json
from dataclasses import dataclass

from commands.probes import Call


@dataclass
class Session:
    id: str
    cwd: str
    prompt: str
    kind: str = "background"
    pid: int | None = None
    state: str = "working"
    running: bool = True


class FakeAgent:
    def __init__(self):
        self.sessions: list[Session] = []
        self.calls: list[list[str]] = []
        self.next_pid = 5000
        self.listing_answer: Call | None = None      # overrides the listing
        self.start_answer: Call | None = None
        self.unstoppable = False
        self.started_without_answer = False           # started, but the call failed
        self.table_unreadable = False
        self.on_start = None
        self.session_ids = True                        # the listing names each session's id
        self.alone: list[bool] = []                    # each call made without the job

    # -- the processes ------------------------------------------------------

    def appear(self, session: Session) -> None:
        """The listing shows a process only seconds after the start."""
        self.next_pid += 2
        session.pid = self.next_pid

    def holders(self, text: str) -> list[int] | None:
        if self.table_unreadable:
            return None
        return [p for s in self.sessions if s.running and text in s.prompt for p in ((s.pid or 1) - 1, s.pid or 2)]

    def alive(self, pid: int) -> bool:
        return any(s.running and s.pid == pid for s in self.sessions)

    def kill(self, pid: int) -> None:
        for s in self.sessions:
            if s.pid == pid:
                s.running = False

    # -- the command line -----------------------------------------------------

    def __call__(self, args: list[str], timeout_s: float, cwd: str | None = None, alone: bool = False) -> Call:
        self.calls.append(args)
        self.alone.append(alone)
        if args[:3] == ["claude", "agents", "--json"]:
            return self._listing("--all" in args)
        if args[:2] == ["claude", "--bg"]:
            return self._start(args, cwd)
        if args[:2] == ["claude", "stop"]:
            return self._stop(args[2])
        raise AssertionError(args)

    def _listing(self, everything: bool) -> Call:
        if self.listing_answer is not None:
            return self.listing_answer
        out = []
        for s in self.sessions:
            if not s.running and not everything:
                continue
            row = {"id": s.id, "cwd": s.cwd, "kind": s.kind, "startedAt": 1, "sessionId": "uuid-" + s.id,
                   "name": s.prompt, "state": s.state}
            if s.kind == "interactive":
                del row["id"], row["state"]
            if not self.session_ids:
                del row["sessionId"]
            if s.running and s.pid is not None:
                row.update(pid=s.pid, status="idle")
            out.append(row)
        return Call(0, json.dumps(out), "")

    def _start(self, args: list[str], cwd: str) -> Call:
        if self.on_start is not None:
            self.on_start()
        if self.start_answer is not None and not self.started_without_answer:
            return self.start_answer
        s = Session(f"{len(self.sessions) + 0xa0b0c0d0:08x}", cwd, args[-1])
        self.sessions.append(s)
        if self.start_answer is not None:
            return self.start_answer
        return Call(0, f"backgrounded · {s.id}\n  claude agents             list sessions\n"
                       f"  claude stop {s.id}      stop this session\n", "")

    def _stop(self, sid: str) -> Call:
        found = [s for s in self.sessions if s.id == sid]
        if not found:
            return Call(1, "", f"No session matching '{sid}'. Run 'claude agents' to list running sessions.")
        if self.unstoppable:
            return Call(1, "", "could not stop")
        found[0].running, found[0].state = False, "done"
        return Call(0, f"stopped {sid}\n", "")
