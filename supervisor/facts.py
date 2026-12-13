"""The facts of the preflight, as this host reads them."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from commands import probes
from commands.gone import ENABLED_FILE, why_out
from commands.probes import Probe, run_tool
from commands.view import LedgerView
from ledger.records import Record
from ledger.store import Ledger
from supervisor.preflight import Inputs, read_model, read_quota


def own_records(home: Path, host_id: str) -> list[Record]:
    """From this host's own clone, where a stop holds before any push."""
    if not (home / "ledger" / ".git").exists():
        raise FileNotFoundError("there is no ledger clone")
    return Ledger(home / "ledger", host_id, "").records(host_id)


def inputs(home: Path, host_id: str, control_branch: str, *, run: probes.Run = run_tool,
           model: Callable[[], Probe] = read_model, agent: Callable[[], Probe] | None = None) -> Inputs:
    home = Path(home)
    view = LedgerView(home / "ledger", control_branch=control_branch)
    return Inputs(
        host_id=host_id, refresh=view.refresh, host_map=view.host_map,
        enabled=lambda: (home / ENABLED_FILE).exists(), halted=view.halted,
        records=lambda host: own_records(home, host), quota=lambda: read_quota(run), model=model,
        agent=agent or (lambda: probes.agent(run)), now=lambda: datetime.now(timezone.utc),
        out=lambda: why_out(None, view.with_own(Ledger(home / "ledger", host_id, "")), host_id))
