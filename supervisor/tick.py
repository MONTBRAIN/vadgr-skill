"""The plumbing of one tick, which a session calls and never decides. One
JSON answer on standard output.

    tick.py begin                    go, wait, end or leave
    tick.py declare --kind <kind> --item <id> --seconds <n>     declared, refused or leave
    tick.py finish [--busy] [--assignable] [--unassigned]       wait, exit or leave
    tick.py wait --seconds <n>       done, waiting or leave
    each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import Probe, run_tool  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.run import runner_of  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.gitcmd import GitError  # noqa: E402
from ledger.records import Record  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402
from fleet.verdicts import ARTIFACTS  # noqa: E402
from gates.findings import open_ones, shown  # noqa: E402
from gates.items import Items, Refused  # noqa: E402
from obligations.named import named  # noqa: E402
from supervisor import children, exits, facts, lead, selftest, ticks  # noqa: E402
from supervisor.blocked import blocked, due, parts, stopped  # noqa: E402
from supervisor.handover import REQUEST  # noqa: E402
from supervisor.limits import changed  # noqa: E402
from supervisor.plan import READ, told  # noqa: E402
from supervisor.machine import boot_id  # noqa: E402
from supervisor.preflight import UNREADABLE, check  # noqa: E402
from supervisor.config import Config, read_config  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402

SKILL = Path(__file__).resolve().parents[1]
UNREACHABLE, MARK, DECLARED = "unreachable", "tick-mark", "declared"
_RETRY_S, _POLL_S = 60, 5
# Below what one call of a shell tool may last.
_LONGEST_WAIT_S = 540


@dataclass
class Session:
    home: Path
    nonce: str
    token: str
    host: H.Host
    config: Config
    constants: dict

    def __post_init__(self):
        self.state, self.platform = State(self.home), host_platform()
        self.boot = boot_id(self.platform)
        self.ticks = ticks.read(self.state, self.token)

    def problem(self) -> str | None:
        return main_problem(self.home, self.platform, self.nonce, self.token)

    def exit(self, code: int, reason: str, planned: bool, until=None) -> None:
        reset = None if until is None else until.strftime("%Y-%m-%dT%H:%M:%SZ")
        exits.write(self.state, exits.ExitRecord(self.token, code, reason, planned, self.ticks.completed, reset))


def _unreachable_for(s: Session) -> float:
    now, there = monotonic(), s.state.read(UNREACHABLE) or {}
    if there.get("boot") != s.boot or type(there.get("mono")) not in (int, float):
        s.state.write(UNREACHABLE, {"schema": 1, "boot": s.boot, "mono": now})
        return 0.0
    return now - there["mono"]


def _assignments(s: Session, view: LedgerView) -> list[dict]:
    newest: dict[str, dict] = {}
    for r in view.all_records():
        b = r.body if isinstance(r.body, dict) else {}
        if r.kind != "assignment" or r.opaque or not isinstance(b.get("item"), str) or type(b.get("epoch")) is not int:
            continue
        if b["item"] not in newest or b["epoch"] > newest[b["item"]]["epoch"]:
            newest[b["item"]] = b
    said = told(view.all_records(), "plan-astray")
    astray = said.body.get("items") if said is not None else []
    return [{"item": b["item"], "epoch": b["epoch"], "repos": b.get("repos", []),
             **({"astray": True} if isinstance(astray, list) and b["item"] in astray else {})} for b in newest.values()
            if b.get("host") == s.host.host_id]


def _held(assignments: list[dict]) -> dict[str, int]:
    return {one["item"]: one["epoch"] for one in assignments}


def asked(records: list[Record], host_id: str) -> list[dict]:
    """What was asked of this host and is open. A part that it has blocked is no next action, and
    neither is one of an item that is blocked itself."""
    stuck, still = {part for part, result in parts(records).items() if result.host == host_id}, stopped(records)
    try:
        rows = [{**a.shown(), "left": [one for one in a.left if a.body["item"] not in still
                                      and (a.body["item"], a.body.get("platform"), one) not in stuck],
                 "blocked": [one for one in a.left if (a.body["item"], a.body.get("platform"), one) in stuck]} for a in named(records, host_id)]
    except ValueError as exc:
        return [{"what": "unreadable", "why": str(exc)}]
    return [row for row in rows if row["left"] or row["blocked"]]


def _blocked(s: Session, records: list[Record], now: datetime) -> list[dict]:
    """What this host has blocked, and whether it is time to look at the cause again."""
    rows = blocked(records, s.host.host_id)
    late = due(rows, now, s.constants["reprobe_interval_s"])
    return [{**asdict(row), "due": row in late} for row in rows]


def _to_fix(records: list[Record], items: list[str]) -> list[dict]:
    """What reviews and the owner found in the items of this host, and is open. `items.py show` has the whole text."""
    rows: list[dict] = []
    for item in items:
        try:
            rows += [{"item": item, **shown(body)} for body in open_ones(records, item)]
        except ValueError as exc:
            rows.append({"item": item, "why": str(exc)})
    return rows


def _children(s: Session) -> list[dict]:
    found = Sessions(s.home, s.platform, s.nonce, None).every_child()
    return [{"token": e.token, "kind": e.kind, "item": e.item, "state": children.outcome(s.home, e.token) or "live"}
            for e in found]


def _plan_due(s: Session, conducts: bool) -> bool:
    """Whether the conductor should read the plan again: the owner may have changed it."""
    last = s.state.read(READ) or {}
    return conducts and (last.get("boot") != s.boot or type(last.get("mono")) not in (int, float)
                         or monotonic() - last["mono"] >= s.constants["reprobe_interval_s"])


def _mark(s: Session) -> dict | None:
    """What the last `begin` or `finish` of this host kept, or None when it cannot be read."""
    mark = s.state.read(MARK) or {}
    doing, names = mark.get("doing"), mark.get("names")
    whole = (mark.get("schema") == 1 and type(mark.get("mono")) in (int, float) and type(mark.get("open")) is bool
             and isinstance(mark.get("newest"), (str, type(None))) and isinstance(names, list) and all(isinstance(n, str) for n in names)
             and (doing is None or isinstance(doing, dict) and isinstance(doing.get("item"), str) and type(doing.get("until")) in (int, float)))
    return mark if whole else None


def _after(own: list[Record], mark: dict | None) -> list[Record]:
    if mark is None or mark["newest"] is None:
        return [] if mark is None else own
    return next((own[n + 1:] for n, r in enumerate(own) if r.id == mark["newest"]), [])


def _since(own: list[Record], mark: dict | None) -> list[str]:
    """The items that this host did something for since that mark: what is a sign of work to the
    conductor is what is charged."""
    found = list(mark["names"]) if mark is not None else []
    for r in _after(own, mark):
        name = str(r.body.get("key")).split("/")[1:2] if r.kind == "snapshot" else [r.body.get("item")]
        found += [n for n in name if r.kind in ARTIFACTS and not r.opaque and isinstance(n, str)]
    return found


def _charge(s: Session, view: LedgerView, cut_off: bool) -> list[str]:
    """Writes what the tick since the mark cost each item that it was for, in equal parts. Gives the
    items of a snapshot that came after the last tick: they are for the next one."""
    mark, ledger = _mark(s), s.host.ledger
    own = ledger.records(ledger.host_id)
    names = _since(own, mark)
    if mark is None or not mark["open"] or mark.get("boot") != s.boot:
        return names if mark is not None else []
    # What a cut left charged: the rest is charged the same share, and the session ended before the next mark.
    charged = {r.body.get("item"): r.body.get("seconds") for r in _after(own, mark) if r.kind == "worked" and not r.opaque}
    spent, doing = monotonic() - mark["mono"], mark["doing"]
    if cut_off:
        # No longer than the supervisor lets it live.
        most = s.constants["stuck_threshold_s"] + s.constants["supervisor_restart_past_stuck_s"]
        if doing is not None:
            most = max(most, doing["until"] - mark["mono"] + s.constants["supervisor_restart_past_declared_s"])
        spent = min(spent, most)
    held = _held(_assignments(s, view))
    names = set(names) | ({doing["item"]} if doing is not None and doing["item"] in held else set())
    share = next(iter(charged.values())) if charged else int(spent / len(names)) if names else 0
    for name in sorted(names & set(held) - set(charged)):
        if isinstance(share, int) and share > 0:
            ledger.append("worked", {"item": name, "epoch": held[name], "seconds": share})
    return []


def _set_mark(s: Session, names: list[str], is_open: bool) -> None:
    own = s.host.ledger.records(s.host.ledger.host_id)
    s.state.write(MARK, {"schema": 1, "boot": s.boot, "mono": monotonic(), "newest": own[-1].id if own else None, "names": names,
                         "doing": None, "open": is_open})


def _limit(s: Session, assignments: list[dict]) -> None:
    """Blocks each item that is over a limit. What cannot be blocked now is tried at the next tick."""
    try:
        Items(s.home, s.host, s.config).limited(_held(assignments))
    except (Refused, ValueError, GitError, OSError):
        return


def _end(s: Session, code: int, why: str, until: datetime | None = None) -> dict:
    s.exit(code, why, False, until)
    return {"state": "end", "code": code, "why": why}


def begin(s: Session) -> dict:
    ready = Probe("pass", "")
    inputs = facts.inputs(s.home, s.host.host_id, s.config.control_branch, run=run_tool, model=lambda: ready,
                          agent=lambda: ready)
    verdict = check(inputs)
    if verdict.code == UNREADABLE:
        if _unreachable_for(s) <= s.constants["ledger_unreachable_window_s"]:
            return {"state": "wait", "seconds": _RETRY_S, "why": verdict.reason}
    else:
        s.state.remove(UNREACHABLE)
    if verdict.code > 0:
        return _end(s, verdict.code, verdict.reason, verdict.until)
    if s.ticks.completed == 0:
        try:
            why = selftest.run(s, SKILL)
        except LedgerUnreachable as exc:
            return _end(s, UNREADABLE, str(exc))
        if why is not None:
            return _end(s, 1, f"the self-test: {why}")
    got: dict = {"state": "go", "tick": s.ticks.completed + 1}
    got["reconciled"] = [asdict(r) for r in runner_of(s.home, s.host, s.config, s.nonce, s.token).reconcile()]
    got["conductor"], claimable = lead.believed(s.state, s.boot, monotonic())
    if _plan_due(s, got["conductor"]):
        got["plan_due"] = True
    if claimable is not None:
        got["claimed"] = L.claim(s.host.ledger, *claimable).value
    view = LedgerView(s.host.ledger.clone, control_branch=s.config.control_branch)
    got["assignments"], names = _assignments(s, view), _charge(s, view, cut_off=True)
    _limit(s, got["assignments"])
    _set_mark(s, names, is_open=True)
    records = view.with_own(s.host.ledger)          # with one of its own whose push failed
    got["asked"] = asked(records, s.host.host_id)
    got["blocked"] = _blocked(s, records, view.now())
    got["findings"] = _to_fix(records, list(_held(got["assignments"])))
    got["children"] = _children(s)
    return got


def declare(s: Session, kind: str, item: str, seconds: int) -> dict:
    now, mark = monotonic(), _mark(s)
    done = changed(s.host.ledger.records(s.host.host_id))
    if (s.state.read(DECLARED) or {}).get("changed") == done:
        return {"state": "refused", "why": "this host brought about nothing new since its last declaration"}
    if mark is not None:
        s.state.write(MARK, {**mark, "doing": {"item": item, "until": now + seconds}})
    ticks.write(s.state, replace(s.ticks, boot=s.boot or "", doing=ticks.Doing(kind, item, now, now + seconds)))
    s.state.write(DECLARED, {"schema": 1, "changed": done})          # last: a cut before it lets it be made again
    return {"state": "declared"}


def finish(s: Session, busy: bool, assignable: bool, unassigned: bool) -> dict:
    view = LedgerView(s.host.ledger.clone, control_branch=s.config.control_branch)
    _set_mark(s, _charge(s, view, cut_off=False), is_open=False)
    s.ticks = replace(s.ticks, completed=s.ticks.completed + 1, boot=s.boot or "", mono=monotonic(), assignable=assignable,
                      unassigned=unassigned, doing=None)
    ticks.write(s.state, s.ticks)
    asked = s.state.path(REQUEST).exists() or s.ticks.completed >= s.constants["session_restart_ticks"]
    closing = any(c["kind"] == "closing" and c["state"] == "live" for c in _children(s))
    if asked and not closing:
        s.exit(0, "a planned exit", True)
        return {"state": "exit"}
    return {"state": "wait", "seconds": 0 if busy else s.constants["tick_interval_idle_s"]}


def wait(s: Session, seconds: int) -> dict:
    end = monotonic() + min(seconds, _LONGEST_WAIT_S)
    while True:
        why = s.problem()
        if why is not None:
            return {"state": "leave", "why": why}
        if s.state.path(REQUEST).exists():
            return {"state": "done", "left": 0}
        left = end - monotonic()
        if left <= 0:
            more = seconds - _LONGEST_WAIT_S
            return {"state": "waiting", "left": more} if more > 0 else {"state": "done", "left": 0}
        sleep(min(_POLL_S, left))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/tick.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("begin", "declare", "finish", "wait")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        p.add_argument("--nonce", required=True)
        p.add_argument("--token", required=True)
    made["declare"].add_argument("--kind", required=True, choices=ticks.KINDS)
    made["declare"].add_argument("--item", required=True)
    for name in ("declare", "wait"):
        made[name].add_argument("--seconds", required=True, type=int)
    for flag in ("--busy", "--assignable", "--unassigned"):
        made["finish"].add_argument(flag, action="store_true")
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    config = read_config(args.home)
    if config is None:
        print("the supervisor's configuration cannot be read")
        return H.UNREADABLE
    constants = LedgerView(host.ledger.clone, control_branch=config.control_branch).constants()
    if args.what == "declare" and not 0 < args.seconds <= constants["longest_declared_duration_s"]:
        parser.error("the duration is not one that may be declared")
    session = Session(args.home, args.nonce, args.token, host, config, constants)
    why = session.problem()
    if why is not None:
        got = {"state": "leave", "why": why}
    elif args.what == "begin":
        got = begin(session)
    elif args.what == "declare":
        got = declare(session, args.kind, args.item, args.seconds)
    elif args.what == "finish":
        got = finish(session, args.busy, args.assignable, args.unassigned)
    else:
        got = wait(session, args.seconds)
    print(json.dumps(got))
    return 1 if got["state"] in ("leave", "end", "refused") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
