"""/vadgr status: the work as the ledger records it, for a phone screen. It
probes nothing, so it runs from any clone."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import expiry, screen  # noqa: E402
from commands.level import ceiling_words  # noqa: E402
from commands.view import Halt  # noqa: E402
from gates.lessons import still_open  # noqa: E402
from gates.reviewed import lines as review_lines  # noqa: E402
from supervisor import hosted  # noqa: E402
from ledger.control import CEILING, ceiling_of  # noqa: E402
from ledger.records import Record  # noqa: E402
from ledger.lease import newest, place  # noqa: E402
from oracle.brake import shown  # noqa: E402
from phone.said import holder_words, newest as said_newest  # noqa: E402
from phone.use import bridge_host  # noqa: E402
from supervisor.preflight import held_stop  # noqa: E402

_SETUP_STATES = ("admitted", "waiting", "not a host")
_NEEDS_SHOWN = 4
_REVIEWS_SHOWN = 3


@dataclass(frozen=True)
class HostStatus:
    host_id: str
    machine_id: str
    state: str
    reason: str
    age: tuple[int | None, bool]
    conductor: bool


@dataclass(frozen=True)
class Status:
    halt: Halt | None
    hosts: list[HostStatus] | None   # None with no valid host map
    needs: list[str] = field(default_factory=list)
    stops: list[str] = field(default_factory=list)
    spend: str | None = None
    phone: str | None = None
    ceiling: str | None = None
    lessons: str | None = None
    reviews: list[str] = field(default_factory=list)


def _setup(records: list[Record]) -> tuple[str, str]:
    for record in reversed(records):
        if record.kind != "setup" or record.opaque:
            continue
        state, reason = record.body.get("state"), record.body.get("reason")
        if state not in _SETUP_STATES:
            return "unknown", ""
        return state, reason if isinstance(reason, str) and state != "admitted" else ""
    return "not set up", ""


def _ends(records: list[Record], lead_s: int, now) -> list[tuple[str, int | None]]:
    for record in reversed(records):
        if record.kind == "expiry" and not record.opaque:
            return expiry.due(record.body, lead_s, now)
    return []


def _stops(host_id: str, records: list[Record], now) -> list[str]:
    out = []
    for kind, word in (("owner", "STOPPED"), ("budget", "BUDGET")):
        held = held_stop(records, kind, now)
        if held is not None:
            reason = held.get("reason")
            out.append(f"{word} {screen.short(host_id)} {reason if isinstance(reason, str) else ''}".rstrip())
    return out


def _spent(records: list[Record]) -> tuple[str, float, float] | None:
    for record in reversed(records):
        if record.kind == "spend" and not record.opaque:
            day, usd, ceiling = (record.body.get(k) for k in ("day", "usd", "ceiling"))
            numbers = all(type(n) in (int, float) for n in (usd, ceiling))
            return (day, usd, ceiling) if isinstance(day, str) and numbers else None
    return None


def _spend_line(spent: list[tuple[str, float, float] | None], reviews: float = 0.0) -> str | None:
    """The hosts and the reviews together, against the hosts' ceilings: the reviews run on another login."""
    known = [s for s in spent if s is not None]
    if not known:
        return None
    today = max(day for day, _, _ in known)
    ceiling = max(c for _, _, c in known)
    total = sum(usd for day, usd, _ in known if day == today)
    line = f"spend ${total + reviews:.0f}/${sum(s[2] if s is not None else ceiling for s in spent):.0f} today"
    return line + (f", ${reviews:.0f} reviews" if reviews else "")


def _end_text(days: int | None) -> str:
    if days is None:
        return "end unknown"
    if days < 0:
        return "ended"
    return f"ends {days}d" if days else "ends today"


def gather(view) -> Status:
    host_map, lease, now = view.host_map(), view.lease(), view.now()
    if host_map is None:
        return Status(view.halted(), None)
    hosts, ends, stops, spent = [], [], [], []
    for h in host_map["hosts"]:
        records = view.records(h["host_id"])
        state, reason = _setup(records)
        stops += _stops(h["host_id"], records, now)
        spent.append(_spent(records))
        ends += [(days, f"{screen.short(h['host_id'])} {name} {_end_text(days)}")
                 for name, days in _ends(records, view.expiry_lead_s(), now)]
        hosts.append(HostStatus(h["host_id"], h["machine_id"], state, reason, screen.age_of(records, now),
                                lease is not None and lease.holder == h["host_id"]))
    # The soonest first, and what nobody could read last.
    ends.sort(key=lambda e: (e[0] is None, e[0] or 0))
    needs, phone = _phone_says(view, host_map, now)
    # The brake of the newest record; "-" says the oracle has never computed one.
    ceiling = f"{ceiling_words(ceiling_of(view.control_text(CEILING)))}, {shown(newest(view.all_records()))}"
    return Status(view.halted(), hosts, needs + [line for _, line in ends] + _fleet_says(view, host_map), stops,
                  _spend_line(spent, hosted.reviews_usd(view.all_records(), now.strftime("%Y-%m-%d"))), phone, ceiling, f"lessons open: {len(still_open(view.all_records()))}",
                  hosted.lines(view.all_records()) + review_lines(view.all_records(), now.strftime("%Y-%m-%d")))


def _phone_says(view, host_map: dict, now) -> tuple[list[str], str | None]:
    """What the bridge host last said of the phone: who holds it, or the hand it needs."""
    body = said_newest(view, host_map)
    if body is None:
        return [], None
    if body.get("reachable") is not True:
        why = body.get("why") if isinstance(body.get("why"), str) and body.get("why") else "it cannot be reached"
        said = [r for r in view.records(bridge_host(host_map)["host_id"]) if r.kind == "phone" and not r.opaque]
        age, _ = screen.age_of(said[-1:], now)
        return [f"phone: {why}" + (f" {screen.ago(age)}" if age is not None else "")], None
    return [], f"phone {holder_words(body, screen.short)}"


def _fleet_says(view, host_map: dict) -> list[str]:
    """The newest lines that the conductor wrote for the owner, by the lease."""
    told = [r for h in host_map["hosts"] for r in view.records(h["host_id"])
            if r.kind == "judgement" and not r.opaque and r.body.get("what") == "needs-you"]
    newest = max(told, key=place, default=None)
    lines = newest.body.get("lines") if newest is not None else []
    return [line for line in lines if isinstance(line, str)] if isinstance(lines, list) else []


def _host_line(h: HostStatus) -> str:
    mark = " [C]" if h.conductor else ""
    name = screen.short(h.host_id).ljust(screen.NAME_WIDTH)
    return f"{name} {h.state} {screen.age_text([h.age])} {h.machine_id}{mark} {h.reason}".rstrip()


def _machine_lines(hosts: list[HostStatus]) -> list[str]:
    machines: dict[str, list[HostStatus]] = {}
    for h in hosts:
        machines.setdefault(h.machine_id, []).append(h)
    lines = []
    for machine, members in machines.items():
        admitted = sum(h.state == "admitted" for h in members)
        mark = " [C]" if any(h.conductor for h in members) else ""
        age = screen.age_text([h.age for h in members])
        lines.append(f"{machine} {len(members)} hosts, {admitted} admitted, {age}{mark}")
    return lines


def render(status: Status, width: int = screen.WIDTH, height: int = screen.HEIGHT) -> list[str]:
    head = screen.halt_lines(status.halt) + status.stops
    if status.needs:
        more = len(status.needs) - _NEEDS_SHOWN
        head += [f"NEEDS YOU: {len(status.needs)}", *status.needs[:_NEEDS_SHOWN], *([f"+{more} more"] if more > 0 else [])]
    if status.hosts is None:
        return screen.fit(head + ["no valid host map"], width)
    tail = screen.cut(status.reviews, _REVIEWS_SHOWN, "reviews")
    tail += [line for line in (status.phone, status.ceiling, status.spend, status.lessons) if line is not None]
    room = height - len(head) - len(tail)
    body = [_host_line(h) for h in status.hosts]
    if len(body) > room:
        body = screen.cut(_machine_lines(status.hosts), room, "machines")
    return screen.fit(head + body + tail, width)


def _show(view, height: int) -> tuple[list[str], bool]:
    status = gather(view)
    return render(status, height=height), status.hosts is not None


def _lessons(view, height: int) -> tuple[list[str], bool]:
    left = still_open(view.all_records())
    rows = [f"{x.get('lesson')} {' '.join(str(x.get('observation', '')).split())}" for x in left]
    return screen.fit([f"lessons open: {len(left)}", *screen.cut(rows, height - 1, "lessons")], screen.WIDTH), True


def main(argv: list[str]) -> int:
    lessons = "--lessons" in argv
    return screen.run_command("/vadgr status", [a for a in argv if a != "--lessons"], _lessons if lessons else _show)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
