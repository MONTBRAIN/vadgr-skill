"""What CI cannot know of a new commit of the skill: whether it works on this machine. The first session on
a commit runs it before its first tick, so a fault here is a failed start and the commit goes back."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from typing import Callable

from commands.machine_lock import Holder, MachineLock, read_holder
from commands.view import LedgerView
from effects.hook import MATCHER, TOOLS
from ledger.records import Record
from ledger.store import LedgerUnreachable, PushOutcome
from supervisor.pairs import SkillClone

KIND = "self-test"
LIMIT_S = 300                    # for all of them: with the push, inside the ten minutes of one call of a shell tool
_CALL_S = 120
_LEFT_OUT = ("tests", "scripts")
_IMPORT = """import importlib, sys
sys.path.insert(0, sys.argv[1])
for name in sys.argv[2:]:
    try:
        importlib.import_module(name)
    except BaseException as exc:
        print(f"{name}: {type(exc).__name__}: {exc}")
        sys.exit(1)
"""
# One that only the effect runner may make, and one that changes nothing.
_FORBIDDEN, _ALLOWED = "git push origin main", "git status"
_DESKTOP = "mcp__vadgr-computer-use__shell"


def commit_of(home: Path, root: Path) -> str | None:
    """Of the skill clone that the session runs from. A session from elsewhere has no commit to test."""
    skill = Path(home) / "skill"
    return SkillClone(skill).head() if Path(root).resolve() == skill.resolve() else None


def modules(root: Path) -> list[str]:
    found = []
    for path in sorted(Path(root).glob("*/**/*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if parts[0] not in _LEFT_OUT:
            found.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return found


class SelfTest:
    def __init__(self, session, root: Path):
        self._s, self._root, self._end = session, Path(root), monotonic() + LIMIT_S
        self._view = LedgerView(session.host.ledger.clone, control_branch=session.config.control_branch)

    def _left(self) -> float:
        return max(1.0, self._end - monotonic())

    def imports(self) -> str | None:
        names = modules(self._root)
        done = subprocess.run([sys.executable, "-B", "-c", _IMPORT, str(self._root), *names], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=self._left())
        if not names or done.returncode != 0:
            return f"a module does not import: {(done.stdout or done.stderr).strip()[-300:] or 'there is none'}"
        return None

    def reads(self) -> str | None:
        self._view.call_timeout_s = min(_CALL_S, self._left())
        self._view.refresh()
        if self._view.host_map() is None:
            return "there is no valid host map"
        if self._view.lease() is None:
            return "the lease of the ledger cannot be read"
        self._view.all_records()
        return None

    def hook(self) -> str | None:
        path = self._s.home / "agent" / ".claude" / "settings.json"
        try:
            (entry,) = json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
            (one,) = entry["hooks"]
            command = one["command"] if os.name == "nt" else shlex.split(one["command"])
            whole = entry["matcher"] == MATCHER
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return f"the hook of the agent's folder cannot be read: {exc}"
        if not whole:
            return "the hook of the agent's folder does not see each shell tool"
        for tool, said, code in ((TOOLS[0], _FORBIDDEN, 2), (TOOLS[0], _ALLOWED, 0), (_DESKTOP, _FORBIDDEN, 2), (_DESKTOP, _ALLOWED, 0)):
            event = json.dumps({"tool_name": tool, "tool_input": {"op": "run", "command": said}})
            got = subprocess.run(command, input=event, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=self._left()).returncode
            if got != code:
                return f"the hook answers {got} to `{said}` in {tool}, and not {code}"
        return None

    def lock(self) -> str | None:
        holder = Holder(self._s.host.host_id, self._s.token, KIND, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), os.getpid())
        why = ""
        for last in (False, True):        # between the lock and the name of its holder there is a moment
            lock = MachineLock(self._s.home, holder)
            try:
                if lock.acquire(0):
                    lock.release()
                    return None
                if read_holder(self._s.home) is not None:
                    return None
                why = "the machine lock is held, and nobody says by whom"
            except OSError as exc:        # a machine under load answers late
                why = f"the machine lock gives no answer: {exc}"
            if not last:
                sleep(2)
        return why


def _passed(records: list[Record], host: str, commit: str) -> bool:
    return any(r.kind == KIND and not r.opaque and r.host == host and r.body.get("commit") == commit and r.body.get("result") == "pass"
               for r in records)


def run(session, root: Path) -> str | None:
    """Why this commit does not work here. It raises LedgerUnreachable when the ledger cannot be read or written."""
    commit, host, ledger = commit_of(session.home, root), session.host.host_id, session.host.ledger
    test = SelfTest(session, root)
    if commit is None or _passed(test._view.all_records(), host, commit):
        return None
    checks: tuple[Callable[[], str | None], ...] = (test.imports, test.reads, test.hook, test.lock)
    why = None
    for check in checks:
        try:
            why = check()
        except subprocess.TimeoutExpired:
            why = f"{check.__name__} took too long"
        except LedgerUnreachable:
            raise
        except Exception as exc:
            why = f"{check.__name__}: {type(exc).__name__}: {exc}"
        if why is not None:
            break
    # A pass that an earlier session could not push is pushed now, and not written twice.
    if why is not None or not _passed(ledger.records(host), host, commit):
        ledger.append(KIND, {"commit": commit, "platform": session.platform, "result": "pass" if why is None else "fail", "why": why or ""})
    outcome = ledger.push()
    if why is None and outcome is not PushOutcome.PUSHED:      # no fault of the commit, whatever it is
        raise LedgerUnreachable(f"the record of the self-test is not pushed: {outcome.value}")
    return why
