"""The lease format of the ledger branch, and the records only the lease holder may write. The
record format is set one's, in verify/records.py."""

from __future__ import annotations

import json
from dataclasses import dataclass

from verify.records import SCHEMA, Record, is_host_id, parse_lines  # noqa: F401  read by callers

# The records that only the lease holder may write. Each one
# raises the lease sequence in its own commit, so a deposed conductor's record
# conflicts on the lease file and is dropped on replay.
CONDUCTOR_KINDS = frozenset(
    {"assignment", "judgement", "retirement", "first-stale", "first-silent", "first-dead", "first-outside",
     "owner-finding", "owner-request", "owner-answer", "defect", "brake"}
)


@dataclass(frozen=True)
class Lease:
    holder: str
    fencing_number: int
    sequence: int
    duration_s: int
    role: str = "conductor"
    schema: int = SCHEMA

    def to_json(self) -> str:
        obj = {"schema": self.schema, "role": self.role, "holder": self.holder,
               "fencing_number": self.fencing_number, "sequence": self.sequence,
               "duration_s": self.duration_s}
        # One line: two different leases differ on their only line, so any merge,
        # the ledger's by path or a person's plain git merge, conflicts on them.
        return json.dumps(obj, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "Lease":
        try:
            obj = json.loads(text)
        except RecursionError as exc:            # every reader takes a ValueError as a lease it cannot read
            raise ValueError("lease.json is too deep to read") from exc
        if not isinstance(obj, dict):
            raise ValueError("lease.json is not an object")
        for key, kind in (("holder", str), ("role", str)):
            if not isinstance(obj.get(key), kind):
                raise ValueError(f"lease.json: {key} is not a {kind.__name__}")
        for key in ("schema", "fencing_number", "sequence", "duration_s"):
            if type(obj.get(key)) is not int:
                raise ValueError(f"lease.json: {key} is not an integer")
        return cls(holder=obj["holder"], fencing_number=obj["fencing_number"], sequence=obj["sequence"],
                   duration_s=obj["duration_s"], role=obj["role"], schema=obj["schema"])

    def next_claim(self, host: str) -> "Lease":
        return Lease(holder=host, fencing_number=self.fencing_number + 1, sequence=0,
                     duration_s=self.duration_s, role=self.role, schema=self.schema)

    def bumped(self) -> "Lease":
        return Lease(holder=self.holder, fencing_number=self.fencing_number, sequence=self.sequence + 1,
                     duration_s=self.duration_s, role=self.role, schema=self.schema)
