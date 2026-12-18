"""/vadgr setup: turn this machine into a host."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from time import sleep
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import (admission, check, clones, connectors, expiry, identity, machine_lock, probes,  # noqa: E402
                      protections, register, toolchain)
from commands.host import owners  # noqa: E402
from commands.gone import ENABLED_FILE, answers, named_out, retired  # noqa: E402
from commands.identity import os_hostname  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.screen import ascii_only  # noqa: E402
from commands.steps import (BLOCKED, PASS, REFUSED, TOOL_STEPS, Context, Result, config_of, constants,  # noqa: E402
                            forked, found, machine, on_tailnet, protected, said, tools)
from commands.view import LedgerView  # noqa: E402
from ledger.control import write_durably  # noqa: E402
from ledger.records import Lease, Record  # noqa: E402
from ledger.store import Ledger, LedgerConflict, LedgerUnreachable  # noqa: E402
from ledger import gitcmd  # noqa: E402
from effects.hook import settings  # noqa: E402
from commands.launch import supervise  # noqa: E402
from revival.units import Unit, copy_app, first_pair, keep_path, link_skill  # noqa: E402
from supervisor.pairs import PairStore, SkillClone  # noqa: E402
from supervisor.config import write_config  # noqa: E402

# Written only when the host is admitted, and read by everything that asks
# whether this host is enabled: gone.ENABLED_FILE.


def user_home() -> Path:
    return Path.home()


def is_elevated(run: probes.Run, platform: str) -> bool:
    if platform == "windows":
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    # Never as root: rustup would install for root, and Homebrew refuses root.
    return run(["sudo", "-n", "true"], 30).code == 0


def _identity(context: Context) -> Result:
    row, why = identity.identify(context.host_map, context.platform, os_hostname(context.platform))
    if row is None:
        return Result(1, "identity", REFUSED, [why], 5)
    kept = identity.windows_home(row) or identity.keep(context.home, row)
    if kept is not None:
        return Result(1, "identity", REFUSED, [kept])
    context.row = row
    return Result(1, "identity", PASS)


def _protections(context: Context) -> Result:
    return protected(context, user_home(), connectors.turn_off)


def _tailnet(context: Context) -> Result:
    tailnet = probes.tailnet(context.run)
    key = context.home / "credentials" / "tailscale.key"
    if tailnet.here is None and key.is_file():
        # The key goes by file, so it is in no argument and no process list.
        context.run(["tailscale", "up", f"--auth-key=file:{key}", f"--hostname={context.row['hostname']}"], 120)
        tailnet = probes.tailnet(context.run)
    return on_tailnet(context, tailnet)


def _tools(step: int, name: str):
    def run_step(context: Context) -> Result:
        left = toolchain.ensure(context.run, context.platform, step,
                                lambda: is_elevated(context.run, context.platform), context.home)
        return tools(step, name, left, context.home)
    return run_step


def _join_ledger(context: Context, url: str) -> str | None:
    held, why = constants(context.view)
    if held is None:
        return why
    host_id = context.row["host_id"]
    ledger = Ledger(context.home / "ledger", host_id, url, sleep=sleep, lock_path=context.home / "ledger.lock")
    genesis = Lease(holder=host_id, fencing_number=1, sequence=0, duration_s=held["lease_duration_s"])
    try:
        ledger.create_or_join(genesis)
    except (LedgerUnreachable, LedgerConflict, gitcmd.GitError, OSError) as exc:
        return f"the ledger cannot be joined: {exc}"
    context.ledger = ledger
    return None


def _clones(context: Context) -> Result:
    work = clones.Work(context.home, context.row["host_id"], context.host_map["machine_account"], context.settings,
                       context.base_url, protections.Api(context.run), context.run, sleep)
    context.work, config = work, config_of(work, context.view.control_branch)
    unforked = {repo: clones.ensure_fork(work, repo) for repo in forked(context.settings)}
    reasons = [why for why in unforked.values() if why is not None]
    without = {work.url(repo) for repo, why in unforked.items() if why is not None}
    made = [clones.ensure_clone(context.home / c.path, c.origin, c.upstream) for c in config.clones
            if c.upstream not in without]
    reasons += [why for why in (*made, clones.probe_store(work)) if why is not None]
    if not reasons:
        write_config(context.home, config)
        why = _join_ledger(context, config.ledger_url)
        reasons += [why] if why is not None else []
    return found(7, "forks, clones and the ledger", REFUSED, *reasons)


def _unit(context: Context) -> Unit:
    return Unit(context.platform, context.row["host_id"], context.home, context.run,
                cadence_s=context.view.constants()["revival_cadence_s"], user_home=user_home())


def _starter(context: Context) -> Callable[[], str | None] | None:
    """On Linux and macOS the unit starts the first supervisor, so it is in the tree of every later one: the tree
    that holds the macOS privacy grants, and the graphical session on Linux."""
    return _unit(context).start if context.platform in ("linux", "macos") else None


def _revival(context: Context) -> Result:
    clone = SkillClone(context.skill)
    store, pin = PairStore(context.home, clone), context.view.skill_pin(context.row["host_id"])[0]
    unit = _unit(context)

    def hook() -> str | None:
        path = context.home / "agent" / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        # The skill clone's, which is at the commit of the pair that runs.
        write_durably(path, json.dumps(settings(sys.executable, context.skill, context.home),
                                       indent=2) + "\n")
        return None

    def pair() -> str | None:
        try:
            records = _ledger_now(context)        # it says which commits are bad
        except (LedgerUnreachable, gitcmd.GitError, OSError) as exc:
            return f"the ledger cannot be read: {exc}"
        return first_pair(store, clone, pin, records, context.row["host_id"])

    steps = (pair, lambda: copy_app(store.folder(store.read().installed), context.home), hook, lambda: link_skill(context.home, context.skill),
             lambda: keep_path(context.home), unit.install)
    left = said(toolchain.repaired(lambda: machine(context), context.run, lambda: is_elevated(context.run, context.platform)), context.home)
    why = next((why for step in steps for why in [step()] if why is not None), None)
    return found(8, "supervisor and revival", BLOCKED, *left, why)


def _written(write: Callable[[], str | None]) -> str | None:
    """The reason the records did not reach the ledger, or nothing. A stray
    file in the clone or a git failure is a step's reason, never a crash
    that leaves the step out of setup.json."""
    try:
        return write()
    except (LedgerUnreachable, LedgerConflict, gitcmd.GitError, OSError) as exc:
        return f"the ledger cannot be written: {exc}"


def _ledger_now(context: Context) -> list[Record]:
    view = LedgerView(context.ledger.clone, control_branch=context.view.control_branch)
    view.refresh()
    return view.with_own(context.ledger)


def _is_retired(context: Context) -> bool:
    """By the ledger as it is now. When the fetch fails, so does the push of this step's record, which says why."""
    view = LedgerView(context.ledger.clone, control_branch=context.view.control_branch)
    with contextlib.suppress(LedgerUnreachable, gitcmd.GitError, OSError):
        view.refresh()
    try:
        records = view.with_own(context.ledger)
    except (gitcmd.GitError, OSError):
        records = context.ledger.records(context.ledger.host_id)     # nothing was ever fetched
    return context.ledger.host_id in retired(records)


def _register(context: Context) -> Result:
    if _is_retired(context):
        (context.home / ENABLED_FILE).unlink(missing_ok=True)     # that admission is over: the test runs again
    steps = [_told(r, user_home()) for r in context.results]
    waits = [r for r in context.results if r.state == BLOCKED]
    if (context.home / ENABLED_FILE).exists():
        state, reason = "admitted", ""
    elif waits:
        state, reason = "waiting", waits[0].reasons[0].partition(";")[0]
    else:
        state, reason = "waiting", "the admission test has not run"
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
    before: set[str] = set()
    unread = _written(lambda: before.update(named_out(_ledger_now(context), context.ledger.host_id)))
    if unread is not None:
        return result(BLOCKED, unread)
    outcomes = admission.admit(context.work, context.platform, context.settings["products"])
    failed = [f"{o.id}: {o.why}" for o in outcomes if o.result == "fail"]
    waiting = [f"{o.id}: {o.why}" for o in outcomes if o.result not in ("pass", "absent")]
    if failed:
        state, mine, reasons = "not a host", REFUSED, failed
    elif waiting or not any(o.result == "pass" for o in outcomes):
        state, mine, reasons = "waiting", BLOCKED, waiting or ["no cell of the admission test ran"]
    else:
        state, mine, reasons = "admitted", PASS, []
    steps = [_plain(r) for r in context.results[:-1]]

    def records() -> str | None:
        for o in outcomes:
            context.ledger.append("admission", {"cell": o.id, "result": o.result, "why": o.why, "head": o.head,
                                                "seconds": o.seconds, "count": o.count})
        # Read as late as can be, for a death that the conductor wrote while the test ran.
        done = answers(_ledger_now(context), context.ledger.host_id, before) if state == "admitted" else []
        return register.register(context.ledger, state, reasons[0] if reasons else "", steps, done)

    pushed = _written(records)
    if pushed is not None:
        return result(REFUSED if failed else BLOCKED, *reasons, pushed)
    if mine == PASS:
        # After the record, so a host is never enabled that the ledger does
        # not know; a cut between the two runs the test again.
        write_durably(enabled, json.dumps({"schema": 1, "host_id": context.row["host_id"]}) + "\n")
        said = supervise(context.home, through=_starter(context))
        print(said or "the supervisor did not start: see logs/supervisor.log")
        if said is None:
            return result(BLOCKED, "the host is admitted and its supervisor did not start")
    return result(mine, *reasons)


_STEPS = (_identity, _protections, _tailnet, *(_tools(*step) for step in TOOL_STEPS), _clones, _revival,
          _register, _admission)


def _plain(result: Result) -> dict:
    return {k: v for k, v in asdict(result).items() if k != "code"}


def _told(result: Result, home: Path) -> dict:
    """What the ledger is told of a step: each reason with the account's folder, which names the
    account, as ~. logs/setup.json on this host keeps it as it is."""
    def plain(reason: str) -> str:
        for named in (str(home), home.as_posix()):
            reason = reason.replace(named, "~")
        return reason
    return {**_plain(result), "reasons": [plain(r) for r in result.reasons]}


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


def _said(results: list[Result]) -> int:
    for r in results:
        print(ascii_only(f"{r.step} {r.name} {r.state}"))
        for reason in r.reasons:
            print(ascii_only(f"  - {reason}"))
    failed = [r for r in results if r.state in (REFUSED, BLOCKED)]
    return failed[-1].code if failed else 0


def main(argv: list[str]) -> int:
    # Every check, the expiry date and the supervisor that setup starts then use the login that a
    # reboot keeps, and not a token that the session which runs setup was given.
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        os.environ.pop(name, None)
    owners("/vadgr setup")
    parser = argparse.ArgumentParser(prog="/vadgr setup")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--clone", required=True, type=Path)      # the documents' clone, with the control branch
    parser.add_argument("--control-branch", default="control")
    parser.add_argument("--github-url", default="https://github.com")
    how = parser.add_mutually_exclusive_group()
    how.add_argument("--readmit", action="store_true")
    how.add_argument("--check", action="store_true", help="verify this host and change nothing")
    args = parser.parse_args(argv)
    # One path for the units and the hook, which are read from other folders. It is not resolved: a link
    # or a short name would then give another name than the one that each later step is given.
    args.home = Path(os.path.abspath(args.home.expanduser()))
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
    context = Context(args.home, host_map, view, platform, run_tool, args.github_url, args.home / "skill")
    if args.check:
        return _said(check.check(context))          # no heavy work, so no machine lock
    # Setup installs and builds, a heavy cell's work, and two setups on one home would race.
    # The lock of a WSL host is that of its Windows machine. A held lock is a reason to run
    # again later, never a wait without end.
    row, _ = identity.identify(host_map, platform, os_hostname(platform))
    lock = machine_lock.MachineLock(args.home, machine_lock.Holder(
        host_id=row["host_id"] if row else "", session="setup", cell="setup",
        started_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), pid=os.getpid()))
    try:
        taken = lock.acquire(timeout_s=0)
    except OSError as exc:
        first = "; if this machine has no C:\\vadgr yet, run setup of the Windows host first" if platform == "wsl" else ""
        print(ascii_only(f"the machine lock cannot be taken: {exc}{first}"))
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
        results = run(context)
    finally:
        lock.release()
    return _said(results)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
