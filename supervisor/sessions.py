"""The main session and its children: one main session at a time, each session
known by a token of its own, and none believed ended without proof."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path

from ledger.control import write_durably
from supervisor.agent_cli import AgentCli, Listed
from supervisor.machine import Process, boot_id, holders, started
from supervisor.machine import end as end_process
from supervisor.state import State

BOOK = "session.json"
_READ_TRIES, _READ_PAUSE_S = 20, 0.1
MAIN_TOKEN = "main-token"
CHILD_KINDS = ("review", "closing")
_TOKEN = re.compile(r"\A[0-9a-f]{32}\Z")     # a token, or the id of a request
# A helper that a session starts has a model of its own, and answers in a file of its own. The
# option that takes a list is never the last one, or it would take the prompt too.
REVIEW = ("--disallowedTools", "Agent,Task,Workflow", "--model", "fable")


@dataclass(frozen=True)
class Entry:
    role: str                        # main or child
    token: str
    boot: str
    nonce: str
    at: str
    id: str | None = None
    session_id: str | None = None
    process: Process | None = None
    kind: str = ""
    duration_s: int = 0
    item: str = ""
    brief: str = ""
    copy: str = ""                   # the pair that started it
    over: bool = False               # proved ended once, and for good

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, obj: dict) -> "Entry":
        # A field this copy does not know is left out, not a reason to drop the
        # book: a rollback to an older copy reads the book of a newer one.
        known = {f.name for f in fields(cls)}
        return cls(**{**{k: v for k, v in obj.items() if k in known}, "process": Process.from_dict(obj["process"])})


class Sessions:
    def __init__(self, home: Path, platform: str, nonce: str, cli: AgentCli, copy: str = ""):
        self._copy = copy
        self.home, self.platform, self.nonce, self.cli = Path(home), platform, nonce, cli
        self.folder = self.home / "agent"
        self._state = State(home)

    # -- the book -------------------------------------------------------------

    def _read(self) -> list[Entry] | None:
        """None when the book is there and cannot be read, which an absent one is not."""
        for attempt in range(_READ_TRIES):
            try:
                text = (self.home / BOOK).read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return []
            except (OSError, UnicodeDecodeError):
                # On Windows a read can meet the replace of a write.
                if attempt == _READ_TRIES - 1:
                    return None
                time.sleep(_READ_PAUSE_S)
        try:
            return [Entry.from_dict(e) for e in json.loads(text)["entries"]]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return None

    def _entries(self) -> list[Entry]:
        return self._read() or []

    def unreadable(self) -> bool:
        """Told by the cycle: with no book, no session of this host is known, and
        the next main session's start ends them all and writes the book again."""
        return self._read() is None

    def _write(self, entries: list[Entry]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        write_durably(self.home / BOOK,
                      json.dumps({"schema": 1, "entries": [e.to_dict() for e in entries]}, indent=1) + "\n")

    def _put(self, entry: Entry) -> Entry:
        self._write([entry if e.token == entry.token else e for e in self._entries()])
        return entry

    def _add(self, entry: Entry) -> None:
        entries = self._entries()
        # Of the current boot and the one before it.
        boots = [e.boot for e in entries if e.boot != entry.boot]
        keep = {entry.boot, *boots[-1:]}
        self._write([e for e in entries if e.boot in keep] + [entry])

    def prune(self) -> None:
        kept = []
        for e in self._entries():
            if e.role == "child" and (e.over or self.ended(e)):
                if not e.over and e.id is not None:
                    self.cli.stop(e.id)          # its process ended, but the service may have started it again
            else:
                kept.append(e)
        self._write(kept)

    def tidy(self) -> None:
        """What ended sessions left in the home. Only once the earlier main sessions are proved ended: the
        book then keeps the main sessions, whose exit records the launcher reads, and the children that
        still run. The answers go, because the main session that asked has ended."""
        from supervisor import children, exits, ticks       # children reads this module
        self.prune()
        kept = {e.token for e in self._entries()}
        for folder, keep in ((exits.FOLDER, kept), (ticks.FOLDER, kept), (children.OUTCOMES, kept),
                             (children.FINDINGS, kept), (children.ANSWERS, set())):
            path = self._state.path(folder)
            for name in sorted(p.name for p in path.iterdir()) if path.is_dir() else []:
                if _TOKEN.match(name) and name not in keep:
                    with contextlib.suppress(OSError):       # the next start takes it away
                        self._state.remove(f"{folder}/{name}")

    # -- proof ------------------------------------------------------------------

    def _here(self, row: Listed) -> bool:
        def spelled(path) -> str:
            return os.path.normcase(os.path.realpath(path))
        return spelled(row.cwd) == spelled(self.folder)

    def ended(self, entry: Entry, rows: list[Listed] | None = ...) -> bool:
        """By proof only. A listing that fails or omits it proves nothing, and a
        session that finished its turn still runs. `rows`: a listing already read."""
        if entry.over:
            return True
        boot = boot_id(self.platform)
        if boot is not None and entry.boot != boot:
            return True
        try:
            if entry.process is not None and not entry.process.alive(self.platform):
                return True
        except OSError:
            return False
        rows = self.cli.listing() if rows is ... else rows
        if rows is None:
            return False
        if entry.id is not None and any(r.id == entry.id and r.pid is None and not r.live for r in rows):
            return True
        if entry.process is None and not any(self._here(r) and (r.live or r.pid is not None) for r in rows):
            return holders(entry.token, self.platform) == []
        return False

    def end(self, entry: Entry) -> bool:
        if self.ended(entry):
            return True
        if entry.id is not None:
            self.cli.stop(entry.id)
        if self.ended(entry):
            return True
        if entry.process is not None:
            end_process(entry.process, self.platform)
        else:
            for pid in holders(entry.token, self.platform) or []:
                self._end_pid(pid)
        return self.ended(entry)

    def _end_pid(self, pid: int) -> bool:
        boot, at = boot_id(self.platform), started(pid, self.platform)
        if at is None:
            return True
        return boot is not None and end_process(Process(pid, at, boot), self.platform)

    def close(self, entry: Entry) -> None:
        """Its end is proved: kept, so that no later listing is asked again. Its process may have ended while
        the background service started the session again under another, so the session is stopped too."""
        if entry.id is not None:
            self.cli.stop(entry.id)
        self._put(replace(entry, over=True))

    # -- the sweep -----------------------------------------------------------

    def sweep(self, spare_main: bool = True) -> list[str]:
        """End every session of this host that is not the main session or a
        child of this nonce. The reasons of those that will not end."""
        rows = self.cli.listing()
        if rows is None:
            return ["the sessions cannot be listed"]
        for entry in self._entries():
            if entry.id is None and not entry.over:
                self._adopt(entry, rows)
        current = self.live_main() if spare_main else None
        spared = {e.id for e in self._entries() if e.role == "child" and e.nonce == self.nonce and not e.over}
        if current is not None:
            spared.add(current.id)
        reasons = []
        for row in rows:
            if not self._here(row) or not (row.live or row.pid is not None):
                continue
            if row.id is not None and row.id in spared:
                continue
            if row.id is not None:
                self.cli.stop(row.id)
            if row.pid is not None:
                over = self._end_pid(row.pid)
            else:
                after = self.cli.listing()
                over = after is not None and not any(
                    (r.id == row.id if row.id is not None else r.session_id == row.session_id)
                    and (r.live or r.pid is not None) for r in after)
            if not over:
                reasons.append(f"the session {row.id or row.session_id} of this host will not end")
        return reasons

    # -- starting ----------------------------------------------------------------

    def _start(self, entry: Entry, prompt: str, more: tuple[str, ...] = ()) -> Entry | str:
        # Before the start: a supervisor killed between the two leaves a token
        # that its successor can search for.
        self._add(entry)
        self.folder.mkdir(parents=True, exist_ok=True)
        sid, why, refused = self.cli.start(prompt, str(self.folder), more)
        if sid is not None:
            return self._put(replace(entry, id=sid))
        # A start can run while its call fails: its process carries the token.
        found = self._adopt(entry, self.cli.listing())
        if found is not None:
            return found
        if refused and holders(entry.token, self.platform) == []:
            # Refused, and nothing runs with its token: there is nothing to watch.
            self._write([e for e in self._entries() if e.token != entry.token])
        return why

    def _adopt(self, entry: Entry, rows: list[Listed] | None) -> Entry | None:
        """The entry with the id of the one live row of this host whose process carries its token."""
        pids = holders(entry.token, self.platform)
        if not pids or rows is None:
            return None
        found = {r.id for r in rows if self._here(r) and r.id is not None and r.pid is not None and r.pid in pids}
        return self._put(replace(entry, id=found.pop())) if len(found) == 1 else None

    def _new(self, role: str, **more) -> Entry | None:
        boot = boot_id(self.platform)
        if boot is None:
            return None
        return Entry(role, secrets.token_hex(16), boot, self.nonce,
                     datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), copy=self._copy, **more)

    def start_main(self) -> Entry | str:
        entry = self._new("main")
        if entry is None:
            return "the boot id cannot be read"
        # First, so an earlier main session fails its next check even while its
        # end is slow.
        self._state.write_text(MAIN_TOKEN, entry.token)
        reasons = self.sweep(spare_main=False)
        for old in self._entries():
            if old.role != "main" or old.over:
                continue
            if self.end(old):
                self.close(old)
            else:
                reasons.append(f"the main session {old.id or 'with no id'} is not proved ended")
        if reasons:
            return "; ".join(reasons)
        self.tidy()
        return self._start(entry, f"/vadgr resume --supervised {self.nonce} {entry.token}")

    def start_child(self, kind: str, duration_s: int, item: str, brief: str = "") -> Entry | str:
        if kind not in CHILD_KINDS:
            raise ValueError(f"{kind} is not a kind of child")
        entry = self._new("child", kind=kind, duration_s=duration_s, item=item, brief=brief)
        if entry is None:
            return "the boot id cannot be read"
        return self._start(entry, f"/vadgr resume --child {entry.token}", REVIEW if kind == "review" else ())

    # -- watching ----------------------------------------------------------------

    def refresh(self) -> None:
        """Record each process once the listing shows it, seconds after a start."""
        rows = self.cli.listing()
        if rows is None:
            return
        by_id = {r.id: r for r in rows if r.id is not None}
        for e in self._entries():
            row = by_id.get(e.id) if e.id is not None else None
            if row is None or e.over:
                continue
            changed = replace(e, session_id=row.session_id)
            if e.process is None and row.pid is not None:
                at = started(row.pid, self.platform)
                if at is not None:
                    changed = replace(changed, process=Process(row.pid, at, e.boot))
            if changed != e:
                self._put(changed)

    def live_main(self) -> Entry | None:
        token = self._state.read_text(MAIN_TOKEN)
        for e in self._entries():
            if e.role == "main" and e.token == token and not e.over:
                return e
        return None

    def state_of(self, entry: Entry, rows: list[Listed] | None = ...) -> str | None:
        """What the listing says of a live session, or None when it says nothing."""
        rows = (self.cli.listing() if rows is ... else rows) or []
        return next((r.state for r in rows if r.id is not None and r.id == entry.id and r.live), None)

    def mains(self) -> list[Entry]:
        return [e for e in self._entries() if e.role == "main"]

    def child(self, token: str) -> Entry | None:
        return next((e for e in self.children() if e.token == token), None)

    def every_child(self) -> list[Entry]:
        """Of this nonce, also those that ended."""
        return [e for e in self._entries() if e.role == "child" and e.nonce == self.nonce]

    def children(self) -> list[Entry]:
        return [e for e in self._entries() if e.role == "child" and e.nonce == self.nonce and not e.over]

    def may_act(self, token: str) -> bool:
        """An effect needs the current main token, and a recorded process that
        could be ended."""
        e = self.live_main()
        return bool(token) and e is not None and e.token == token and e.nonce == self.nonce and e.process is not None
