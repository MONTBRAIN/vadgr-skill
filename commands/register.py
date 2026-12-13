"""Setup step 9: the host's heartbeat ref and its records in the ledger."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Sequence

from commands.clones import discard, throwaway
from ledger import gitcmd
from ledger.store import Ledger, PushOutcome

_GIT_TIMEOUT_S = 120
STATES = ("admitted", "waiting", "not a host")


def heartbeat(url: str, host_id: str, phase: str, reason: str, *, nonce: str = "", until: str | None = None,
              more: dict | None = None) -> str | None:
    """Force-update this host's own ref with one commit that has no parent, so
    beats grow no history."""
    repo = None
    try:
        repo = throwaway(host_id)
        beat = {**(more or {}), "schema": 1, "host": host_id, "phase": phase, "reason": reason,
                "nonce": nonce, "until": until, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        (repo / "heartbeat.json").write_text(json.dumps(beat) + "\n", encoding="utf-8", newline="\n")
        gitcmd.run(repo, "add", "--", "heartbeat.json", timeout=_GIT_TIMEOUT_S)
        gitcmd.run(repo, "commit", "-q", "-m", "heartbeat", timeout=_GIT_TIMEOUT_S)
        gitcmd.run(repo, "push", "-q", url, f"+HEAD:refs/vadgr/heartbeat/{host_id}", timeout=_GIT_TIMEOUT_S)
        return None
    except (gitcmd.GitError, OSError) as exc:
        return f"the heartbeat cannot be pushed: {exc}"
    finally:
        if repo is not None:
            discard(repo)


def register(ledger: Ledger, state: str, reason: str, steps: list[dict], answers: Sequence[str] = ()) -> str | None:
    """Record the setup state and the results of the steps, each only when it
    differs from this host's latest one. `answers` are the ids of what put the host out before
    this admission."""
    if state not in STATES:
        raise ValueError(f"{state} is not a setup state")
    wanted = {"setup-steps": {"steps": steps}, "setup": {"state": state, "reason": reason, **({"answers": list(answers)} if answers else {})}}
    latest = {r.kind: r.body for r in ledger.records(ledger.host_id) if not r.opaque}
    for kind, body in wanted.items():
        if latest.get(kind) != body:
            ledger.append(kind, body)
    outcome = ledger.push()
    if outcome is PushOutcome.LEASE_LOST:
        # The rebuild kept these records; they only need the push again.
        outcome = ledger.push()
    return None if outcome is PushOutcome.PUSHED else f"the ledger push is {outcome.value}"
