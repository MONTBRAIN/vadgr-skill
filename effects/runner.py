"""The effect runner: an effect happens once, whatever moment a crash takes."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from commands.procs import Tree
from effects.kinds import KINDS, Found, Kind, key, problem
from ledger.control import write_durably
from ledger.lock import LedgerLock
from ledger.store import Ledger, PushOutcome
from supervisor.machine import Process
from supervisor.state import State

FOLDER = "effects"
BACKOFF = "effects-backoff"
_FIRST_WAIT_S, _LONGEST_WAIT_S = 60, 3600
REFUSED = "refused"      # the completion of an intent closed before anything could act on it


@dataclass(frozen=True)
class Result:
    state: str          # done, refused, void, busy, blocked or failed
    why: str
    key: str


def _claim(body: dict) -> dict:
    claim = body.get("claim")
    return claim if isinstance(claim, dict) else {}


class Runner:
    def __init__(
        self,
        home: Path,
        ledger: Ledger,
        platform: str,
        *,
        guard: Callable[[], str | None],
        authority: Callable[[str, dict, dict], str | None],
        tools: Any,
        kinds: dict[str, Kind] = KINDS,
        timeout_s: float = 600,
        at: Callable[[str], None] = lambda step: None,
        clock: Callable[[], float] = time.time,
    ):
        self._state, self._ledger, self._platform = State(home), ledger, platform
        self._guard, self._authority, self._tools = guard, authority, tools
        self._kinds, self._timeout, self._at = kinds, timeout_s, at
        self._clock = clock

    # -- the processes of a key ---------------------------------------------

    def recorded(self, k: str) -> list[Process] | None:
        """None when the file is there and cannot be read."""
        name = f"{FOLDER}/{k}"
        if not self._state.path(name).exists():
            return []
        rows = (self._state.read(name) or {}).get("processes")
        found = [Process.from_dict(r) for r in rows] if isinstance(rows, list) else [None]
        return None if None in found else found

    def record(self, k: str, processes: list[Process]) -> None:
        self._state.write(f"{FOLDER}/{k}", {"schema": 1, "processes": [p.to_dict() for p in processes]})

    def _claim(self, k: str, me: Process) -> bool:
        """This process alone for the key. The claim is written whole under a
        name of its own, then linked to the key's name, which fails where one is:
        two processes that looked at the same moment cannot both act, and a cut
        never leaves a key file without its content."""
        path = self._state.path(f"{FOLDER}/{k}")
        path.parent.mkdir(parents=True, exist_ok=True)
        own = path.with_name(f"{path.name}.claim-{secrets.token_hex(8)}")
        try:
            write_durably(own, json.dumps({"schema": 1, "processes": [me.to_dict()]}, sort_keys=True) + chr(10))
            # One process at a time looks and deletes, or a second one deletes the claim the first just made.
            with LedgerLock(self._state.path(f"{FOLDER}.lock")):
                for _ in range(2):
                    try:
                        os.link(own, path)
                        return True
                    except FileExistsError:
                        if self._held(k):
                            return False
                        path.unlink(missing_ok=True)     # of processes that have all ended
            return False
        finally:
            own.unlink(missing_ok=True)

    def _stale(self, path: Path) -> bool:
        """A key file that cannot be read and is older than any run: a cut before
        its write reached the disk, as no process of this copy leaves one."""
        try:
            old = time.time() - path.stat().st_mtime > self._timeout + 60
        except OSError:
            return False
        return old

    def _held(self, k: str) -> bool:
        processes = self.recorded(k)
        if processes is None:
            return not self._stale(self._state.path(f"{FOLDER}/{k}"))
        try:
            return any(p.alive(self._platform) for p in processes)
        except OSError:
            return True          # what cannot be judged may still act

    # -- the ledger -------------------------------------------------------------

    def _open(self) -> list[dict]:
        """The intents of this host with no completion after them, oldest first."""
        out: list[dict] = []
        for r in self._ledger.records(self._ledger.host_id):
            if r.opaque or r.kind not in ("intent", "completion"):
                continue
            if r.kind == "completion":
                out = [b for b in out if b.get("key") != r.body.get("key")]
            elif r.body.get("key") not in [b.get("key") for b in out] or not isinstance(r.body.get("key"), str):
                out.append(r.body)
        return out

    def _complete(self, k: str, result: str, detail: str) -> None:
        self._forget(k)
        self._ledger.append("completion", {"key": k, "result": result, "detail": detail})
        # A completion that stays local is found again by the lookup.
        self._ledger.push()

    # -- asking -------------------------------------------------------------------

    def _forbidden(self) -> str | None:
        try:
            return self._guard()
        except Exception as exc:
            return f"the guard failed: {exc}"

    def _unauthorised(self, kind: str, fields: dict, claim: dict) -> tuple[str | None, bool]:
        """The reason, and whether it was really told."""
        try:
            return self._authority(kind, fields, claim), True
        except Exception as exc:
            return f"the authority cannot be told: {exc}", False

    def _look(self, kind: Kind, fields: dict) -> Found:
        try:
            return kind.look(self._tools, fields)
        except Exception as exc:
            return Found("unknown", str(exc))

    # -- acting -------------------------------------------------------------------

    def _tried(self, k: str) -> bool:
        """Whether an intent of the key may have acted: closed by anything but a refusal. It is asked only
        when the key has no open intent."""
        tried = open_ = False
        for r in self._ledger.records(self._ledger.host_id):
            if r.opaque or r.body.get("key") != k:
                continue
            if r.kind == "intent":
                open_ = True
            elif r.kind == "completion" and open_:
                tried, open_ = tried or r.body.get("result") != REFUSED, False
        return tried

    def _act(self, kind: Kind, command: list[str], fields: dict, k: str) -> Result:
        """Under an intent that is on the remote. The lookup decides, and not the
        exit code."""
        me = Process.me(self._platform)

        def held(pid: int) -> None:
            from supervisor.machine import boot_id, started
            command = Process(pid, started(pid, self._platform), boot_id(self._platform))
            self.record(k, [me, command])
            self._at("held")

        tree = None
        try:
            tree = Tree(command, on_start=held, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._at("running")
            tree.process.wait(timeout=self._timeout)
        except subprocess.TimeoutExpired:
            pass
        except OSError as exc:
            return Result("failed", f"the command did not start: {exc}", k)
        finally:
            if tree is not None:
                tree.end()
        self._at("acted")
        found = self._look(kind, fields)
        if found.state != "done":
            return Result("failed", found.detail or "the effect is not seen", k)
        self._complete(k, "done", found.detail)
        self._at("completed")
        return Result("done", found.detail, k)

    def _settle(self, kind: Kind, fields: dict, k: str, reason: str | None, claim: dict) -> Result:
        """With this process recorded for the key. `reason` is None for an intent
        that is already open."""
        forbidden = self._forbidden()
        if forbidden is not None:
            return Result("refused", forbidden, k)
        unauthorised, told = self._unauthorised(kind.name, fields, claim)
        is_open = reason is None
        if unauthorised is not None and (not told or not is_open):
            return Result("refused", unauthorised, k)
        self._at("guarded")
        found = self._look(kind, fields)
        if found.state == "unknown":
            return Result("blocked" if is_open else "refused", found.detail, k)
        self._at("looked")
        if unauthorised is not None:
            # Only read: what happened is recorded, and nothing is completed.
            happened = found.state == "done"
            self._complete(k, "observed" if happened else "void", unauthorised)
            return Result("done" if happened else "void", unauthorised, k)
        if found.state == "absent" and kind.at_most_once and (is_open or self._tried(k)):
            if is_open:
                self._complete(k, "unknown", "an at-most-once effect is never repeated on doubt")
            return Result("blocked", "it is not known whether this happened", k)
        command: list[str] = []
        if found.state != "done":
            try:
                command = kind.command(self._tools, fields)
            except Exception as exc:
                return Result("failed" if is_open else "refused", f"the command cannot be made: {exc}", k)

        def refused(why: str) -> Result:
            # A refusal is final: an intent written here is closed, so no later tick acts on it.
            if not is_open:
                self._complete(k, REFUSED, why)
            return Result("refused", why, k)

        if not is_open:
            self._ledger.append("intent", {"key": k, "kind": kind.name, "fields": fields, "reason": reason,
                                           "claim": claim})
        pushed = self._ledger.push()
        if pushed is not PushOutcome.PUSHED:
            return refused(f"the ledger push is {pushed.value}")
        self._at("intent")
        if found.state == "done":
            self._complete(k, "done", found.detail)
            return Result("done", found.detail, k)
        # Again, because that push can take its whole retry window.
        forbidden = self._forbidden()
        if forbidden is not None:
            return refused(forbidden)
        unauthorised, _ = self._unauthorised(kind.name, fields, claim)
        if unauthorised is not None:
            return refused(unauthorised)
        return self._act(kind, command, fields, k)

    def _alone(self, kind: Kind, fields: dict, k: str, reason: str | None, claim: dict) -> Result | None:
        """With the key claimed, the open intents are read again: read before, another process could open or
        close one between the read and the claim, and this one would act again, or on what was refused. None:
        the tick's intent was closed meanwhile, and there is nothing to do."""
        if self._held(k):
            return Result("busy", "a process recorded for this effect may still act", k)
        me = Process.me(self._platform)
        if me is None:
            return Result("refused", "this process cannot be named", k)
        if not self._claim(k, me):
            return Result("busy", "a process recorded for this effect may still act", k)
        self._at("recorded")
        try:
            found = [b for b in self._open() if b.get("key") == k]
            if not found:
                return None if reason is None else self._settle(kind, fields, k, reason, claim)
            got = self._settle(kind, fields, k, None, _claim(found[0]))
            if reason is not None and got.state == "refused":
                # Not final: the open intent is the tick's, which acts on it once it may.
                return Result("blocked", f"{got.why}; its intent stays open and is acted on once it may be", k)
            return got
        finally:
            self._state.remove(f"{FOLDER}/{k}")

    # -- the two ways in -------------------------------------------------------------

    def perform(self, kind: str, fields: dict, reason: str, claim: dict | None = None) -> Result:
        why = problem(self._kinds, kind, fields)
        if why is not None:
            return Result("refused", why, "")
        k = key(kind, fields)
        return self._alone(self._kinds[kind], fields, k, reason, claim or {})

    def reconcile(self) -> list[Result]:
        out = []
        for body in self._open():
            kind, fields, k = body.get("kind"), body.get("fields"), body.get("key")
            why = problem(self._kinds, kind, fields)
            if why is None and k != key(kind, fields):
                why = "the key is not the key of this effect"
            if why is not None:
                out.append(Result("blocked", why, k if isinstance(k, str) else ""))
                continue
            waiting = self._waiting(k)
            if waiting is not None:
                out.append(Result("waiting", waiting, k))
                continue
            got = self._alone(self._kinds[kind], fields, k, None, _claim(body))
            if got is not None:
                out.append(self._counted(k, got))
        return out

    # -- a failure that does not pass -------------------------------------------------

    def _failures(self) -> dict:
        kept = (self._state.read(BACKOFF) or {}).get("keys")
        return kept if isinstance(kept, dict) else {}

    def _waiting(self, k: str) -> str | None:
        """Why a key that failed waits, or None. The intent stays open: a failure
        is never taken for an end, and the wait doubles up to an hour."""
        last = self._failures().get(k)
        if not isinstance(last, dict) or type(last.get("at")) not in (int, float) or type(last.get("count")) is not int:
            return None
        wait = min(_FIRST_WAIT_S * 2 ** max(last["count"] - 1, 0), _LONGEST_WAIT_S)
        left = last["at"] + wait - self._clock()
        if left <= 0 or left > wait:     # a clock step back is no reason to wait longer
            return None
        return f"it failed {last['count']} times; it is tried again in {int(left) + 1} s"

    def _forget(self, k: str) -> None:
        kept = self._failures()
        if k in kept:
            del kept[k]
            self._state.write(BACKOFF, {"schema": 1, "keys": kept})

    def _counted(self, k: str, result: Result) -> Result:
        kept = self._failures()
        if result.state == "failed":
            count = kept.get(k, {}).get("count", 0) if isinstance(kept.get(k), dict) else 0
            kept[k] = {"at": self._clock(), "count": (count if type(count) is int else 0) + 1}
        elif result.state in ("done", "void", "observed") and k in kept:
            del kept[k]
        else:
            return result
        self._state.write(BACKOFF, {"schema": 1, "keys": kept})
        return result
