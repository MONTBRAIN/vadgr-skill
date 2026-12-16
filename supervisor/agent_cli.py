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
    session_id: str | None       # listed only when set
    cwd: str
    kind: str
    pid: int | None
    state: str | None
    live: bool                   # in the plain listing, and not only in --all


class AgentCli:
    """Every call is made alone: the call that finds no background service starts one, which must outlive it."""

    def __init__(self, run):
        self._run = run

    def _call(self, args: list[str], cwd: str | None = None):
        return self._run(args, _TIMEOUT_S, cwd=cwd, alone=True)

    def _rows(self, *more: str) -> list[dict] | None:
        call = self._call(["claude", "agents", "--json", *more])
        if call.code != 0:
            return None
        try:
            rows = json.loads(call.out)
        except (ValueError, RecursionError):
            return None
        if not isinstance(rows, list):
            return None
        for r in rows:
            if not isinstance(r, dict) or not all(isinstance(r.get(k), str) for k in ("cwd", "kind")):
                return None
            if (type(r.get("pid")) not in (int, type(None))
                    or not all(isinstance(r.get(k), (str, type(None))) for k in ("id", "sessionId"))):
                return None
        # The documents list `sessionId` only when set; a row with no name and no process cannot be acted on.
        return [r for r in rows if r.get("sessionId") or r.get("id") or r.get("pid") is not None]

    def listing(self) -> list[Listed] | None:
        """None proves nothing. The full listing is read first: a session that
        starts between the two calls then reads as live, never as ended."""
        everything = self._rows("--all")
        plain = self._rows()
        if everything is None or plain is None:
            return None
        def key(r: dict) -> tuple:
            # The id first: one session can be listed without its session id by one call and with it by the next.
            return (("id", r["id"]) if r.get("id") else ("session", r["sessionId"]) if r.get("sessionId")
                    else ("pid", r["pid"]))

        live = {key(r) for r in plain}
        rows = {key(r): r for r in [*everything, *plain]}
        return [Listed(r.get("id"), r.get("sessionId"), r["cwd"], r["kind"], r.get("pid"),
                       r["state"] if isinstance(r.get("state"), str) else None, k in live)
                for k, r in rows.items()]

    def start(self, prompt: str, cwd: str, more: tuple[str, ...] = ()) -> tuple[str | None, str, bool]:
        """The id, why there is none, and whether the command line refused: a call that gave no answer, or that
        succeeded with no id that can be read, may still have started the session."""
        call = self._call(["claude", "--bg", "--permission-mode", "bypassPermissions", *more, prompt], cwd=cwd)
        if call.code != 0:
            return None, call.why or "the session did not start", call.code is not None
        found = _STARTED.search(call.out)
        return (found.group(1), "", False) if found else (None, "the start gave no session id", False)

    def stop(self, sid: str) -> bool:
        return self._call(["claude", "stop", sid]).code == 0

    def log(self, sid: str) -> str:
        call = self._call(["claude", "logs", sid])
        return call.out if call.code == 0 else ""
