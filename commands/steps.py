"""The steps of setup: what one finds, and what setup and its check both read."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from commands import awake, clones, probes, protections, shelf, toolchain
from commands.view import LedgerView
from ledger.control import validate_constants
from ledger.store import Ledger
from supervisor.config import Clone, Config

PASS, REFUSED, BLOCKED, NOT_RUN = "pass", "refused", "blocked", "not run"


@dataclass(frozen=True)
class Result:
    step: int
    name: str
    state: str
    reasons: list[str] = field(default_factory=list)
    code: int = 1              # the exit code when the state is not pass


@dataclass
class Context:
    home: Path
    host_map: dict
    view: LedgerView
    platform: str
    run: probes.Run
    base_url: str
    skill: Path                # <home>/skill, the clone the skill runs from
    row: dict | None = None
    settings: dict | None = None
    ledger: Ledger | None = None
    work: clones.Work | None = None
    results: list[Result] = field(default_factory=list)


def found(step: int, name: str, state: str, *reasons: str | None) -> Result:
    """Pass when there is no reason, and else that state."""
    left = [r for r in reasons if r is not None]
    return Result(step, name, state if left else PASS, left)


def protected(context: Context, user_home: Path, connect: Callable[[Path], str | None]) -> Result:
    account, api = context.host_map["machine_account"], protections.Api(context.run)
    settings, reasons = protections.check_records(context.view)
    others = protections.check_token(api, account)
    others += protections.check_owner_credentials(context.run, user_home, context.platform, account)
    reasons += others
    # Only in the agents' own account: the owner keeps his connectors in his.
    kept_on = None if others else connect(user_home)
    reasons += [kept_on] if kept_on else []
    reasons += protections.check_agent(context.run)
    context.settings = settings
    if settings is not None:
        reasons += protections.check_repositories(api, settings, account, context.view.constants())
    return found(2, "credentials and protections", REFUSED, *reasons)


def on_tailnet(context: Context, tailnet: probes.Tailnet) -> Result:
    why = None
    if tailnet.here is None:
        why = tailnet.probe.why
    elif tailnet.here.name.lower() != context.row["hostname"].lower():
        why = "this node's name on the tailnet is not the host name of the host map"
    return found(3, "the tailnet", REFUSED, why)


TOOL_STEPS = ((4, "common toolchain"), (5, "profile toolchain"), (6, "device toolchain"))


def tools(step: int, name: str, left: list[toolchain.Missing], home: Path) -> Result:
    return found(step, name, BLOCKED, *said(left, home))


def said(left: list[toolchain.Missing], home: Path) -> list[str]:
    """Each thing that is missing, and the commands that a person can run for it."""
    def fetched(item: toolchain.Fetch) -> str:
        path = item.path.replace("{home}", home.as_posix())
        return f"download {item.url} to {path} and check that its sha256 is {item.sha256}"

    def run(m: toolchain.Missing) -> str:
        steps = [*(fetched(f) for f in m.fetch), *(subprocess.list2cmdline(c) for c in m.commands)]
        return f"{m.why}; run: {'; '.join(steps)}" if steps else m.why

    return [run(m) for m in left]


def waits_for_login(view: LedgerView, host_id: str) -> bool:
    """Whether the owner accepts that this host waits for a person after a power cut."""
    hosts = (protections.check_records(view)[0] or {}).get("login_by_hand")
    return isinstance(hosts, list) and host_id in hosts


def machine(context: Context) -> list[toolchain.Missing]:
    """What step 8 needs of the machine itself, before anything is installed there."""
    return [*awake.needs(context.run, context.platform, waits_for_login(context.view, context.row["host_id"])),
            *shelf.needs(context.run, context.platform, (Path.home(), context.home))]


def constants(view: LedgerView) -> tuple[dict | None, str | None]:
    """Those of the control branch now, or why there are none. A host never starts on older ones."""
    try:
        held = json.loads(view.control_text("constants.json") or "")
    except (ValueError, RecursionError):
        held = None
    return (None, "constants.json on the control branch is missing or not valid") if validate_constants(held) else (held, None)


def forked(settings: dict) -> list[str]:
    return [*settings["products"], settings["skill"]]      # a host works in its forks


def config_of(work: clones.Work, control_branch: str) -> Config:
    """The clones of a host, and what its supervisor starts from."""
    settings, account = work.settings, work.machine_account
    docs = work.url(settings["docs"])
    kept = [Clone(f"repos/{clones.name_of(r)}", work.url(f"{account}/{clones.name_of(r)}"), work.url(r))
            for r in forked(settings)]
    # The bootstrap made these two clones, the documents' and <home>/skill, with no setting of ours.
    kept += [Clone(f"repos/{clones.name_of(settings['docs'])}", docs, None),
             Clone("skill", work.url(settings["skill"]), None)]
    return Config(docs, control_branch, kept, settings["docs"], work.url(settings["store"]))
