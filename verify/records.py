"""The records of the ledger branch, the brake its conductors record, and the work item they move.

Hosts write these records and a verifying job reads them, so one reader reads every schema a live
host writes."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from oracle.brake import Brake, shown

SCHEMA = 1
# An item id, as the host's item gates take it and as a branch of an iteration names it.
ITEM_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")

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
        except (ValueError, RecursionError):        # too deep to read is one more line that cannot be read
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


def name_of(record: Record) -> str:
    """The name of an obligation or a request, by its content. A judgement that moves it to another host gives this name."""
    text = json.dumps([record.host, record.kind, record.body], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def parse_lines(text: str) -> list[Record]:
    """The records of one file. Only a newline ends a record: splitlines()
    also cuts at U+2028, U+2029 and U+0085, which JSON leaves raw."""
    return [Record.from_line(line) for line in text.split("\n") if line.strip()]


def in_order(records: list[Record]) -> list[Record]:
    """The oldest first. Those of one host keep the order of its file, whatever its clock did
    between them. A time only places them among those of the other hosts, and where a clock went
    back, the later record tells the time: the ones before it are no newer than that."""
    least: dict[str | None, str] = {}
    timed = []
    for r in reversed(records):
        at = r.at or ""
        least[r.host] = min(least.get(r.host, at), at)
        timed.append((least[r.host], r))
    return [r for _, r in sorted(reversed(timed), key=lambda one: one[0])]


# -- the brake that conductors record ---------------------------------------------------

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
    minors = b.get("minors") or ()
    if not isinstance(minors, (list, tuple)) or not all(isinstance(m, str) for m in minors):
        raise ValueError("the brake cannot be read: its minors are no list of text")
    return Brake(str(b.get("state")), b.get("tripped_at"), b.get("lifts_after"), tuple(minors))


def brake_shown(records: list, whole: bool = False) -> str:
    """The brake as status and level print it; one that cannot be read is said, and hides nothing else."""
    try:
        return shown(newest(records), whole)
    except ValueError:
        return "brake cannot be read"


# -- the work item ----------------------------------------------------------------------

STATES = ("planned", "designed", "implementing", "gated", "proving", "ready", "merged", "released", "closed", "blocked")
TRANSITIONS = {
    "planned": ("designed",), "designed": ("implementing",), "implementing": ("gated",),
    "gated": ("proving", "implementing"), "proving": ("ready", "implementing"), "ready": ("merged", "implementing"),
    "merged": ("released",), "released": ("closed",)}


@dataclass(frozen=True)
class Item:
    item: str
    epoch: int
    state: str
    head: str
    from_: str
    why: str
    phase: int
    iteration: int
    repo: str
    minor: str

    def body(self) -> dict:
        return {("from" if k == "from_" else k): v for k, v in asdict(self).items()}

    @classmethod
    def of(cls, body: dict) -> "Item":
        texts = all(isinstance(body.get(k), str) for k in ("item", "state", "head", "from", "why", "repo", "minor"))
        numbers = all(type(body.get(k)) is int for k in ("epoch", "phase", "iteration"))
        if not texts or not numbers or body["state"] not in STATES:
            raise ValueError(f"a record of {body.get('item')} cannot be read")
        return cls(body["item"], body["epoch"], body["state"], body["head"], body["from"], body["why"], body["phase"],
                   body["iteration"], body["repo"], body["minor"])


def current(records: list[Record], item: str) -> Item | None:
    newest: Item | None = None
    for r in records:
        if r.kind != "item" or r.opaque or r.body.get("item") != item:
            continue
        one = Item.of(r.body)
        if newest is None or one.epoch >= newest.epoch:
            newest = one
    return newest
