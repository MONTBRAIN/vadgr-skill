"""LedgerView: the read side of the ledger and control branches. It reads git
objects only, and it fetches into refs of its own, so it never changes what a
running loop reads."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ledger import gitcmd
from ledger.control import CEILING, DEFAULT_CONSTANTS, MODE, ControlCopy, ceiling_of, mode_of, validate_hosts
from ledger.records import Lease, Record, parse_lines
from ledger.store import LEASE_FILE, REMOTE, Ledger, LedgerUnreachable
from verify.control import settings

_LEDGER_REF = "refs/vadgr-view/ledger"
_CONTROL_REF = "refs/vadgr-view/control"
_FETCHED = "fetched-at"
_SETTINGS = "authority/settings.json"
_FETCHES, _OVERTAKEN = 3, ("cannot lock ref", "couldn't set")


@dataclass(frozen=True)
class Halt:
    who: str
    why: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class LedgerView:
    def __init__(
        self,
        clone: Path,
        *,
        ledger_branch: str = "ledger",
        control_branch: str = "control",
        call_timeout_s: float = 120,
        now: Callable[[], datetime] = _utc_now,
    ):
        self.clone = Path(clone)
        self.ledger_branch = ledger_branch
        self.control_branch = control_branch
        self.call_timeout_s = call_timeout_s
        self.now = now

    def _git(self, *args: str, check: bool = True):
        return gitcmd.run(self.clone, *args, timeout=self.call_timeout_s, check=check)

    def _state(self) -> Path:
        path = Path(self._git("rev-parse", "--git-path", "vadgr-view").stdout.strip())
        return path if path.is_absolute() else self.clone / path

    def _show(self, ref: str, path: str) -> str | None:
        shown = self._git("show", f"{ref}:{path}", check=False)
        return shown.stdout if shown.returncode == 0 else None

    def _fetch(self, *refspecs: str) -> Path:
        for left in reversed(range(_FETCHES)):
            try:
                # Atomic, so a missing branch never leaves one new half and one old. The ledger packs its clone
                # itself, under its lock, and never beside another git.
                self._git("fetch", "-q", "--atomic", "--no-auto-maintenance", "--no-write-fetch-head", "--no-tags", "--refmap=",
                          REMOTE, *refspecs)
                return self._state()
            except (gitcmd.GitError, OSError) as exc:
                # The supervisor and its sessions fetch in one clone. Git refuses the one that was overtaken, or
                # whose lock the heal of the ledger cleared.
                if not left or not any(said in str(exc) for said in _OVERTAKEN):
                    raise LedgerUnreachable(str(exc)) from exc

    def refresh_control(self) -> None:
        """The control branch alone: the ledger may not exist before the first
        host is set up."""
        self._fetch(f"+refs/heads/{self.control_branch}:{_CONTROL_REF}")

    def refresh(self) -> None:
        state = self._fetch(f"+refs/heads/{self.ledger_branch}:{_LEDGER_REF}",
                            f"+refs/heads/{self.control_branch}:{_CONTROL_REF}")
        state.mkdir(parents=True, exist_ok=True)
        (state / _FETCHED).write_text(self.now().isoformat(), encoding="utf-8")
        # Keeps the copy of every valid file that was seen.
        self.host_map()
        self.expiry_lead_s()

    def fetched_at(self) -> datetime | None:
        try:
            at = datetime.fromisoformat((self._state() / _FETCHED).read_text(encoding="utf-8"))
        except (gitcmd.GitError, OSError, ValueError):
            return None
        return at if at.tzinfo else None

    def halted(self) -> Halt | None:
        if not self._git("ls-tree", "--name-only", _CONTROL_REF, "--", "HALT").stdout.strip():
            return None
        # %x00 cannot occur in a name or a subject.
        added = self._git("log", "-1", "--diff-filter=A", "--format=%an%x00%s", _CONTROL_REF, "--", "HALT",
                          check=False).stdout.strip("\n")
        who, _, why = added.partition("\0")
        return Halt(who or "unknown", why)

    def lease(self) -> Lease | None:
        text = self._show(_LEDGER_REF, LEASE_FILE)
        if text is None:
            return None
        try:
            return Lease.from_json(text)
        except ValueError:
            return None

    def host_map(self) -> dict | None:
        return ControlCopy(self._state()).load("hosts.json", self._show(_CONTROL_REF, "hosts.json")).value

    def constants(self) -> dict:
        """The last valid ones, or the defaults of the design before there are any."""
        try:
            copy = ControlCopy(self._state())
        except (gitcmd.GitError, OSError):
            return dict(DEFAULT_CONSTANTS)       # no clone yet, and so no copy
        try:
            loaded = copy.load("constants.json", self._show(_CONTROL_REF, "constants.json"))
        except (gitcmd.GitError, OSError):
            # A failed look is no new value: the last valid copy holds.
            loaded = copy.load("constants.json", None)
        return loaded.value or dict(DEFAULT_CONSTANTS)

    def skill_pin(self, host_id: str) -> tuple[str | None, list[str]]:
        """The commit that the owner pins for this host, and what is wrong with the
        record; the last good one holds while it is."""
        text = self._show(_CONTROL_REF, "skill-pin")
        if text is None:
            return None, []
        loaded = ControlCopy(self._state()).load("skill-pin", text)
        pin = loaded.value or {"every": None, "hosts": {}}
        return pin["hosts"].get(host_id, pin["every"]), loaded.problems

    def control_problems(self) -> list[str]:
        """Each file of the owner that is ignored, and why. The chore of the pin tells of that one."""
        copy, out = ControlCopy(self._state()), []
        reads = {"hosts.json": lambda text: copy.load("hosts.json", text).problems,
                 "constants.json": lambda text: copy.load("constants.json", text).problems,
                 _SETTINGS: lambda text: (lambda found, why: why if found is None else [])(*settings(text)),
                 CEILING: lambda text: [ceiling_of(text).why], MODE: lambda text: [mode_of(text).why]}
        # Each look is checked: one that fails raises, and never says that a file is gone or whole.
        there = self._git("ls-tree", "-r", "--name-only", _CONTROL_REF).stdout.splitlines()
        for name, read in reads.items():
            if name in there:
                text = self._git("show", f"{_CONTROL_REF}:{name}").stdout
                wrong = ", ".join(p.removeprefix(name).lstrip(": ").removeprefix("is ") for p in read(text) if p)
            else:
                # No ceiling and no mode have a rule, so the owner may remove them.
                wrong = "it is gone" if name not in (CEILING, MODE) and self._had(name) else ""
            out += [f"{name}: {wrong}"] if wrong else []
        return out

    def _had(self, path: str) -> bool:
        return bool(self._git("log", "-1", "--format=%H", _CONTROL_REF, "--", path).stdout.strip())

    def expiry_lead_s(self) -> int:
        return self.constants()["expiry_watch_lead_s"]

    def control_text(self, path: str) -> str | None:
        return self._show(_CONTROL_REF, path)

    def host_map_at_tip(self) -> dict | None:
        """The map as the fetched tip has it, and never an older copy: a bad
        map may be read past, but it may not admit a host."""
        try:
            obj = json.loads(self.control_text("hosts.json") or "")
        except (ValueError, RecursionError):
            return None
        return obj if not validate_hosts(obj) else None

    def all_records(self) -> list[Record]:
        """Of every host that has a file, also one that left the host map."""
        names = self._git("ls-tree", "--name-only", _LEDGER_REF, "hosts/").stdout.split()
        return [r for name in names for r in self.records(name.partition("/")[2])]

    def with_own(self, ledger: Ledger) -> list[Record]:
        """Those of every host, and this host's own as its clone has them, so that one whose push
        failed is there too."""
        return [r for r in self.all_records() if r.host != ledger.host_id] + ledger.records(ledger.host_id)

    def records(self, host_id: str) -> list[Record]:
        text = self._show(_LEDGER_REF, f"hosts/{host_id}/records.jsonl")
        return parse_lines(text) if text is not None else []
