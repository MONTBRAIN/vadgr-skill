"""What the bridge host says of the phone in the ledger, so that `status` and `network` can tell
who holds it and the hand it needs. It names a host and a cell, never a session
token, a nonce or the device serial."""

from __future__ import annotations

from typing import Callable

from phone.arbiter import device  # noqa: F401  the one device, which the arbiter reads too
from phone.use import bridge_host


def say(device: Callable[[], tuple[str | None, str]], holder: Callable[[], dict | None], said: Callable[[], dict | None],
        record: Callable[[dict], None]) -> None:
    """A `phone` record when who holds the phone, or whether it is reached, changes."""
    serial, why = device()
    held = holder()
    body = {"holder": None if held is None else {"host": held.get("host"), "cell": held.get("cell")},
            "reachable": serial is not None, "why": "" if serial is not None else why}
    if said() != body:
        record(body)


def chore(host_id: str, host_map: Callable[[], dict | None], holder: Callable[[], dict | None],
          device: Callable[[], tuple[str | None, str]], said: Callable[[], dict | None],
          record: Callable[[dict], None]) -> Callable[[], str | None]:
    """Run by every supervisor; only the bridge host says anything."""
    def step() -> str | None:
        obj = host_map()
        bridge = bridge_host(obj) if obj else None
        if bridge is not None and bridge["host_id"] == host_id:
            say(device, holder, said, record)
        return None
    return step


def newest(view, host_map: dict) -> dict | None:
    """The newest `phone` record body of the bridge host."""
    bridge = bridge_host(host_map)
    if bridge is None:
        return None
    records = [r for r in view.records(bridge["host_id"]) if r.kind == "phone" and not r.opaque]
    return records[-1].body if records and isinstance(records[-1].body, dict) else None


def holder_words(body: dict, short) -> str:
    holder = body.get("holder")
    if isinstance(holder, dict) and isinstance(holder.get("host"), str):
        cell = holder.get("cell") if isinstance(holder.get("cell"), str) else ""
        return f"held {short(holder['host'])} {cell}".rstrip()
    return "free"
