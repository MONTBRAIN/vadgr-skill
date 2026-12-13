"""The conductor gives the next work to a host under an epoch: a patch for a defect of what was
released, then the next minor of the plan. It says once when the plan has none, when a host works on
one that it has no more, and when a merge waits too long for its release. One JSON answer on
standard output.

    assign.py --next [--host <id>]                                --nonce <n> --token <t>
    assign.py --next --request <id> --repo <name> [--host <id>]   --nonce <n> --token <t>
                          a patch for what the owner asked after a merge
    assign.py --check     the same, and gives nothing             --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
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
from fleet import relay  # noqa: E402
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
from supervisor.process import escalate, owner_of  # noqa: E402
from supervisor.shipped import Shipped, shipped  # noqa: E402
from supervisor.spend import github_time  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402


def _refused(why: str) -> dict:
    return {"state": "refused", "why": why}


class _Teller:
    """One escalation for each thing that is wrong with the plan, by whoever conducts."""

    def __init__(self, args, host: H.Host, config, view: LedgerView, now):
        self._args, self._ledger, self._view, self._now = args, host.ledger, view, now
        self._repo, self._runner = config.home_repo, lambda: runner_of(args.home, host, config, args.nonce, args.token)
        self.untold = ""              # why an issue was not made

    def _newest(self, what: str) -> Record | None:
        return P.told(self._view.with_own(self._ledger), what)

    def last(self, what: str, field: str) -> list[str]:
        """The names in the newest judgement of that."""
        with self._ledger.lock:
            newest = self._newest(what)
        names = newest.body.get(field) if newest is not None else None
        return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []

    def _recorded(self, what: str, why: str) -> tuple[datetime, str]:
        """When and why, as the reading was recorded, whoever conducted, so that its issue is one."""
        found = [(datetime.fromisoformat(r.at), str(r.body.get("why"))) for r in self._view.with_own(self._ledger)
                 if r.kind == "escalation" and not r.opaque and r.body.get("condition") == what]
        return max(found, default=(self._now, why))

    def _judge(self, body: dict) -> None:
        outcome = L.conductor_record(self._ledger, "judgement", body)
        if outcome is not PushOutcome.PUSHED:
            raise OSError(f"the ledger push is {outcome.value}")

    def say(self, what: str, why: str, read: object, **more) -> None:
        """`why` is empty when nothing is wrong, and `read` is what that was read from. What was
        read is recorded first, so that it counts though no issue can be made."""
        body = {"what": what, "hash": digest(json.dumps(read, sort_keys=True)) if why else "", **more}
        with self._ledger.lock:
            newest = self._newest(what)
            if (newest.body.get("hash") if newest is not None else "") != body["hash"]:
                if why:
                    self._ledger.append("escalation", {"condition": what, "why": why})
                self._judge({**body, "told": not why})
                newest = self._newest(what)
        if not why or newest.body.get("told") is True:
            return
        when, why = self._recorded(what, why)
        try:
            escalate(self._ledger, self._runner(), self._repo, lambda: when, lambda: owner_of(self._view), recorded=True,
                     reading=newest.id[-8:])(what, why)
        except RuntimeError as exc:
            self.untold = str(exc)
            return
        self._judge({**body, "told": True})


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
    it, teller = found.open, _Teller(args, host, config, view, now)
    products, unread = _read(api, settings["products"])
    state = State(args.home)
    since = _unread_since(state, boot_id(platform), unread)
    lasting = [repo for repo in sorted(since) if monotonic() - since[repo] >= view.constants()["reprobe_interval_s"]]
    teller.say("product-unread", "; ".join(f"{repo}: {unread[repo]}" for repo in lasting), lasting)
    torn = P.defects(records)[1]
    teller.say("defect-unread", f"a record of a defect cannot be read: {', '.join(torn)}" if torn else "", torn)
    # What was told of a product that cannot be read now holds until it is read again.
    astray = P.astray(found.order, found.facts, records, {repo: s.tags for repo, s in products.items()}, set(teller.last("plan-astray", "items")))
    names = [a["item"] for a in astray]
    late = sorted([*_late(products, (now - timedelta(seconds=view.constants()["evidence_soak_attended_s"])).strftime("%Y-%m-%dT%H:%M:%SZ")),
                   *(name for name in teller.last("release-waits", "late") if name.partition("#")[0] in unread)])
    teller.say("plan-astray", f"the plan no longer has {', '.join(names)}, or a release took the number" if names else "", astray, items=names)
    teller.say("release-waits", f"merged and not released for longer than a soak: {', '.join(late)}" if late else "", late, late=late)
    missing = P.unknown(it, settings["products"]) if it is not None else []
    why = "every iteration of the plan is released" if it is None else \
        f"iteration {it.name} names {', '.join(missing)}, and the settings have no such product" if missing else ""
    teller.say("plan-stopped", why, [[(i.name, i.versions) for i in found.order], settings["products"]])
    state.write(P.READ, {"schema": 1, "boot": boot_id(platform), "mono": monotonic(), "unread": since})
    said = {"astray": names, **({"unread": unread} if unread else {}), **({"issue": teller.untold} if teller.untold else {})}
    with host.ledger.lock:            # two calls at once never choose the same one
        records = view.with_own(host.ledger)
        work = _Fixes(host, to, settings["docs"], found.order, products, unread, records, set(names), said)
        if args.request:
            return work.request(args.request, args.repo)
        todo = work.defects()
        if args.check:
            asked = work.given_up()
            said.update({**({"defects": [d.key for d, _ in todo]} if todo else {}), **({"requests": asked} if asked else {})})
        elif todo:
            return work.defect(*todo[0])
        if why:
            return {"state": "stopped", "why": why, **said}
        return _given(args, host, to, it, found.facts, settings, records, said)


def _read(api: Api, repos: list[str]) -> tuple[dict[str, Shipped], dict[str, str]]:
    """What each product shipped, and why for each that cannot be read: that one gets no patch, and it holds nothing else."""
    products, unread = {}, {}
    for repo in repos:
        try:
            products[repo] = shipped(api, repo)
        except ValueError as exc:
            unread[repo] = str(exc)
    return products, unread


def _unread_since(state: State, boot: str | None, unread: dict[str, str]) -> dict[str, float]:
    """Since when each has not been read, on the clock of this boot."""
    last = state.read(P.READ) or {}
    before = last.get("unread") if last.get("boot") == boot and isinstance(last.get("unread"), dict) else {}
    return {repo: before[repo] if type(before.get(repo)) in (int, float) else monotonic() for repo in unread}


def _late(products: dict[str, Shipped], since: str) -> list[str]:
    return [f"{repo}#{row['number']}" for repo, s in products.items() for row in s.waiting if row["merged_at"] < since]


class _Fixes:
    """What asks for a patch, and the item that takes it."""

    def __init__(self, host: H.Host, to: str, docs: str, order: list, products: dict[str, Shipped], unread: dict[str, str],
                 records: list[Record], gone: set[str], said: dict):
        self._ledger, self._to, self._docs, self._order, self._said = host.ledger, to, docs, order, said
        self._products, self._unread, self._records, self._gone = products, unread, records, gone
        self._by_name = {repo.rpartition("/")[2]: repo for repo in (*products, *unread)}
        self._held = P.in_hand(records, gone)

    def _fix(self, repo: str) -> P.Fix | str:
        if repo in self._unread:
            return self._unread[repo]
        return P.fix(self._order, self._records, repo, self._products[repo].tags, self._products[repo].waiting)

    def defects(self) -> list[tuple[P.Defect, P.Fix]]:
        """Each one that asks, that nobody has and that an item can take now, the oldest first."""
        found = []
        for d in P.defects(self._records)[0]:
            repo = self._by_name.get(d.repo)
            if repo in self._products and d.key not in self._held and P.asks(d, self._products[repo].tags, self._products[repo].after):
                into = self._fix(repo)
                if isinstance(into, P.Fix):
                    found.append((d, into))
        return found

    def defect(self, d: P.Defect, into: P.Fix) -> dict:
        detail = f"{', '.join(d.kinds)} at {d.at}: {', '.join(d.sources)}"
        body = {"item": into.item, "epoch": into.epoch, "finding": d.key, "gate": "oracle", "head": "", "kind": "oracle",
                "title": "a defect of what was released", "where": d.repo, "detail": detail[:relay.DETAIL], "observed": 0, "on_demand": False}

        def write() -> PushOutcome:
            self._ledger.append("finding", body)
            return self._ledger.push()
        return self._give(into, d.key, write)

    def _requests(self) -> dict[str, dict]:
        return {str(r.body.get("request")): r.body for r in self._records if r.kind == relay.REQUEST and not r.opaque}

    def given_up(self) -> list[str]:
        """The requests that were given, and that no item has now: it lost its number, or it merged with them open."""
        return sorted(set(self._requests()) & P.given(self._records) - set(self._held))

    def request(self, name: str, repo: str) -> dict:
        asked, full = self._requests().get(name), self._by_name.get(repo)
        if asked is None:
            return _refused(f"there is no request {name}")
        if full is None:
            return _refused(f"{repo} is no product of the settings")
        if name in self._held:
            return _refused(f"{self._held[name]} has {name}")
        into = self._fix(full)
        if isinstance(into, str):
            return {"state": "none", "why": into, **self._said}
        body = relay.finding(into.item, into.epoch, name, str(asked.get("detail")), str(asked.get("where")), "", str(asked.get("from")))
        return self._give(into, name, lambda: L.conductor_record(self._ledger, relay.FINDING, body))

    def _give(self, into: P.Fix, name: str, write) -> dict:
        """The assignment first: a cut after it leaves the defect in nobody's hand, and the next call adds it."""
        got = {"state": "added", "item": into.item, "epoch": into.epoch}
        outcome = PushOutcome.PUSHED
        if into.new is not None:
            body = {"item": into.item, "host": self._to, "epoch": into.epoch, "repos": [into.new["repo"], self._docs], **into.new}
            outcome, got = L.conductor_record(self._ledger, "assignment", body), {**got, "state": "assigned", "host": self._to, **into.new}
        if outcome is PushOutcome.PUSHED:
            outcome = write()
        if outcome is not PushOutcome.PUSHED:
            return _refused(f"the ledger push is {outcome.value}")
        return {**got, "finding": name, **self._said}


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
    how.add_argument("--next", action="store_true", help="give a patch that is asked for, or the first free minor of the open iteration")
    how.add_argument("--check", action="store_true", help="read the plan, and give nothing")
    parser.add_argument("--host", help="with --next, who gets it; this host without it")
    parser.add_argument("--request", help="with --next and --repo, the owner's request that a patch answers")
    parser.add_argument("--repo", help="with --request, the name of the product")
    for name in ("nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    if args.check and args.host:
        parser.error("--check gives nothing to a host")
    if bool(args.request) != bool(args.repo) or args.check and args.request:
        parser.error("--request goes with --next and --repo")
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
