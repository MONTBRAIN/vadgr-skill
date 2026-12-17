"""/vadgr status: the work as the ledger records it, for a phone screen. It
probes nothing, so it runs from any clone."""

from __future__ import annotations

import argparse
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import expiry, screen, told, work  # noqa: E402
from commands.gone import retired  # noqa: E402
from commands.level import ceiling_words  # noqa: E402
from commands.view import Halt  # noqa: E402
from commands.views import blocked, item_words, named_thing, owed_line, owed_rows, owes_in, told_head  # noqa: E402
from gates.lessons import still_open  # noqa: E402
from gates.reviewed import lines as review_lines  # noqa: E402
from supervisor import blocked as waiting, hosted  # noqa: E402
from ledger.control import CEILING, ceiling_of  # noqa: E402
from ledger.records import Record  # noqa: E402
from verify.records import brake_shown  # noqa: E402
from phone.said import holder_words, newest as said_newest  # noqa: E402
from phone.use import bridge_host  # noqa: E402
from supervisor.meter import is_usd  # noqa: E402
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
    word: str | None = None          # how an admitted one is
    does: str = ""

    def line(self) -> str:
        # The mark comes first, where the width never cuts it.
        mark = "[C] " if self.conductor else ""
        name, says = screen.short(self.host_id).ljust(screen.NAME_WIDTH), self.word or self.state
        return f"{name} {mark}{says} {screen.age_text([self.age])} {self.machine_id} {self.does or self.reason}".rstrip()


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
    works: list[work.Work] = field(default_factory=list)
    owed: list[work.Owed] = field(default_factory=list)
    unreadable_items: list[str] = field(default_factory=list)
    unreadable_owed: list[str] = field(default_factory=list)
    stops_of: dict[str, list[str]] = field(default_factory=dict)
    spent_of: dict[str, tuple[str, float, float] | None] = field(default_factory=dict)
    told_of: dict[str, list[dict]] = field(default_factory=dict)
    end_of: dict[str, dict] = field(default_factory=dict)          # the last end of a session that was not planned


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


_STOP_WORDS = {"owner": "STOPPED", "budget": "BUDGET", "usage-limit": "LIMIT", "cannot-start": "NO START", "not-enabled": "NOT ENABLED"}


def _stops(host_id: str, records: list[Record], now, is_in: bool) -> list[str]:
    """`is_in`: admitted and not retired. Of any other host its own line says why it is not enabled."""
    out = []
    for kind, word in _STOP_WORDS.items():
        held = held_stop(records, kind, now) if is_in or kind != "not-enabled" else None
        if held is not None:
            reason = held.get("reason")
            out.append(f"{word} {screen.short(host_id)} {reason if isinstance(reason, str) else ''}".rstrip())
    return out


def _spent(records: list[Record]) -> tuple[str, float, float] | None:
    for record in reversed(records):
        if record.kind == "spend" and not record.opaque:
            day, usd, ceiling = (record.body.get(k) for k in ("day", "usd", "ceiling"))
            return (day, usd, ceiling) if isinstance(day, str) and is_usd(usd) and is_usd(ceiling) else None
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


def _does(host_id: str, works: list[work.Work], owed: list[work.Owed]) -> str:
    """The item that it holds, or else the cells that it still runs."""
    holds = [w for w in works if w.host == host_id]
    if holds:
        return holds[0].state + (f" +{len(holds) - 1}" if len(holds) > 1 else "")
    asked = [o for o in owed if o.host == host_id and o.what == "cells"]
    left, of = sum(o.left for o in asked), sum(o.of for o in asked)
    return f"cells {of - left}/{of}" if left else ""


def gather(view) -> Status:
    host_map, lease, now = view.host_map(), view.lease(), view.now()
    everything = view.all_records()
    works, unreadable_items = work.works(everything, now)
    owed, unreadable_owed = work.owed(everything, [h["host_id"] for h in (host_map or {"hosts": []})["hosts"]])
    if host_map is None:
        return Status(view.halted(), None, view.control_problems(), works=works, unreadable_items=unreadable_items, unreadable_owed=unreadable_owed)
    holder, constants = lease.holder if lease is not None else None, view.constants()
    hosts, ends, stops_of, spent_of, told_of, end_of, gone = [], [], {}, {}, {}, {}, retired(everything)
    for h in host_map["hosts"]:
        records = view.records(h["host_id"])
        state, reason = ("retired", "") if h["host_id"] in gone else _setup(records)
        stops_of[h["host_id"]], spent_of[h["host_id"]] = _stops(h["host_id"], records, now, state == "admitted") if h["host_id"] not in gone else [], _spent(records)
        if h["host_id"] not in gone:             # nobody can end a stop, a report or a date of a retired host
            told_of[h["host_id"]] = [_told(r, now) for r in told.shown(records, now)]
            end_of.update({h["host_id"]: _told(r, now) for r in records if r.kind == "session-end" and not r.opaque})
            ends += [(days, f"{screen.short(h['host_id'])} {name} {_end_text(days)}")
                     for name, days in _ends(records, view.expiry_lead_s(), now)]
        how = (work.word(everything, h["host_id"], holder, now, constants), _does(h["host_id"], works, owed)) \
            if state == "admitted" else (None, "")
        hosts.append(HostStatus(h["host_id"], h["machine_id"], state, reason, screen.age_of(records, now), holder == h["host_id"], *how))
    # The soonest first, and what nobody could read last.
    ends.sort(key=lambda e: (e[0] is None, e[0] or 0))
    needs, phone = _phone_says(view, host_map, now)
    needs += _waits(everything, works) + _approvals(everything, works)
    # The brake of the newest record; "-" says the oracle has never computed one.
    ceiling, today = f"{ceiling_words(ceiling_of(view.control_text(CEILING)))}, {brake_shown(everything)}", now.strftime("%Y-%m-%d")
    return Status(view.halted(), hosts, view.control_problems() + needs + told.for_owner(everything, [h["host_id"] for h in host_map["hosts"]]) + [line for _, line in ends],
                  [line for lines in stops_of.values() for line in lines],
                  _spend_line(list(spent_of.values()), hosted.reviews_usd(everything, today)), phone, ceiling,
                  f"lessons open: {len(still_open(everything))}", hosted.lines(everything) + review_lines(everything, today),
                  works, owed, unreadable_items, unreadable_owed, stops_of, spent_of, told_of, end_of)


def _told(record: Record, now) -> dict:
    said = ", ".join(str(record.body[k]) for k in ("why", "reason") if record.body.get(k))
    return {"condition": record.body.get("condition"), "age_s": screen.age_of([record], now)[0], "lasts": "state" in record.body, "why": said}


def _told_line(told_of: dict[str, list[dict]]) -> list[str]:
    """How many there are, and the one that lasts longest, or else the newest."""
    rows = [(t, host) for host, rows in told_of.items() for t in rows]
    if not rows:
        return []
    t, host = min(rows, key=lambda row: (row[0]["age_s"] or 0) * (-1 if row[0]["lasts"] else 1))
    return [f"reports: {len(rows)}, {screen.short(host)} {told_head(t)}"]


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


def _waits(records: list[Record], works: list[work.Work]) -> list[str]:
    """What waits for a hand that only the owner has. Nobody can end one of a retired host."""
    name_of, gone = {w.item: item_words(w)[0] for w in works}, retired(records)
    return [f"{name_of.get(row.item, row.item)}{f' {row.cell}' if row.cell else ''}: {row.why}"
            for row in waiting.blocked(records) if row.owner and row.host not in gone]


_APPROVALS = {"owner-design": "designed", "owner-merge": "ready"}        # each gate of the owner's approval, and its state


def _approvals(records: list[Record], works: list[work.Work]) -> list[str]:
    """The pull requests that the newest look of an item's holder found with no approval of the owner."""
    looks = [r for r in records if r.kind == "gate" and not r.opaque and r.body.get("gate") in (*_APPROVALS,)]
    found = []
    for w in works:
        said = next((r.body for r in reversed(looks) if (r.host, r.body.get("item")) == (w.host, w.item)), {})
        waits = said.get("waits")
        # The item keeps the head that its design had first, and the design gets new ones until it is approved.
        head = w.head if w.state == "designed" else said.get("head")
        if (said.get("epoch"), head, _APPROVALS.get(said.get("gate"))) == (w.epoch, w.head, w.state) \
                and isinstance(waits, list) and waits and all(isinstance(one, str) for one in waits):
            found.append(f"{item_words(w)[0]}: approve {', '.join(one.rpartition('/')[2] for one in waits)}")
    return found


def _machine_lines(hosts: list[HostStatus]) -> list[str]:
    machines: dict[str, list[HostStatus]] = {}
    for h in hosts:
        machines.setdefault(h.machine_id, []).append(h)
    lines = []
    for machine, members in machines.items():
        admitted = sum(h.state == "admitted" for h in members)
        mark = " [C]" if any(h.conductor for h in members) else ""
        age = screen.age_text([h.age for h in members])
        down = sum(h.word in work.DOWN for h in members)
        lines.append(f"{machine} {len(members)} hosts, {admitted} admitted, {f'{down} down, ' if down else ''}{age}{mark}")
    return lines


def _count(items: list[work.Work], unreadable: int) -> str:
    """What the items that are left out are, so that a blocked one is never hidden."""
    total, stuck = len(items) + unreadable, sum(w.state == "blocked" for w in items)
    return f"{total} item{'' if total == 1 else 's'}" + (f", {stuck} blocked" if stuck else "") \
        + (f", {unreadable} unreadable" if unreadable else "")


def _unreadable(line: str) -> str:
    return screen.fitted(line.removesuffix(" unreadable"), "unreadable")


def _item_rows(status: Status) -> list[tuple[str, work.Work | None, bool]]:
    """Each line, its item, and whether it is a heading alone."""
    rows, iteration = [(_unreadable(line), None, False) for line in status.unreadable_items], None
    for w in status.works:
        if w.iteration != iteration:
            iteration = w.iteration
            rows.append((f"iter {iteration}", None, True))
        rows.append((screen.fitted(*item_words(w)) + (f" {w.why}" if w.state == "blocked" and w.why else ""), w, False))
    return rows


def _item_lines(status: Status, room: int) -> list[str]:
    rows = _item_rows(status)
    if len(rows) <= room:
        return [line for line, _, _ in rows]
    kept = rows[:room - 1]
    while kept and kept[-1][2]:
        kept.pop()                       # a heading says nothing with no item under it
    if not kept:
        return [_count(status.works, len(status.unreadable_items))]
    left = [row for row in rows[len(kept):] if not row[2]]
    return [line for line, _, _ in kept] + [f"+{_count([w for _, w, _ in left if w is not None], sum(w is None for _, w, _ in left))}"]


def _owed_lines(status: Status, one: bool) -> list[str]:
    holder = {w.item: w.host for w in status.works}
    # The line of its item says what the holder still does.
    rows = owed_rows([o for o in status.owed if holder.get(o.item) != o.host])
    lines = [_unreadable(line) for line in status.unreadable_owed] + [owed_line(r) for r in rows]
    if not one or len(lines) < 2:
        return lines
    hosts, unreadable = len({r[0].host for r in rows}), len(status.unreadable_owed)
    said = [f"{hosts} host{'' if hosts == 1 else 's'}"] if hosts else []
    return ["owes: " + ", ".join(said + ([f"{unreadable} unreadable"] if unreadable else []))]


def _body(status: Status, room: int) -> list[str]:
    """The items, the hosts and what they owe, in that room. Each keeps one line."""
    items, hosts, owed = _item_lines(status, 10**6), [h.line() for h in status.hosts], _owed_lines(status, False)
    if len(items) + len(hosts) + len(owed) > room:
        owed = _owed_lines(status, True)
    if len(items) + len(hosts) + len(owed) > room:
        hosts = _machine_lines(status.hosts)
    if len(items) + len(hosts) + len(owed) > room:
        items = _item_lines(status, max(1, room - len(hosts) - len(owed)))
    return items + screen.cut(hosts, max(1, room - len(items) - len(owed)), "machines") + owed


def render(status: Status, width: int = screen.WIDTH, height: int = screen.HEIGHT) -> list[str]:
    head = screen.halt_lines(status.halt) + status.stops
    if status.needs:
        more = len(status.needs) - _NEEDS_SHOWN
        head += [f"NEEDS YOU: {len(status.needs)}", *status.needs[:_NEEDS_SHOWN], *([f"+{more} more"] if more > 0 else [])]
    if status.hosts is None:
        return screen.fit(head + ["no valid host map"], width)
    tail = _told_line(status.told_of) + screen.cut(status.reviews, _REVIEWS_SHOWN, "reviews")
    tail += [line for line in (status.phone, status.ceiling, status.spend, status.lessons) if line is not None]
    return screen.fit(screen.cut(head + _body(status, height - len(head) - len(tail)) + tail, height, "lines"), width)


def _lessons(view, height: int) -> screen.Answer:
    left = still_open(view.all_records())
    rows = [f"{x.get('lesson')} {' '.join(str(x.get('observation', '')).split())}" for x in left]
    return screen.Answer(screen.fit([f"lessons open: {len(left)}", *screen.cut(rows, height - 1, "lessons")], screen.WIDTH),
                         {"lessons": left})


def _options(parser: argparse.ArgumentParser) -> None:
    one = parser.add_mutually_exclusive_group()
    one.add_argument("name", nargs="?", help="a host or an item")
    one.add_argument("--blocked", action="store_true")
    one.add_argument("--lessons", action="store_true")
    one.add_argument("--owes", nargs=2, metavar=("REPO", "RANGE"))
    parser.add_argument("--repo-clone", type=Path, help="with --owes, a clone of that repository")


def _show(view, height: int, args: argparse.Namespace) -> screen.Answer:
    if args.lessons:
        return _lessons(view, height)
    if args.owes:
        return owes_in(view, *args.owes, args.repo_clone)
    status = gather(view)
    if args.blocked:
        return blocked(view, status)
    if args.name:
        return named_thing(view, status, args.name)
    return screen.Answer(render(status, height=height), asdict(status), 0 if status.hosts is not None else 1)


def main(argv: list[str]) -> int:
    return screen.run_command("/vadgr status", argv, _show, _options)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
