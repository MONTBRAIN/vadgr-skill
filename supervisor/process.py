"""The supervisor's process: the lock first, and then one cycle after another until it
is stopped.

    python supervisor/process.py --home <VADGR_HOME>
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import signal
import subprocess
import sys
import textwrap
import threading
import time

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import awake, expiry, host as H, told  # noqa: E402
from commands.clones import ensure_clone, remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import Probe, run_tool  # noqa: E402
from commands.protections import Api, check_records  # noqa: E402
from commands.register import heartbeat  # noqa: E402
from commands.steps import waits_for_login  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import ESCALATION, LABEL, Authority  # noqa: E402
from effects.github import NOBODY, is_login  # noqa: E402
from effects.runner import Runner  # noqa: E402
from effects.tools import Tools  # noqa: E402
from effects.kinds import KINDS  # noqa: E402
from effects.run import tools  # noqa: E402
from fleet import keep  # noqa: E402
from fleet.beats import Beats  # noqa: E402
from fleet.canary import Binder  # noqa: E402
from fleet.cannot import Cannot  # noqa: E402
from fleet.chore import Fleet  # noqa: E402
from fleet.gone import Out  # noqa: E402
from fleet.hand import Hand  # noqa: E402
from fleet.judge import Judge  # noqa: E402
from fleet.relay import Relay  # noqa: E402
from fleet.sweep import Sweep  # noqa: E402
from supervisor.oracle_reading import HostAnswers, Oracle  # noqa: E402
from supervisor.oracle_reading import read as oracle_read  # noqa: E402
from fleet.watch import Watch  # noqa: E402
from ledger import gitcmd  # noqa: E402
from gates.delivery import download  # noqa: E402
from gates.desk import Unjudged  # noqa: E402
from gates.mode import settings_of  # noqa: E402
from ledger.lease import HolderClock, LeaseObserver, conductor_record  # noqa: E402
from ledger.store import (Ledger, LedgerAbsent, LedgerConflict, LedgerUnreachable,  # noqa: E402
                          PushOutcome)
from phone.arbiter import Arbiter  # noqa: E402
from phone.bridge import Bridge  # noqa: E402
from phone.use import chore as phone_chore  # noqa: E402
from phone import said as phone_said  # noqa: E402
from supervisor import detached, left, machine, ticks, worktrees  # noqa: E402
from supervisor.agent_cli import AgentCli  # noqa: E402
from supervisor.alive import Phase, Stamp  # noqa: E402
from supervisor.canary import Alone, Flag, Result  # noqa: E402
from supervisor.children import Children  # noqa: E402
from supervisor.config import CONFIG, Clone, Config, read_config, write_config  # noqa: E402,F401
from supervisor.cycle import Cycle, Parts  # noqa: E402
from supervisor.exits import ExitRecord  # noqa: E402
from supervisor.every import Every  # noqa: E402
from supervisor.expiring import Expiring  # noqa: E402
from supervisor.facts import inputs  # noqa: E402
from supervisor.handover import ACK, REQUEST, Handover, Pin  # noqa: E402
from supervisor.hosted import Hosted  # noqa: E402
from supervisor.heartbeat import Heartbeat  # noqa: E402
from supervisor.loop import CannotBeNamed, Supervisor  # noqa: E402
from supervisor.machine import Process  # noqa: E402
from supervisor.pairs import PairStore, SkillClone, commit_of  # noqa: E402
from supervisor.preflight import check, read_model, stop_of  # noqa: E402
from supervisor.recovery import Note, Recovery, listed  # noqa: E402
from supervisor.scan import Scanner  # noqa: E402
from supervisor.lead import Lead  # noqa: E402
from supervisor.renewal import Renewal  # noqa: E402
from supervisor.sessions import MAIN_TOKEN, Sessions  # noqa: E402
from supervisor.snapshot import Snapshots, SnapshotError  # noqa: E402
from supervisor.spend import Spend, github_day, github_time  # noqa: E402
from supervisor.starts import Backoff, Ending, Starts  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.stuck import Stuck  # noqa: E402
from supervisor.wake import Wake  # noqa: E402
from supervisor.worktrees import Registry, refreshed, snapshot_chore, unlock, unlock_chore  # noqa: E402

SKILL = Path(__file__).resolve().parents[1]
_POLL_S = 0.2
_REASON = 2000           # of characters, in an issue


def copy_hash(root: Path = SKILL) -> str:
    """Of the code that runs, which is what a failed start is counted against."""
    found = hashlib.sha256()
    for path in sorted(root.rglob("*.py"), key=lambda p: p.relative_to(root).as_posix()):
        name = path.relative_to(root).as_posix()
        if not name.startswith("tests/"):
            data = path.read_bytes()
            found.update(f"{name}\0{len(data)}\0".encode() + data)
    return found.hexdigest()


def bridge_of(home: Path, host_id: str, config: Config, host_map: Callable[[], dict | None], values: dict) -> Bridge:
    """The phone's sweep reads the beats from the snapshot store, where every supervisor writes them."""
    return Bridge(Arbiter(home, stale_s=values["stale_limit_s"]), host_id, host_map, Beats(config.store_url, home / "beats-phone.git"),
                  interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic)


def beats_of(home: Path, config: Config) -> Beats:
    """Every host's heartbeat, read where the supervisor writes it: the snapshot store."""
    return Beats(config.store_url, home / "beats.git")


def ledger_of(home: Path, host_id: str, config: Config) -> Ledger:
    return Ledger(home / "ledger", host_id, config.ledger_url, lock_path=home / "ledger.lock")


def declared(doing: ticks.Doing, token: str, now: float) -> dict:
    """What a beat says of what this host declared. One that ran out is still declared, with no time
    left: the conductor counts past its end on its own clock, and a time below zero declares nothing."""
    return {"kind": doing.kind, "item": doing.item, "id": f"{token[:8]}-{doing.since}", "left_s": max(0.0, doing.until - now)}


def reclone(home: Path, host_id: str, config: Config) -> Callable[[Path], str | None]:
    def again(path: Path) -> str | None:
        if path == home / "ledger":
            ledger = ledger_of(home, host_id, config)
            try:
                ledger.create_or_join(None)
            except (LedgerAbsent, LedgerUnreachable, LedgerConflict, gitcmd.GitError, OSError) as exc:
                # What a failed clone leaves can pass as sound at the next start, with no records in it.
                try:
                    if path.exists():
                        remove_tree(path)
                except OSError as kept:
                    return f"{exc}; what it left cannot be deleted: {kept}"
                return str(exc)
            # Before anything writes to it: what the newest copy had and did not push.
            every = sorted((p for p in home.glob("ledger.damaged-*") if (p / ".git").is_dir()), reverse=True)
            why = ledger.salvage(every[0] if every else None)
            return None if why is None else Note(why)
        for clone in config.clones:
            if path == home / clone.path:
                return ensure_clone(path, clone.origin, clone.upstream)
        return f"{path.name} is not a clone of this host"
    return again


def owner_of(view: LedgerView) -> str:
    """The account of the owner, or nobody when the settings name none, which is told too."""
    try:
        owner = settings_of(view)["owner"]
    except (Unjudged, gitcmd.GitError, OSError):
        return NOBODY
    return owner if is_login(owner) else NOBODY


def issue(runner: Runner, host_id: str, home_repo: str, owner: str, condition: str, why: str, of: str) -> None:
    """One for each host, condition and `of`, whatever the reason says by now."""
    body = f"`{condition}` on `{host_id}`, {of}.\n\n" + textwrap.indent(why[:_REASON], "    ") \
        + "\n\nThis is a report, and nothing waits for an answer: what the host did is in its ledger. " \
          "`/vadgr status` names what only you can do."
    result = runner.perform("issue", {"repo": home_repo, "label": LABEL, "title": f"{host_id}: {condition}", "of": of,
                                      "assignee": owner, "body": body}, "an escalation", ESCALATION)
    if result.state != "done":
        raise RuntimeError(result.why)


class Teller:
    """A record and an issue of what is wrong. Of a condition that lasts there is one of each until its end, also
    after a restart: the same day finds the same issue again."""

    def __init__(self, ledger: Ledger, runner: Runner | None, home_repo: str, now, owner: Callable[[], str] = lambda: NOBODY,
                 hidden: Callable[[str], str] = str):
        self.hidden = hidden                             # a report must arrive, so it is not refused
        self._ledger, self._runner, self._home_repo, self._now, self._owner = ledger, runner, home_repo, now, owner
        self._lasting: dict[str, str] | None = None     # each condition with no end yet, and the day of its record
        self._untold: dict[str, str] = {}        # of those of one time: recorded, and no issue yet. A caller tries again
        self._first: dict[str, str] = {}         # of those that last, not told in full yet: the day of the first try

    def _days(self) -> dict[str, str]:
        if self._lasting is None:
            self._lasting = {c: r.at[:10] for c, r in told.lasting(self._ledger.records(self._ledger.host_id)).items()}
        return self._lasting

    def lasting(self) -> set[str]:
        return {*self._days(), *self._first}

    def __call__(self, condition: str, why: str, lasts: bool = False) -> None:
        why, days = self.hidden(str(why)), self._days() if lasts else self._untold
        day = days.get(condition) or f"{self._now():%Y-%m-%d}"
        if lasts:
            day = self._first.setdefault(condition, day)
        failed = None
        try:
            if condition not in days:
                self._ledger.append(told.KIND, {"condition": condition, "why": why, **({"state": told.SET} if lasts else {})})
                days[condition] = day
                self._ledger.push()
        except (gitcmd.GitError, OSError) as exc:
            failed = exc
        if self._runner is not None:
            issue(self._runner, self._ledger.host_id, self._home_repo, self._owner(), condition, why, day)
        if failed is not None and (self._runner is None or (lasts and condition not in days)):
            raise failed                     # with no record there is nothing that could end
        self._untold.pop(condition, None)
        self._first.pop(condition, None)

    def over(self, condition: str) -> None:
        if condition in self._days():
            self._ledger.append(told.KIND, {"condition": condition, "why": "", "state": told.CLEARED})
            del self._lasting[condition]
        self._first.pop(condition, None)
        with contextlib.suppress(gitcmd.GitError, OSError):      # a chore pushes what is pending
            self._ledger.push()


def say_end(ledger: Ledger) -> Callable[[Ending, ExitRecord | None], None]:
    """Why a session ended is in its log, which dies with the machine. The chore `ledger` pushes it."""
    def say(ending: Ending, record: ExitRecord | None) -> None:
        ledger.append("session-end", {"kind": ending.kind, "why": ending.why[:_REASON], "code": record.code if record else None,
                                      "reason": record.reason[:_REASON] if record else "", "ticks": record.ticks if record else 0})
    return say


def _recorder(ledger: Ledger) -> Callable[[str, dict], None]:
    def record(kind: str, body: dict) -> None:
        ledger.append(kind, body)
        ledger.push()
    return record


def _snapshots(home: Path, host_id: str, config: Config, ledger: Ledger, view: LedgerView, values: dict) -> Snapshots:
    def holds(worktree) -> bool:
        why = refreshed(view)
        if why is not None:              # which says nothing about the epoch
            raise SnapshotError(f"the ledger cannot be reached: {why}")
        return worktrees.holds(view, host_id, worktree.item, worktree.epoch)

    return Snapshots(home, ledger, config.store_url, host_id, scan=Scanner(home), holds=holds,
                     interval_s=values["wip_snapshot_interval_s"])


def _reporting(sessions: Sessions) -> tuple[str | None, datetime] | None:
    """The live main session, and when it started."""
    main = sessions.live_main()
    if main is None or main.process is None:
        return None
    return main.session_id, datetime.strptime(main.at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _awake(run: Callable, platform: str, login_by_hand: bool) -> str | None:
    """Said once for a machine of Windows, by its own host and not by the one of WSL too."""
    left = awake.needs(run, platform, login_by_hand) if platform != "wsl" else []
    return "; ".join(need.why for need in left) or None


def _pending(ledger: Ledger) -> str | None:
    if ledger.pending() == 0:
        return None
    outcome = ledger.push()
    return None if outcome is PushOutcome.PUSHED else f"the ledger push is {outcome.value}"


def _wait_for(supervisor: Supervisor, old: Process, platform: str) -> bool:
    """The lock, from that one process and from no other."""
    while True:
        lives = old.alive(platform)
        if supervisor.start():
            return True
        if not lives:
            return False
        time.sleep(_POLL_S)


def _ready(home: Path, host_id: str, config: Config) -> None:
    """The dry preflight of a new copy: its own files and the local control files, and
    no network. It raises when it cannot run."""
    view = LedgerView(home / "ledger", control_branch=config.control_branch)
    view.constants(), view.host_map(), view.skill_pin(host_id)
    if PairStore(home, SkillClone(home / "skill")).read() is None:
        raise ValueError("the record of the pairs cannot be read")


def _start_copy(home: Path, store: PairStore, me: Process) -> Callable[[str, str], subprocess.Popen]:
    def start(commit: str, rid: str) -> subprocess.Popen:
        with detached.log_of(home, "handover") as log:
            return detached.start([sys.executable, "-B", str(store.folder(commit) / "supervisor" / "process.py"), "--home",
                                   str(home), "--handover", rid, "--old", json.dumps(me.to_dict())], log)
    return start


def _mine_and_theirs(ledger: Ledger, judging: LedgerView) -> list:
    """This host's own file as it is now, and the others as the cycle fetched them last."""
    return [r for r in judging.all_records() if r.host != ledger.host_id] + ledger.records(ledger.host_id)


def hosted_chore(home: Path, api, ledger: Ledger, judging: LedgerView, may_act: Callable[[], bool], constants: Callable[[], dict],
                 record: Callable[[str, dict], None], raise_it: Callable[[str, str], None]) -> Hosted:
    """The watch of the two scheduled workflows. Every host tells a stall, and the conductor alone the reviews."""
    return Hosted(home, api, docs=lambda: settings_of(judging)["docs"], download=download,
                  mine=lambda: ledger.records(ledger.host_id), records=lambda: _mine_and_theirs(ledger, judging), record=record,
                  cap=lambda: constants()["review_daily_cap"], holds=may_act, raise_it=raise_it, monotonic=time.monotonic)


def oracle_chore(home: Path, api, ledger: Ledger, judging: LedgerView, view: LedgerView, may_act: Callable[[], bool],
                 constants: Callable[[], dict], raise_it: Callable[[str, str], None]) -> Oracle:
    """The oracle of this host's clones, which acts only while this host holds the lease and HALT
    is absent. Its own thread does the reading and never fetches into the ledger clone, which only
    the cycle fetches; it works from the records the cycle fetched last. One set of the host's answers
    serves every reading, so what never changes is asked once."""
    answers = HostAnswers(home, api)

    def github_now() -> str:
        when = github_time(api)
        if when is None:
            raise ValueError("GitHub's clock cannot be read")
        return when.strftime("%Y-%m-%dT%H:%M:%SZ")

    def records() -> list:
        try:
            judging.refresh()
        except LedgerUnreachable as exc:
            raise ValueError(f"the ledger cannot be read: {exc}") from exc
        return _mine_and_theirs(ledger, judging)

    def reading(first_seen: dict):
        try:
            settings = settings_of(judging)
        except Unjudged as exc:
            raise ValueError(str(exc)) from exc
        return oracle_read(home, settings, answers, _mine_and_theirs(ledger, judging), github_now(), first_seen)

    return Oracle(record=lambda kind, body: conductor_record(ledger, kind, body), records=records, reading=reading,
                  constants=constants, holds=lambda: may_act() and view.halted() is None, raise_it=raise_it,
                  monotonic=time.monotonic, now=github_now)


def run(home: Path, *, stop: threading.Event, run=run_tool, model: Callable[[], Probe] = read_model,
        agent: Callable[[], Probe] | None = None, handover: tuple[str, Process] | None = None) -> int:
    home, platform = Path(home), host_platform()
    host = H.load(home)
    if host is None:
        print("this machine carries no host")
        return H.NO_HOST
    config = read_config(home)
    if config is None:
        print("the supervisor's configuration cannot be read: run setup")
        return H.UNREADABLE
    supervisor = Supervisor(home, platform)
    try:
        if handover is not None:
            rid, old = handover
            _ready(home, host.host_id, config)
            supervisor.state.write(ACK, {"schema": 1, "id": rid})
            taken = _wait_for(supervisor, old, platform)
        else:
            taken = supervisor.start()
        if not taken:
            print("supervisor already running")
            return 0
    except CannotBeNamed as exc:
        print(exc)
        return 1
    beats = None
    try:
        ledger = ledger_of(home, host.host_id, config)
        view, record = LedgerView(home / "ledger", control_branch=config.control_branch), _recorder(ledger)
        # Whoever wrote them is gone.
        supervisor.state.remove(REQUEST)
        supervisor.state.remove(ACK)
        clone = SkillClone(home / "skill")
        store, running = PairStore(home, clone), commit_of(SKILL, home)
        copy, cli = running or copy_hash(), AgentCli(run)
        stamp = Stamp(supervisor.state, supervisor.process, supervisor.nonce, copy)
        stamp.set(Phase("repairing", "the start"))
        facts = inputs(home, host.host_id, config.control_branch, run=run, model=model, agent=agent)

        def beat(phase: Phase) -> str | None:
            mine = ticks.read(supervisor.state, supervisor.state.read_text(MAIN_TOKEN) or "")
            doing = mine.doing if mine.boot == machine.boot_id(platform) else None
            # In the snapshot store: a beat every 2 minutes per host would take
            # most of the push rate of the repository that holds the ledger.
            return heartbeat(config.store_url, host.host_id, phase.name, phase.reason, nonce=supervisor.nonce, until=phase.until, more={
                "ticks": mine.completed, "outside": phase.outside, "copy": copy,
                "doing": None if doing is None else declared(doing, mine.token, time.monotonic())})

        from revival.launcher import marker_chore

        def build(values: dict) -> Parts:
            if beats.period_s != values["heartbeat_period_s"]:
                beats.period_s = values["heartbeat_period_s"]
                beats.beat_now()         # not after the old period
            hand.hang_s = values["supervisor_hang_limit_s"]
            ledger.retry_window_s = values["ledger_push_retry_s"]
            # Not of `view`, which reads the constants: a value that is too small would stay for ever.
            ledger.call_timeout_s = judging.call_timeout_s = values["supervisor_call_timeout_s"]
            snaps.interval_s, renewal.interval_s = values["wip_snapshot_interval_s"], values["lease_renewal_interval_s"]
            renewal.stuck_s, clock.window = values["stuck_threshold_s"], values["holder_safety_window_s"]
            observer.window = values["observer_takeover_window_s"]
            out.grace_s, out.interval_s = values["stale_limit_s"], values["lease_renewal_interval_s"]
            cannot.stale_s = bridge.arbiter.stale_s = values["stale_limit_s"]
            bridge.interval_s = values["lease_renewal_interval_s"]
            watch.stale_s, ends.interval_s, machine_is.interval_s = values["stale_limit_s"], values["reprobe_interval_s"], values["reprobe_interval_s"]
            stuck.stuck_s, stuck.past_stuck_s = values["stuck_threshold_s"], values["supervisor_restart_past_stuck_s"]
            stuck.past_declared_s = values["supervisor_restart_past_declared_s"]
            backoff.first_s, backoff.last_s = values["backoff_initial_s"], values["backoff_max_s"]
            for chore in (fleet, relay, sweep, pin, result, binder, wake):
                chore.interval_s = values["lease_renewal_interval_s"]
            result.window_s, alone.window_s = values["canary_window_s"], values["observer_takeover_window_s"]
            children.grace_s, children.longest_s = values["stuck_grace_s"], values["longest_declared_duration_s"]
            return Parts(
                state=supervisor.state, sessions=sessions, stamp=stamp,
                recovery=Recovery(home, platform, worktree_keys=lambda: [w.key for w in registry.read()],
                                  clones=[home / "ledger", *(home / c.path for c in config.clones)],
                                  git_running=lambda: machine.git_running(platform),
                                  reclone=reclone(home, host.host_id, config), touch=stamp.touch,
                                  vital=[home / "ledger"]),
                preflight=preflight, starts=starts,
                backoff=backoff,
                ticks=lambda token: ticks.read(supervisor.state, token).completed, log=lambda entry: cli.log(entry.id) if entry.id else "",
                boot=lambda: machine.boot_id(platform), beat=beats.beat_now,
                escalate=raise_it, over=raise_it.over, lasting=raise_it.lasting, ended=say_end(ledger),
                chores={"enabled": out.step, "control": lambda: "; ".join(view.control_problems()) or None,
                        **{f"expiry-{name.replace(' ', '-')}": ends.of(name) for name in expiry.NAMES}, "awake": machine_is.step, "stuck": stuck.step, "snapshots": snapshots, "lease": led.step, "spend": spend.step, "launcher": marker_chore(home, record, raise_it), "pin": pin.step, "canary": result.step, "alone": alone.step, "binder": binder.step, "children": children.step,
                        "unlock": unlock_chore(home, lambda: machine.git_running(platform)),
                        "fleet": fleet.step, "relay": relay.step, "sweep": sweep.step, "oracle": oracle.step, "hosted": hosted.step, "wake": wake.step if config.home_repo else lambda: None, "bridge": bridge.step, "phone": phone, "phone-said": phone_says, "cannot": lambda: cannot.step(stamp.phase, ticked()),
                        "effects": lambda: left.effects(own(), facts.now(), values["stale_limit_s"]), "resumes": resumes, "handovers": handovers,
                        "heartbeat": lambda: beats.last, "ledger": lambda: _pending(ledger)},
                failed_limit=values["failed_start_limit"], grace_s=values["stale_limit_s"], now=facts.now,
                monotonic=time.monotonic, gate=pin.gate, limit=pin.limit, completed=pin.completed,
                unlock=lambda: unlock(home, lambda: machine.git_running(platform)), stopped=stopped, gone=lambda: hand.gone)

        def own() -> list:
            return ledger.records(host.host_id)

        def stopped() -> str | None:
            halt = view.halted()
            held = stop_of(own(), facts.now()) if halt is None else None
            return f"HALT by {halt.who}: {halt.why}" if halt is not None else held and held.reason

        def is_out() -> bool:
            # A stop of this host lets its role go. HALT stops every host, so there is nobody to take it.
            return out.barred() or stop_of(own(), facts.now()) is not None

        runner, api = None, Api(run)
        if config.home_repo:
            authority = Authority(view, host.host_id, config.home_repo)
            runner = Runner(home, ledger, platform, guard=authority.halted, authority=authority.why_not,
                            tools=Tools(api, lambda repo: "", lambda repo: ""))
        values = view.constants()
        sessions = Sessions(home, platform, supervisor.nonce, cli, copy)
        registry = Registry(home)
        stuck = Stuck(supervisor.state, sessions, stuck_s=values["stuck_threshold_s"],
                      past_stuck_s=values["supervisor_restart_past_stuck_s"],
                      past_declared_s=values["supervisor_restart_past_declared_s"],
                      boot=lambda: machine.boot_id(platform), monotonic=time.monotonic)
        snaps = _snapshots(home, host.host_id, config, ledger, view, values)
        snapshots = snapshot_chore(home, snaps, listed=lambda key: listed(supervisor.state, key), touch=stamp.touch)
        clock = HolderClock(values["holder_safety_window_s"], time.monotonic)
        observer = LeaseObserver(values["observer_takeover_window_s"], time.monotonic)
        flag = Flag(home)
        starts = Starts(supervisor.state, copy, lambda: flag.counts(running))

        def before() -> int | None:
            there = flag.of(running) if flag.counts(running) and not starts.proven else None
            return None if there is None else there["fencing"]

        renewal = Renewal(ledger, clock, observer, interval_s=values["lease_renewal_interval_s"],
                          stuck_s=values["stuck_threshold_s"], canary=before)
        out = Out(home, ledger, view, now=facts.now, monotonic=time.monotonic, grace_s=values["stale_limit_s"],
                  interval_s=values["lease_renewal_interval_s"])
        led = Lead(supervisor.state, ledger, renewal, token=lambda: supervisor.state.read_text(MAIN_TOKEN),
                   boot=lambda: machine.boot_id(platform), monotonic=time.monotonic, out=is_out)
        spend = Spend(home, ledger, today=lambda: github_day(api), ceiling=lambda: values["daily_spend_usd_per_host"],
                      live=lambda: _reporting(sessions), now=facts.now)
        children = Children(home, sessions, preflight=lambda: check(facts), grace_s=values["stuck_grace_s"],
                            longest_s=values["longest_declared_duration_s"], monotonic=time.monotonic, stopped=stopped)
        resumes = left.resumes_chore(supervisor.state, lambda: [w.key for w in registry.read()], lambda: sessions.live_main() is not None)
        handovers = left.handovers_chore(own, lambda condition, why: raise_it(condition, why), facts.now)
        hand = Handover(home, platform, store, clone, running, start=_start_copy(home, store, supervisor.process),
                        hang_s=values["supervisor_hang_limit_s"], touch=stamp.touch, record=record)
        pin = Pin(store, clone, running, lambda: view.skill_pin(host.host_id), hand, host=host.host_id, flag=flag, records=view.all_records,
                  fencing=lambda: ledger.remote_lease().fencing_number, date=lambda: github_time(api),
                  interval_s=values["lease_renewal_interval_s"], children=lambda: len(sessions.children()))
        last: list[int] = []             # the code of the newest preflight

        def preflight():
            verdict = check(facts)
            last[:] = [verdict.code]
            return verdict

        alone = Alone(ledger, view, store, clone, running, silent=renewal.silent, passes=lambda: last == [0],
                      date=lambda: github_time(api), window_s=values["observer_takeover_window_s"],
                      canary_s=values["canary_window_s"], monotonic=time.monotonic)
        cannot = Cannot(ledger, stale_s=values["stale_limit_s"], now=facts.now, monotonic=time.monotonic)

        def ticked() -> bool:
            main = sessions.live_main()
            return main is not None and ticks.read(supervisor.state, main.token).completed > 0

        bridge = bridge_of(home, host.host_id, config, view.host_map, values)

        def sessions_live() -> set[str]:
            main = sessions.live_main()
            return {e.token for e in sessions.children()} | ({main.token} if main is not None else set())

        phone = phone_chore(home, host.host_id, supervisor.nonce, sessions_live, lambda: view)
        phone_says = phone_said.chore(host.host_id, view.host_map, bridge.arbiter.holder, lambda: phone_said.device(run),
                                      lambda: next((r.body for r in reversed(ledger.records(host.host_id))
                                                    if r.kind == "phone" and not r.opaque), None),
                                      lambda body: record("phone", body))
        watch = Watch(supervisor.state, stale_s=values["stale_limit_s"], boot=lambda: machine.boot_id(platform), monotonic=time.monotonic)
        judging = LedgerView(home / "ledger", control_branch=config.control_branch)
        shared = {"constants": lambda: values, "holds": led.holds, "date": lambda: github_time(api)}
        judge = Judge(ledger, judging, beats=beats_of(home, config), watch=watch, **shared)
        binder = Binder(ledger, judging, clone, verdicts=lambda: judge.verdicts, **shared,
                        interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic)
        fleet = Fleet(judge,
                      Hand(ledger, judging, **shared, keep=lambda records, gone: [
                          *(body for body, _, _ in keep.branches(home, config, records)),
                          *keep.intents(records, gone, lambda kind, fields: KINDS[kind].look(tools(home, run), fields))],
                           raise_it=lambda condition, why: raise_it(condition, why)), interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic)
        relay = Relay(ledger, judging, api, holds=led.holds, home_repo=config.home_repo,
                      interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic, date=lambda: github_time(api))

        sweep = Sweep(judging, config.store_url, holds=led.holds, interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic)

        raise_it = Teller(ledger, runner, config.home_repo, facts.now, lambda: owner_of(judging), Scanner(home).hidden)     # one for every cycle: it knows what it recorded

        def dates() -> list[expiry.Expiry]:
            # The renewal of the plan is told once, by the host that conducts.
            return expiry.read(api, run, *([expiry.plan(check_records(view)[0])] if led.holds() else []))

        ends = Expiring(ledger, dates, now=facts.now, monotonic=time.monotonic, interval_s=values["reprobe_interval_s"])
        machine_is = Every(lambda: _awake(run, platform, waits_for_login(view, host.host_id)),
                           interval_s=values["reprobe_interval_s"], monotonic=time.monotonic)

        def prove() -> None:
            starts.completed_tick()
            pin.prove()

        result = Result(flag, store, running, ledger, records=view.all_records, prove=prove, raise_it=raise_it, date=lambda: github_time(api),
                        window_s=values["canary_window_s"], interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic)
        oracle = oracle_chore(home, api, ledger, judging, view, led.holds, lambda: values, raise_it)
        hosted = hosted_chore(home, api, ledger, judging, led.holds, lambda: values, record, raise_it)
        wake = Wake(supervisor.state, api, host_id=host.host_id, docs=config.home_repo, records=judging.all_records,
                    halted=judging.halted, run=run, interval_s=values["lease_renewal_interval_s"], monotonic=time.monotonic)
        beats = Heartbeat(beat, lambda: stamp.phase, values["heartbeat_period_s"])
        backoff = Backoff(values["backoff_initial_s"], values["backoff_max_s"])
        cycle = Cycle(build(values))          # one for the whole run: it keeps its backoff and what it told
        beats.start()
        while True:
            cycle.once()
            if hand.gone:
                return 0
            try:
                view.refresh_control()       # whatever the owner wrote, with a session live or not
            except LedgerUnreachable:
                pass                         # the last one that was read holds
            fresh = view.constants()
            if fresh != values:
                values, cycle.parts = fresh, build(fresh)
            if stop.wait(values["supervisor_cycle_s"]):
                return 0
    finally:
        if beats is not None:
            beats.stop()
        supervisor.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/process.py")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--handover", metavar="ID")
    parser.add_argument("--old")
    args = parser.parse_args(argv)
    stop = threading.Event()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    if args.handover is None:
        return run(args.home, stop=stop)
    return run(args.home, stop=stop, handover=(args.handover, Process.from_dict(json.loads(args.old))))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
