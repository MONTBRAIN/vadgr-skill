"""The record and lease formats of the ledger branch."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

SCHEMA = 1

# The records that only the lease holder may write. Each one
# raises the lease sequence in its own commit, so a deposed conductor's record
# conflicts on the lease file and is dropped on replay.
CONDUCTOR_KINDS = frozenset(
    {"assignment", "judgement", "retirement", "first-stale", "first-silent", "first-dead", "first-outside",
     "owner-finding", "owner-request", "owner-answer", "defect", "brake"}
)


_HOST_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]")
# Names Windows keeps for devices: no folder can have one.
_DEVICES = frozenset({"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))})


def is_host_id(text: object) -> bool:
    """A host id names a folder every platform can make: 3 to 40 lowercase
    letters, digits and inner hyphens, and no device name of Windows."""
    return isinstance(text, str) and _HOST_ID.fullmatch(text) is not None and text not in _DEVICES


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Record:
    id: str | None
    host: str | None
    kind: str | None
    at: str | None
    body: dict
    schema: int | None = SCHEMA
    opaque: bool = False
    raw: str | None = field(default=None, compare=False, repr=False)

    @classmethod
    def new(cls, host: str, kind: str, body: dict) -> "Record":
        return cls(id=f"{host}-{uuid.uuid4().hex}", host=host, kind=kind, at=_utc_now(), body=dict(body))

    def to_line(self) -> str:
        if self.opaque and self.raw is not None:
            return self.raw
        obj = {"schema": self.schema, "id": self.id, "host": self.host, "kind": self.kind,
               "at": self.at, "body": self.body}
        return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_line(cls, line: str) -> "Record":
        line = line.rstrip("\r\n")
        try:
            obj = json.loads(line)
        except ValueError:
            return cls._opaque(line, {})
        if not isinstance(obj, dict):
            return cls._opaque(line, {})
        known = (
            obj.get("schema") == SCHEMA
            and all(isinstance(obj.get(k), str) for k in ("id", "host", "kind", "at"))
            and isinstance(obj.get("body"), dict)
        )
        if not known:
            return cls._opaque(line, obj)
        return cls(id=obj["id"], host=obj["host"], kind=obj["kind"], at=obj["at"],
                   body=obj["body"], schema=SCHEMA, raw=line)

    @classmethod
    def _opaque(cls, line: str, obj: dict) -> "Record":
        def text(key):
            value = obj.get(key)
            return value if isinstance(value, str) else None

        body = obj.get("body") if isinstance(obj.get("body"), dict) else {}
        schema = obj.get("schema") if isinstance(obj.get("schema"), int) else None
        return cls(id=text("id"), host=text("host"), kind=text("kind"), at=text("at"),
                   body=body, schema=schema, opaque=True, raw=line)


def parse_lines(text: str) -> list[Record]:
    """The records of one file. Only a newline ends a record: splitlines()
    also cuts at U+2028, U+2029 and U+0085, which JSON leaves raw."""
    return [Record.from_line(line) for line in text.split("\n") if line.strip()]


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
        obj = json.loads(text)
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
