"""When a session is idle for good."""

from __future__ import annotations

# A session that finished its turn or that asks does nothing more by itself, and nobody
# is there to answer it.
IDLE_S, IDLE_STATES = 300, ("done", "blocked")


def idle_for(since: dict[str, float], token: str, state: str | None, now: float) -> float:
    """How long it has been seen idle without a break; a listing that says nothing is
    a break."""
    if state not in IDLE_STATES:
        since.pop(token, None)
        return 0.0
    return now - since.setdefault(token, now)
