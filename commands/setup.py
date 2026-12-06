"""/vadgr setup: turn this machine into a host."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from time import sleep
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import (admission, clones, expiry, identity, machine_lock, probes, protections, register,  # noqa: E402
                      toolchain)
from commands.identity import os_hostname  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.screen import ascii_only  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.control import validate_constants, write_durably  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger, LedgerConflict, LedgerUnreachable  # noqa: E402
from ledger import gitcmd  # noqa: E402
from effects.hook import settings  # noqa: E402
from commands.launch import supervise  # noqa: E402
from revival.units import Unit, copy_app, first_pair, keep_path, link_skill  # noqa: E402
from supervisor.facts import ENABLED_FILE  # noqa: E402
from supervisor.pairs import PairStore, SkillClone  # noqa: E402
from supervisor.config import Clone, Config, write_config  # noqa: E402

PASS, REFUSED, BLOCKED, NOT_RUN = "pass", "refused", "blocked", "not run"


@dataclass(frozen=True)
class Result:
    step: int
    name: str
    state: str
    reasons: list[str] = field(default_factory=list)
    code: int = 1              # the exit code when the state is not pass


# Written only when the host is admitted, and read by everything that asks
# whether this host is enabled: facts.ENABLED_FILE.
_WSL_WAITS = "a command line only host waits for an archive of a Linux host"


def user_home() -> Path:
    return Path.home()


def is_elevated(run: probes.Run, platform: str) -> bool:
    if platform == "windows":
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    # Never as root: rustup would install for root, and Homebrew refuses root.
    return run(["sudo", "-n", "true"], 30).code == 0


@dataclass
class Context:
    home: Path
    host_map: dict
    view: LedgerView
    platform: str
    host_id: str | None        # --host-id, for WSL
    run: probes.Run
    base_url: str
    skill: Path                # the clone this setup runs from
    row: dict | None = None
    settings: dict | None = None
    ledger: Ledger | None = None
    work: clones.Work | None = None
    results: list[Result] = field(default_factory=list)


def _identity(context: Context) -> Result:
    row, why = identity.identify(context.host_map, context.platform, os_hostname(context.platform), context.host_id)
    if row is None:
        return Result(1, "identity", REFUSED, [why], 5)
    kept = identity.keep(context.home, row)
    if kept is not None:
        return Result(1, "identity", REFUSED, [kept])
    context.row = row
    return Result(1, "identity", PASS)


def _protections(context: Context) -> Result:
    account, api = context.host_map["machine_account"], protections.Api(context.run)
    settings, reasons = protections.check_records(context.view)
    reasons += protections.check_token(api, account)
    reasons += protections.check_owner_credentials(context.run, user_home(), context.platform, account)
    reasons += protections.check_agent(context.run)
    context.settings = settings
    if settings is not None:
        reasons += protections.check_repositories(api, settings, account)
    return Result(2, "credentials and protections", REFUSED if reasons else PASS, reasons)


def _tailnet(context: Context) -> Result:
    def result(*reasons: str) -> Result:
        return Result(3, "the tailnet", REFUSED if reasons else PASS, list(reasons))

    tailnet = probes.tailnet(context.run)
    key = context.home / "credentials" / "tailscale.key"
    if tailnet.here is None and key.is_file():
        # The key goes by file, so it is in no argument and no process list.
        context.run(["tailscale", "up", f"--auth-key=file:{key}", f"--hostname={context.row['hostname']}"], 120)
        tailnet = probes.tailnet(context.run)
    if tailnet.here is None:
        return result(tailnet.probe.why)
    if tailnet.here.name.lower() != context.row["hostname"].lower():
        return result("this node's name on the tailnet is not the host name of the host map")
    return result()


def _shown(command: list[str]) -> str:
    return subprocess.list2cmdline(command)


def _fetched(item: toolchain.Fetch, home: Path) -> str:
    path = item.path.replace("{home}", home.as_posix())
    return f"download {item.url} to {path} and check that its sha256 is {item.sha256}"


def _tools(step: int, name: str):
    def run_step(context: Context) -> Result:
        left = toolchain.ensure(context.run, context.platform, step,
                                lambda: is_elevated(context.run, context.platform), context.home)
        reasons = [f"{m.why}; run: {'; '.join(_fetched(f, context.home) for f in m.fetch)}"
                   f"{'; ' if m.fetch else ''}{'; '.join(_shown(c) for c in m.commands)}" for m in left]
        return Result(step, name, BLOCKED if reasons else PASS, reasons)
    return run_step


def _join_ledger(context: Context, url: str) -> str | None:
    try:
        constants = json.loads(context.view.control_text("constants.json") or "")
    except (ValueError, RecursionError):
        constants = None
    if validate_constants(constants):
        return "constants.json on the control branch is missing or not valid"
    host_id = context.row["host_id"]
    ledger = Ledger(context.home / "ledger", host_id, url, sleep=sleep, lock_path=context.home / "ledger.lock")
    genesis = Lease(holder=host_id, fencing_number=1, sequence=0, duration_s=constants["lease_duration_s"])
    try:
        ledger.create_or_join(genesis)
    except (LedgerUnreachable, LedgerConflict, gitcmd.GitError, OSError) as exc:
        return f"the ledger cannot be joined: {exc}"
    context.ledger = ledger
    return None


def _clones(context: Context) -> Result:
    account, settings = context.host_map["machine_account"], context.settings
    work = clones.Work(context.home, context.row["host_id"], account, settings, context.base_url,
                       protections.Api(context.run), context.run, sleep)
    context.work = work
    reasons: list[str] = []

    def note(reason: str | None) -> bool:
        if reason is not None:
            reasons.append(reason)
        return reason is None

    for repo in settings["products"]:
        name = clones.name_of(repo)
        if note(clones.ensure_fork(work, repo)):
            note(clones.ensure_clone(context.home / "repos" / name, work.url(f"{account}/{name}"), work.url(repo)))
    docs, skill = work.url(settings["docs"]), work.url(settings["skill"])
    # The bootstrap made the documents' clone and the skill clone with no setting of ours.
    note(clones.ensure_clone(context.home / "repos" / clones.name_of(settings["docs"]), docs, None))
    note(clones.ensure_clone(context.home / "repos" / clones.name_of(settings["skill"]), skill, None))
    note(clones.ensure_clone(context.skill, skill, None))
    note(clones.probe_store(work))
    if not reasons:
        kept = [Clone(f"repos/{clones.name_of(r)}", work.url(f"{account}/{clones.name_of(r)}"), work.url(r))
                for r in settings["products"]]
        kept += [Clone(f"repos/{clones.name_of(settings['docs'])}", docs, None),
                 Clone(f"repos/{clones.name_of(settings['skill'])}", skill, None)]
        if context.skill.resolve().is_relative_to(context.home.resolve()):
            kept.append(Clone(context.skill.resolve().relative_to(context.home.resolve()).as_posix(), skill, None))
        write_config(context.home, Config(docs, context.view.control_branch, kept, settings["docs"],
                                          work.url(settings["store"])))
        note(_join_ledger(context, docs))
    return Result(7, "forks, clones and the ledger", REFUSED if reasons else PASS, reasons)


def _revival(context: Context) -> Result:
    clone = SkillClone(context.skill)
    store, pin = PairStore(context.home, clone), context.view.skill_pin(context.row["host_id"])[0]
    unit = Unit(context.platform, context.row["host_id"], context.home, context.run,
                cadence_s=context.view.constants()["revival_cadence_s"], user_home=user_home())

    def hook() -> str | None:
        path = context.home / "agent" / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        # The skill clone's, which is at the commit of the pair that runs.
        write_durably(path, json.dumps(settings(sys.executable, context.skill, context.home),
                                       indent=2) + "\n")
        return None

    steps = (lambda: first_pair(store, clone, pin), lambda: copy_app(store.folder(store.read().installed), context.home),
             hook, lambda: link_skill(context.home, context.skill),
             lambda: keep_path(context.home), unit.install)
    why = next((why for step in steps for why in [step()] if why is not None), None)
    return Result(8, "supervisor and revival", PASS if why is None else BLOCKED, [] if why is None else [why])


def _written(write: Callable[[], str | None]) -> str | None:
    """The reason the records did not reach the ledger, or nothing. A stray
    file in the clone or a git failure is a step's reason, never a crash
    that leaves the step out of setup.json."""
    try:
        return write()
    except (LedgerUnreachable, LedgerConflict, gitcmd.GitError, OSError) as exc:
        return f"the ledger cannot be written: {exc}"


def _register(context: Context) -> Result:
    steps = [_plain(r) for r in context.results]
    waits = [r for r in context.results if r.state == BLOCKED]
    if (context.home / ENABLED_FILE).exists():
        state, reason = "admitted", ""
    elif waits:
        state, reason = "waiting", waits[0].reasons[0].partition(";")[0]
    else:
        state, reason = "waiting", _WSL_WAITS if context.platform == "wsl" else "the admission test has not run"
    dates = expiry.read(protections.Api(context.run), context.run)

    def records() -> str | None:
        expiry.record(context.ledger, dates)
        return register.register(context.ledger, state, reason, steps)

    # The beats go to the snapshot store: every 2 minutes per host they would
    # take most of the push rate of the repository that holds the ledger.
    store = context.work.url(context.settings["store"])
    found = [register.heartbeat(store, context.row["host_id"], "waiting", "setup"), _written(records)]
    reasons = [r for r in found if r is not None]
    return Result(9, "register and heartbeat", BLOCKED if reasons else PASS, reasons)


def _admission(context: Context) -> Result:
    def result(state: str, *reasons: str) -> Result:
        return Result(10, "the admission test", state, list(reasons))

    enabled = context.home / ENABLED_FILE
    if enabled.exists():
        return result(PASS)
    if any(r.state == BLOCKED for r in context.results):
        return result(BLOCKED, "an earlier step is blocked")
    if context.platform == "wsl":
        return result(BLOCKED, _WSL_WAITS)
    outcomes = admission.admit(context.work, context.platform, context.settings["products"])
    failed = [f"{o.id}: {o.why}" for o in outcomes if o.result == "fail"]
    waiting = [f"{o.id}: {o.why}" for o in outcomes if o.result != "pass"]
    if failed:
        state, mine, reasons = "not a host", REFUSED, failed
    elif waiting or not outcomes:
        state, mine, reasons = "waiting", BLOCKED, waiting or ["no cell of the admission test ran"]
    else:
        state, mine, reasons = "admitted", PASS, []
    steps = [_plain(r) for r in context.results[:-1]]

    def records() -> str | None:
        for o in outcomes:
            context.ledger.append("admission", {"cell": o.id, "result": o.result, "why": o.why, "head": o.head,
                                                "seconds": o.seconds, "count": o.count})
        return register.register(context.ledger, state, reasons[0] if reasons else "", steps)

    pushed = _written(records)
    if pushed is not None:
        return result(REFUSED if failed else BLOCKED, *reasons, pushed)
    if mine == PASS:
        # After the record, so a host is never enabled that the ledger does
        # not know; a cut between the two runs the test again.
        write_durably(enabled, json.dumps({"schema": 1, "host_id": context.row["host_id"]}) + "\n")
        said = supervise(context.home)
        print(said or "the supervisor did not start: see logs/supervisor.log")
        if said is None:
            return result(BLOCKED, "the host is admitted and its supervisor did not start")
    return result(mine, *reasons)


_STEPS = (_identity, _protections, _tailnet, _tools(4, "common toolchain"), _tools(5, "profile toolchain"),
          _tools(6, "device toolchain"), _clones, _revival, _register, _admission)


def _plain(result: Result) -> dict:
    return {k: v for k, v in asdict(result).items() if k != "code"}


def _log(context: Context, results: list[Result]) -> None:
    path = context.home / "logs" / "setup.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    steps = [_plain(r) for r in results]
    log = {"schema": 1, "host_id": context.row["host_id"] if context.row else None, "steps": steps}
    write_durably(path, json.dumps(log, indent=2) + "\n")


def run(context: Context) -> list[Result]:
    """In order. A refusal stops setup; a blocked step lets the rest run, so the
    ledger records everything that is left to do."""
    for step in _STEPS:
        context.results.append(step(context))
        _log(context, context.results)
        if context.results[-1].state == REFUSED:
            break
    return context.results


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="/vadgr setup")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--clone", required=True, type=Path)      # the documents' clone, with the control branch
    parser.add_argument("--skill", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--host-id")
    parser.add_argument("--control-branch", default="control")
    parser.add_argument("--github-url", default="https://github.com")
    parser.add_argument("--readmit", action="store_true")
    args = parser.parse_args(argv)
    view = LedgerView(args.clone, control_branch=args.control_branch)
    try:
        view.refresh_control()
    except LedgerUnreachable as exc:
        print(ascii_only(str(exc)), file=sys.stderr)
        print("the control branch cannot be read")
        return 7
    host_map = view.host_map_at_tip()
    if host_map is None:
        print("the control branch has no valid host map")
        return 7
    platform = host_platform()
    lock = None
    if platform != "wsl":
        # Setup installs and builds, a heavy cell's work, and two setups on one
        # home would race. A WSL host takes the Windows lock only through the
        # supervisor. A held lock is a reason to run again later,
        # never a wait without end.
        row, _ = identity.identify(host_map, platform, os_hostname(platform), args.host_id)
        lock = machine_lock.MachineLock(args.home, machine_lock.Holder(
            host_id=row["host_id"] if row else "", session="setup", cell="setup",
            started_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), pid=os.getpid()))
        try:
            taken = lock.acquire(timeout_s=0)
        except OSError as exc:
            print(ascii_only(f"the machine lock cannot be taken: {exc}"))
            return 1
        if not taken:
            holder = machine_lock.read_holder(args.home)
            named = f": {holder.cell}" + (f" of {holder.host_id}" if holder.host_id else "") if holder else ""
            print(ascii_only(f"another heavy cell holds the machine lock{named}; run setup again later"))
            return 1
    try:
        if args.readmit:
            # Only now: a run that stops before any step leaves the host as the
            # ledger knows it.
            (args.home / ENABLED_FILE).unlink(missing_ok=True)
        results = run(Context(args.home, host_map, view, platform, args.host_id, run_tool, args.github_url,
                              args.skill))
    finally:
        if lock is not None:
            lock.release()
    for r in results:
        print(ascii_only(f"{r.step} {r.name} {r.state}"))
        for reason in r.reasons:
            print(ascii_only(f"  - {reason}"))
    failed = [r for r in results if r.state in (REFUSED, BLOCKED)]
    return failed[-1].code if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
