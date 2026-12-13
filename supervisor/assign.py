"""The conductor gives the next minor of the plan to a host under an epoch, and says once when the
plan has none, or has one no more that a host works on. One JSON answer on standard output.

    assign.py --next [--host <id>] --nonce <n> --token <t>
    assign.py --check              --nonce <n> --token <t>      the same, and gives nothing
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import Api  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import Authority  # noqa: E402
from effects.run import runner_of  # noqa: E402
from fleet.hand import unfit  # noqa: E402
from gates.desk import Unjudged  # noqa: E402
from gates.mode import current, digest, settings_of  # noqa: E402
from ledger import gitcmd, lease as L  # noqa: E402
from ledger.records import Record  # noqa: E402
from ledger.store import PushOutcome  # noqa: E402
from supervisor import plan as P  # noqa: E402
from supervisor.config import read_config  # noqa: E402
from supervisor.lead import believed  # noqa: E402
from supervisor.machine import boot_id  # noqa: E402
from supervisor.process import escalate  # noqa: E402
from supervisor.spend import github_time  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402


def _refused(why: str) -> dict:
    return {"state": "refused", "why": why}


class _Teller:
    """One escalation for each thing that is wrong with the plan, by whoever conducts."""

    def __init__(self, args, host: H.Host, config, records: list[Record], now):
        self._args, self._host, self._config, self._records, self._now = args, host, config, records, now
        self.untold = ""              # why an issue was not made

    def say(self, what: str, why: str, read: object, **more) -> None:
        """`why` is empty when nothing is wrong, and `read` is what that was read from."""
        newest, key = P.told(self._records, what), digest(json.dumps(read, sort_keys=True)) if why else ""
        if (newest.body.get("hash") if newest is not None else "") == key:
            return
        if why:
            # With no judgement after it, its issue was not made. The record says which one it
            # followed, so no two clocks are compared.
            after, ledger = newest.id if newest is not None else "", self._host.ledger
            if not any(r.kind == "escalation" and not r.opaque
                       and (r.body.get("condition"), r.body.get("why"), r.body.get("after")) == (what, why, after) for r in self._records):
                ledger.append("escalation", {"condition": what, "why": why, "after": after})
                ledger.push()
            runner = runner_of(self._args.home, self._host, self._config, self._args.nonce, self._args.token)
            try:
                escalate(ledger, runner, self._config.home_repo, lambda: self._now, {what}, key[:8])(what, why)
            except RuntimeError as exc:
                self.untold = str(exc)
                return
        outcome = L.conductor_record(self._host.ledger, "judgement", {"what": what, "hash": key, **more})
        if outcome is not PushOutcome.PUSHED:
            raise OSError(f"the ledger push is {outcome.value}")


def assign(args, host: H.Host, config) -> dict:
    platform, to = host_platform(), args.host or host.host_id
    why = main_problem(args.home, platform, args.nonce, args.token)
    if why is not None:
        return _refused(why)
    if not believed(State(args.home), boot_id(platform), monotonic())[0]:
        return _refused("this host does not conduct")
    view = LedgerView(host.ledger.clone, control_branch=config.control_branch)
    why = Authority(view, host.host_id, config.home_repo).halted()      # it fetches
    if why is not None:
        return _refused(why)
    records, api = view.with_own(host.ledger), Api(run_tool)
    now = github_time(api)
    if now is None:
        return _refused("GitHub gives no time")
    row = next((h for h in (view.host_map() or {"hosts": []})["hosts"] if h["host_id"] == to), None)
    why = None if args.check else "it is not in the host map" if row is None \
        else "it builds no package of a minor" if row["profile"] == "cli" else unfit(records, to, now)
    if why is not None:
        return _refused(f"{to} takes no minor: {why}")
    settings, found = settings_of(view), current(args.home, view, api, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    it, teller = found.open, _Teller(args, host, config, records, now)
    astray = P.astray(found.order, found.facts, records)
    names = [a["item"] for a in astray]
    teller.say("plan-astray", f"the plan no longer has {', '.join(names)}" if names else "", astray, items=names)
    missing = P.unknown(it, settings["products"]) if it is not None else []
    why = "every iteration of the plan is released" if it is None else \
        f"iteration {it.name} names {', '.join(missing)}, and the settings have no such product" if missing else ""
    teller.say("plan-stopped", why, [[(i.name, i.versions) for i in found.order], settings["products"]])
    if not teller.untold:
        State(args.home).write(P.READ, {"schema": 1, "boot": boot_id(platform), "mono": monotonic()})
    said = {"astray": names, **({"issue": teller.untold} if teller.untold else {})}
    if why:
        return {"state": "stopped", "why": why, **said}
    with host.ledger.lock:            # two calls at once never choose the same one
        return _given(args, host, to, it, found.facts, settings, view.with_own(host.ledger), said)


def _given(args, host: H.Host, to: str, it, facts, settings: dict, records: list[Record], said: dict) -> dict:
    minors = P.minors(it, facts, settings["products"], records)
    free = [m for m in minors if m.host is None]
    if not free:
        return {"state": "none", "iteration": it.name, "held": {m.item: m.host for m in minors}, **said}
    if args.check:
        return {"state": "free", "iteration": it.name, "free": [m.item for m in free], **said}
    one = free[0]
    values = {"phase": it.phase, "iteration": it.number, "repo": one.repo, "minor": one.minor}
    body = {"item": one.item, "host": to, "epoch": 1, "repos": [one.repo, settings["docs"]], **values}
    outcome = L.conductor_record(host.ledger, "assignment", body)
    if outcome is not PushOutcome.PUSHED:
        return _refused(f"the ledger push is {outcome.value}")
    return {"state": "assigned", "item": one.item, "epoch": 1, "host": to, **values, "free": [m.item for m in free[1:]], **said}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/assign.py")
    parser.add_argument("--home", type=Path, default=H.default_home())
    how = parser.add_mutually_exclusive_group(required=True)
    how.add_argument("--next", action="store_true", help="give the first free minor of the open iteration")
    how.add_argument("--check", action="store_true", help="read the plan, and give nothing")
    parser.add_argument("--host", help="with --next, who gets it; this host without it")
    for name in ("nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    if args.check and args.host:
        parser.error("--check gives nothing to a host")
    host, code = H.opened(args.home)
    if host is None:
        return code
    config = read_config(args.home)
    try:
        got = _refused("the supervisor's configuration cannot be read") if config is None else assign(args, host, config)
    except (Unjudged, L.NotHolder, gitcmd.GitError, OSError, ValueError) as exc:
        got = _refused(str(exc))
    print(json.dumps(got))
    return 1 if got["state"] == "refused" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
