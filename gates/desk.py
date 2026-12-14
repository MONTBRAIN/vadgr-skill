"""What every gate shares: the session that asks, the ledger read now, the epoch that this
host holds, and the record of the result."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from commands.host import Host
from commands.machine_lock import host_platform
from commands.view import LedgerView
from ledger.store import PushOutcome
from supervisor.config import read_config
from supervisor.state import State
from supervisor.tokens import main_problem
from supervisor.worktrees import holds, refreshed


class Refused(Exception):
    """The gate says no, and that is recorded."""


class Unjudged(Exception):
    """Nothing can be said, so nothing is recorded."""


class Desk:
    def __init__(self, home: Path, host: Host, nonce: str, token: str):
        config = read_config(home)
        if config is None:
            raise Unjudged("the supervisor's configuration cannot be read")
        why = main_problem(home, host_platform(), nonce, token)
        if why is not None:
            raise Unjudged(why)
        self.home, self.host, self.config, self.nonce, self.token = Path(home), host, config, nonce, token
        self.state = State(home)
        self.view = LedgerView(host.ledger.clone, control_branch=config.control_branch)

    def refresh(self) -> None:
        why = refreshed(self.view)
        if why is not None:
            raise Unjudged(why)

    def halted(self) -> None:
        """Asked before something leaves this host outside the runner of the effects."""
        self.refresh()
        halt = self.view.halted()
        if halt is not None:
            raise Unjudged(f"HALT by {halt.who}: {halt.why}")

    def mine(self, item: str, epoch: int) -> None:
        if not holds(self.view, self.host.host_id, item, epoch):
            raise Unjudged(f"this host does not hold epoch {epoch} of {item}")

    def append(self, *records: tuple[str, dict]) -> None:
        for kind, body in records:
            self.host.ledger.append(kind, body)
        if self.host.ledger.push() is not PushOutcome.PUSHED:
            raise Unjudged("the ledger push is pending")

    def judged(self, item: str, epoch: int, gate: str, head: str, decide: Callable[[], str],
               more: Callable[[], dict] = dict, day: str = "") -> dict:
        """`more` is what the record also says, read after the decision. With `day`, an answer equal
        to this host's newest one of that day is not recorded again."""
        try:
            result, why = "pass", decide()
        except Refused as exc:
            result, why = "refused", str(exc)
        body = {"item": item, "epoch": epoch, "gate": gate, "head": head, "result": result, "why": why, **more()}
        if not day or not self._said(body, day):
            self.append(("gate", body))
        return {"result": result, "why": why, "head": head}

    def _said(self, body: dict, day: str) -> bool:
        before = [r for r in self.host.ledger.records(self.host.host_id) if r.kind == "gate" and not r.opaque
                  and all(r.body.get(k) == body[k] for k in ("item", "epoch", "gate", "head"))]
        return bool(before) and before[-1].body == body and (before[-1].at or "")[:10] == day
