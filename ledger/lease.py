"""The conductor lease: the claim is a push, and every
conductor record raises the lease sequence in its own commit."""

from __future__ import annotations

import enum
from typing import Callable

from .records import CONDUCTOR_KINDS, Lease, Record
from .store import LEASE_FILE, Ledger, LedgerConflict, PushOutcome
from oracle.brake import Brake


class NotHolder(Exception):
    """The local lease does not name this host."""


class ClaimOutcome(enum.Enum):
    CLAIMED = "claimed"
    LOST = "lost"
    PENDING = "pending"
    UNEXPECTED_CONFLICT = "unexpected-conflict"


class RenewOutcome(enum.Enum):
    RENEWED = "renewed"
    LOST = "lost"
    PENDING = "pending"
    UNEXPECTED_CONFLICT = "unexpected-conflict"


def prepare_claim(ledger: Ledger, expected_fencing: int) -> bool:
    """Fetch, bring the local branch to the remote, and commit a claim on
    the fencing number the caller judged expired. False when the lease has
    moved since, which is a lost claim."""
    with ledger.lock:
        ledger.fetch()
        decided = ledger.merge_remote()
        if decided is PushOutcome.UNEXPECTED_CONFLICT:
            raise LedgerConflict("a conflict outside the lease file while preparing a claim")
        if decided is PushOutcome.LEASE_LOST:
            return False                    # the lease moved after the caller judged it
        current = ledger.lease()
        if (current.holder, current.fencing_number) == (ledger.host_id, expected_fencing + 1):
            return True                     # its own claim, local or landed: the push answers
        if current.fencing_number != expected_fencing:
            return False
        ledger.write_lease(current.next_claim(ledger.host_id))
        ledger.commit([LEASE_FILE], f"lease: claim {expected_fencing + 1} by {ledger.host_id}")
        return True


def claim(ledger: Ledger, expected_fencing: int) -> ClaimOutcome:
    with ledger.lock:
        try:
            if not prepare_claim(ledger, expected_fencing):
                return ClaimOutcome.LOST
        except LedgerConflict:
            return ClaimOutcome.UNEXPECTED_CONFLICT
        return {
            PushOutcome.PUSHED: ClaimOutcome.CLAIMED,
            PushOutcome.LEASE_LOST: ClaimOutcome.LOST,
            PushOutcome.PENDING: ClaimOutcome.PENDING,
            PushOutcome.UNEXPECTED_CONFLICT: ClaimOutcome.UNEXPECTED_CONFLICT,
        }[ledger.push()]


def write_renewal(ledger: Ledger) -> bool:
    with ledger.lock:
        current = ledger.lease()
        if current.holder != ledger.host_id:
            return False
        bumped = current.bumped()
        ledger.write_lease(bumped)
        ledger.commit([LEASE_FILE], f"lease: renew {bumped.fencing_number}.{bumped.sequence}")
        return True


def renew(ledger: Ledger, holder_clock: "HolderClock") -> RenewOutcome:
    with ledger.lock:
        if not write_renewal(ledger):
            return RenewOutcome.LOST
        began = holder_clock.now()          # observers count from when it lands, which is after this
        outcome = ledger.push()
        if outcome is PushOutcome.PUSHED:
            holder_clock.renewed(began)
        return {
            PushOutcome.PUSHED: RenewOutcome.RENEWED,
            PushOutcome.LEASE_LOST: RenewOutcome.LOST,
            PushOutcome.PENDING: RenewOutcome.PENDING,
            PushOutcome.UNEXPECTED_CONFLICT: RenewOutcome.UNEXPECTED_CONFLICT,
        }[outcome]


def write_conductor_record(ledger: Ledger, kind: str, body: dict) -> Record:
    if kind not in CONDUCTOR_KINDS:
        raise ValueError(f"{kind} is not a conductor record")
    with ledger.lock:
        current = ledger.lease()
        if current.holder != ledger.host_id:
            raise NotHolder(f"the lease names {current.holder}")
        bumped = current.bumped()
        # Its place in the lease orders it against every other conductor's, on no clock.
        record = Record.new(ledger.host_id, kind, {**body, "lease": [bumped.fencing_number, bumped.sequence]})
        ledger.write_line(record)
        ledger.write_lease(bumped)
        own = ledger.own_file().relative_to(ledger.clone).as_posix()
        ledger.commit([own, LEASE_FILE], f"{kind} {record.id}")
        return record


def place(record: Record) -> tuple[int, int]:
    """A conductor record's place in the lease, its fencing number then its sequence: the order
    of what conductors said, on no clock. One that names none comes first."""
    lease = record.body.get("lease") if not record.opaque else None
    whole = isinstance(lease, list) and len(lease) == 2 and all(type(n) is int for n in lease)
    return (lease[0], lease[1]) if whole else (-1, -1)


def newest(records: list) -> Brake | None:
    """The brake of the newest `brake` record, by its place in the lease."""
    rows = [r for r in records if r.kind == "brake" and not r.opaque]
    if not rows:
        return None
    b = max(rows, key=place).body
    return Brake(str(b.get("state")), b.get("tripped_at"), b.get("lifts_after"), tuple(b.get("minors") or ()))


def conductor_record(ledger: Ledger, kind: str, body: dict) -> PushOutcome:
    with ledger.lock:
        write_conductor_record(ledger, kind, body)
        return ledger.push()


class LeaseObserver:
    """Counts a lease's silence on this host's own monotonic clock
: expired only after a full window with no change."""

    def __init__(self, takeover_window_s: float, monotonic: Callable[[], float]):
        self.window = takeover_window_s
        self._monotonic = monotonic
        self._seen: tuple | None = None
        self._since = 0.0

    def observe(self, lease: Lease) -> None:
        key = (lease.holder, lease.fencing_number, lease.sequence, lease.duration_s)
        if key != self._seen:
            self._seen = key
            self._since = self._monotonic()

    def forget(self) -> None:
        """After a gap in the looking: what was not seen is not silence."""
        self._seen = None

    def expired(self) -> bool:
        return self._seen is not None and self._monotonic() - self._since >= self.window


class HolderClock:
    """The holder stops acting once the safety window has passed since its
    last pushed renewal. A new process has renewed nothing, so it may not
    act until one renewal succeeds."""

    def __init__(self, safety_window_s: float, monotonic: Callable[[], float]):
        self.window = safety_window_s
        self._monotonic = monotonic
        self._last: float | None = None

    def now(self) -> float:
        return self._monotonic()

    def renewed(self, at: float | None = None) -> None:
        """at is the time read before the push began; a push can land long
        before it returns."""
        self._last = self._monotonic() if at is None else at

    def may_act(self) -> bool:
        return self._last is not None and self._monotonic() - self._last < self.window
