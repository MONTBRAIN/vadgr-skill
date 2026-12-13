"""The agent's command line, as measured."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

_TIMEOUT_S = 120
_STARTED = re.compile(r"\bbackgrounded\W+([0-9a-f]{6,})\b")


@dataclass(frozen=True)
class Listed:
    id: str | None               # an interactive session has none
    session_id: str
    cwd: str
    kind: str
    pid: int | None
    state: str | None
    live: bool                   # in the plain listing, and not only in --all


class AgentCli:
    def __init__(self, run):
        self._run = run

    def _rows(self, *more: str) -> list[dict] | None:
        call = self._run(["claude", "agents", "--json", *more], _TIMEOUT_S)
        if call.code != 0:
            return None
        try:
            rows = json.loads(call.out)
        except (ValueError, RecursionError):
            return None
        if not isinstance(rows, list):
            return None
        for r in rows:
            if not isinstance(r, dict) or not all(isinstance(r.get(k), str) for k in ("cwd", "sessionId", "kind")):
                return None
            if type(r.get("pid")) not in (int, type(None)) or not isinstance(r.get("id"), (str, type(None))):
                return None
        return rows

    def listing(self) -> list[Listed] | None:
        """None proves nothing. The full listing is read first: a session that
        starts between the two calls then reads as live, never as ended."""
        everything = self._rows("--all")
        plain = self._rows()
        if everything is None or plain is None:
            return None
        live = {r["sessionId"] for r in plain}
        rows = {r["sessionId"]: r for r in [*everything, *plain]}
        return [Listed(r.get("id"), r["sessionId"], r["cwd"], r["kind"], r.get("pid"),
                       r["state"] if isinstance(r.get("state"), str) else None, r["sessionId"] in live)
                for r in rows.values()]

    def start(self, prompt: str, cwd: str, more: tuple[str, ...] = ()) -> tuple[str | None, str]:
        call = self._run(["claude", "--bg", "--permission-mode", "bypassPermissions", *more, prompt], _TIMEOUT_S, cwd=cwd)
        if call.code != 0:
            return None, call.why or "the session did not start"
        found = _STARTED.search(call.out)
        return (found.group(1), "") if found else (None, "the start gave no session id")

    def stop(self, sid: str) -> bool:
        return self._run(["claude", "stop", sid], _TIMEOUT_S).code == 0

    def log(self, sid: str) -> str:
        call = self._run(["claude", "logs", sid], _TIMEOUT_S)
        return call.out if call.code == 0 else ""
