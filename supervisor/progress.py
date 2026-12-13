"""Whether the conductor's agent shows progress.
Every age is read on the monotonic clock."""

from __future__ import annotations

from dataclasses import dataclass

# The only declared durations that hold the role.
_DECLARED = ("own-build", "child-pass")


@dataclass(frozen=True)
class Facts:
    state_change_age_s: float | None    # of the newest record that changed a state
    declared_left_s: float | None       # of the conductor's declared duration
    declared_kind: str
    assignable: bool                    # work exists that could be assigned now
    unassigned_at_tick: bool            # and the last completed tick left it
    tick_age_s: float | None            # of the last completed tick
    out: bool = False                   # retired, off the host map or not enabled


def shows_progress(facts: Facts, stuck_s: float) -> bool:
    if facts.out or facts.unassigned_at_tick:
        return False
    if facts.state_change_age_s is not None and facts.state_change_age_s <= stuck_s:
        return True
    if facts.declared_kind in _DECLARED and facts.declared_left_s is not None and facts.declared_left_s > 0:
        return True
    # With nothing to assign, an idle conductor keeps the role by its ticks.
    return not facts.assignable and facts.tick_age_s is not None and facts.tick_age_s <= stuck_s
