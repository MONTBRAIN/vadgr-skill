"""What setup would find on this machine. It only reads: each reason is one that setup gives, or
names what setup has still to make."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from commands import clones, connectors, identity, probes, protections, steps, toolchain
from commands.gone import ENABLED_FILE, RETIRED, out_here
from commands.host import control_branch
from commands.identity import os_hostname
from commands.steps import BLOCKED, REFUSED, Context, Result, found
from effects.hook import settings
from ledger import gitcmd
from ledger.store import Ledger
from revival.units import Unit, left_out
from supervisor.config import read_config
from supervisor.pairs import PairStore, SkillClone


def user_home() -> Path:
    return Path.home()


def _clones(context: Context) -> Result:
    def result(*reasons: str | None) -> Result:
        return found(7, "forks, clones and the ledger", REFUSED, *reasons)

    if context.settings is None:
        return result("without the signed settings the repositories are not known")
    work = clones.Work(context.home, context.row["host_id"], context.host_map["machine_account"], context.settings,
                       context.base_url, protections.Api(context.run), context.run, lambda _: None)
    config = steps.config_of(work, context.view.control_branch)
    ledger = context.home / "ledger"
    return result(*(clones.fork_problem(work, repo) for repo in steps.forked(context.settings)),
                  *(clones.clone_problem(context.home / c.path, c.origin, c.upstream) for c in config.clones),
                  clones.store_problem(work), steps.constants(context.view)[1],
                  None if read_config(context.home) == config else "the supervisor's config is not the one that setup writes",
                  None if (ledger / ".git").exists() else "the clone of the ledger is not there")


def _revival(context: Context) -> Result:
    store = PairStore(context.home, SkillClone(context.skill))
    pairs = store.read()
    if pairs is None:
        pair = "the record of the pairs cannot be read"
    elif pairs.installed is None:
        pair = "no pair of the supervisor and the skill is installed"
    else:
        pair = None if store.sound(pairs.installed) else f"the copy of {pairs.installed[:8]} is not whole"
    try:
        held = json.loads((context.home / "agent" / ".claude" / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = None
    hook = None if held == settings(sys.executable, context.skill, context.home) \
        else "the hook of the agent's folder is not the one that setup writes"
    unit = Unit(context.platform, context.row["host_id"], context.home, context.run,
                cadence_s=context.view.constants()["revival_cadence_s"], user_home=user_home())
    return found(8, "supervisor and revival", BLOCKED, *steps.said(steps.machine(context), context.home), pair, hook, *left_out(context.home, context.skill), unit.problem())


def _registered(context: Context) -> Result:
    """By the clone of this host, which wrote those records itself: nothing is fetched."""
    path, host, enabled = context.home / "ledger", context.row["host_id"], (context.home / ENABLED_FILE).exists()
    try:
        ledger = Ledger(path, host, "", lock_path=context.home / "ledger.lock") if (path / ".git").exists() else None
        records = ledger.records(host) if ledger is not None else []
        states = [r.body.get("state") for r in records if r.kind == "setup" and not r.opaque]
        if not states:
            why = "the ledger of this host has no setup record"
        elif out_here(ledger, control_branch(context.home)) == RETIRED:
            why = RETIRED
        elif (states[-1] == "admitted") != enabled:
            why = f"the ledger says {states[-1]}, and this host is {'' if enabled else 'not '}enabled"
        else:
            why = None
    except (gitcmd.GitError, OSError) as exc:
        why = f"the ledger of this host cannot be read: {exc}"
    return found(9, "register and heartbeat", BLOCKED, why)


def check(context: Context) -> list[Result]:
    """Every step, since none acts on what another one found."""
    row, why = identity.identify(context.host_map, context.platform, os_hostname(context.platform))
    if row is None:
        return [Result(1, "identity", REFUSED, [why], 5)]
    context.row = row
    return [found(1, "identity", REFUSED, identity.windows_home(row) or identity.problem(context.home, row)),
            steps.protected(context, user_home(), connectors.problem),
            steps.on_tailnet(context, probes.tailnet(context.run)),
            *(steps.tools(n, name, toolchain.missing(context.run, context.platform, n, context.home, still=True), context.home)
              for n, name in steps.TOOL_STEPS),
            _clones(context), _revival(context), _registered(context),
            found(10, "the admission test", BLOCKED,
                  None if (context.home / ENABLED_FILE).exists() else "this host is not admitted")]
