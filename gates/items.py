"""The work item, its states, and the gates that each move needs. One
JSON answer on standard output; exit 0 only when what was asked holds.

    items.py plan --item <id> --epoch <n> --phase <n> --iteration <n> --repo <owner/name> --minor <v>
    items.py move --item <id> --to <state> [--head <commit>] [--why <text>]
    items.py look --item <id> [--cell <id>] --found <text> [--owner phone|prompt|account|change] [--read <document>]...
    items.py show --item <id>
    each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.screen import ascii_only  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.branches import item_id_problem  # noqa: E402
from gates.findings import open_ones, shown, still_open  # noqa: E402
from gates.mode import digest  # noqa: E402
from ledger.control import CEILING, LEVELS, MODE, ceiling_of  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger.store import PushOutcome  # noqa: E402
from obligations.named import by_item  # noqa: E402
from supervisor.blocked import OWNER, blocked  # noqa: E402
from supervisor.config import Config, read_config  # noqa: E402
from supervisor.limits import over  # noqa: E402
from supervisor.plan import values  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402
from supervisor.worktrees import Registry, holds, refreshed  # noqa: E402
from verify.records import ITEM_ID, STATES, TRANSITIONS, Item, Record, current  # noqa: E402
from verify.verdict import MODEL  # noqa: E402

# What the script wants to see recorded, for the item, the epoch and the head.
REQUIRED = {
    ("planned", "designed"): ("iteration", "pairing", "design-documents", "research-date"),
    # Every gate of the design on the one head that moves on: a design gets new heads after its review.
    ("designed", "implementing"): ("iteration", "pairing", "design-documents", "research-date", "design-review", "owner-design"),
    ("implementing", "gated"): ("suites", "lint", "format", "secrets", "attribution", "style", "commits", "negative-proof",
                                "changelog", "readme", "public-text"),
    ("gated", "proving"): ("own-cells",),
    ("proving", "ready"): ("every-platform", "closing-passes", "ci", "evidence", "code-review"),
    ("ready", "merged"): ("owner-merge", "merged-upstream"),
    ("merged", "released"): ("released-upstream",),
    ("released", "closed"): ("tracker", "clean-trees")}
# The states whose moves forward are of the commit that passed the repository gates.
_ON_GATED_HEAD = ("gated", "proving", "ready", "merged", "released")
# The steps of the work that are done before the gates, each recorded.
STEPS = ("analyze", "red", "plan", "implement")
# At the lowest ceiling a host reads, plans, designs and reports, and does none of this.
_WORK = ("implementing", "gated", "proving", "ready")
# The owner is asked only for what no document answers.
_ASKED = ("account", "change")
# A judgement of the author's own machine is none.
BY_ANOTHER = {"code-review"}
# Of a Fable session, which its record names.
BY_FABLE = {"design-review", "code-review"}
# A telephone shows what a look found.
_FOUND = 120
_HEAD = re.compile(r"\A[0-9a-f]{40}\Z")


class Refused(Exception):
    def __init__(self, why: str, missing: list[str] | None = None):
        super().__init__(why)
        self.missing = missing or []


class Items:
    def __init__(self, home: Path, host: H.Host, config: Config):
        self.home, self.host, self.config = Path(home), host, config
        self.view = LedgerView(host.ledger.clone, control_branch=config.control_branch)
        why = refreshed(self.view)
        if why is not None:
            raise Refused(why)
        self.records = self.view.with_own(self.host.ledger)     # the newest result counts, pushed or not yet

    def _mine(self, item: str, epoch: int) -> None:
        if not holds(self.view, self.host.host_id, item, epoch):
            raise Refused(f"this host does not hold epoch {epoch} of {item}")

    def _over(self, item: Item) -> str:
        """Why that item is over a limit, as it would be then. Its own work counts before it is pushed."""
        records = self.view.with_own(self.host.ledger)
        return over([*records, Record("", self.host.host_id, "item", "", item.body())], item.item, self.view.constants())

    def _stop(self, item: Item, why: str) -> None:
        """The owner ends it, by raising the constant."""
        if item.state != "blocked":
            self.host.ledger.append("item", replace(item, state="blocked", from_=item.state, why=why).body())
        self.host.ledger.append("look", {"item": item.item, "epoch": item.epoch, "cell": "", "found": why, "owner": "change",
                                          "read": ["constants.json"]})
        self._pushed()

    def limited(self, held: dict[str, int]) -> None:
        """Blocks each of these items, of this host in that epoch, that is over a limit, once, also
        while no push goes through."""
        of, constants = by_item(self.view.with_own(self.host.ledger)), self.view.constants()
        for name, epoch in held.items():
            its = of(name)
            try:
                item = current(its, name)
                if item is None or item.epoch != epoch or item.state == "blocked":
                    continue
                why = over(its, name, constants)
                if why:
                    self._stop(item, why)
            except (Refused, ValueError):
                continue                 # one item keeps no other from its limit

    def _enter(self, was: Item, item: Item) -> dict:
        why = self._over(item)
        if why:
            self._stop(was if was.state == "blocked" else item, why)
            raise Refused(why)
        return self._write(item)

    def _write(self, item: Item) -> dict:
        self.host.ledger.append("item", item.body())
        self._pushed()
        return {"result": "done", "state": item.state, "head": item.head}

    def _pushed(self) -> None:
        outcome = self.host.ledger.push()
        if outcome is not PushOutcome.PUSHED:
            raise Refused(f"the ledger push is {outcome.value}")

    def plan(self, item: str, epoch: int) -> dict:
        if not ITEM_ID.match(item):
            raise Refused("give the item")
        why = item_id_problem(item)
        if why is not None:
            raise Refused(why)
        self._mine(item, epoch)
        there = current(self.records, item)
        if there is not None and there.epoch == epoch:
            return {"result": "done", "state": there.state, "head": there.head}
        if there is not None:
            return self._write(replace(there, epoch=epoch))          # what another host did is kept
        planned = values(self.records, item)
        if planned is None:
            raise Refused(f"no assignment of {item} names its iteration, its repository and its minor")
        return self._write(Item(item, epoch, "planned", "", "", "", **planned))

    def _machine(self, host_id: str) -> str | None:
        rows = (self.view.host_map() or {"hosts": []})["hosts"]
        return next((h["machine_id"] for h in rows if h["host_id"] == host_id), None)

    def _passed(self, item: Item, head: str, gate: str) -> bool:
        mine, newest = self._machine(self.host.host_id), {}
        for r in self.records:
            b = r.body
            if r.kind != "gate" or r.opaque or (b.get("item"), b.get("epoch"), b.get("gate"), b.get("head")) != (
                    item.item, item.epoch, gate, head):
                continue
            if gate in BY_ANOTHER:
                other = self._machine(r.host)
                if other is None or other == mine:
                    continue
            if gate in BY_FABLE and b.get("result") == "pass" and not MODEL.fullmatch(str(b.get("model"))):
                continue
            # A pass that read a record of his mode holds while that record stands.
            stale = "mode" in b and b["mode"] != digest(self.view.control_text(MODE))
            newest[r.host] = "stale" if stale else b.get("result")
        return bool(newest) and all(result == "pass" for result in newest.values())

    def _steps(self, name: str) -> set:
        return {r.body.get("step") for r in self.records if r.kind == "step" and not r.opaque and r.body.get("item") == name}

    def step(self, name: str, step: str, note: str) -> dict:
        item = current(self.records, name)
        if item is None or not note:
            raise Refused("a step is of a planned item, and says what was done")
        self._mine(name, item.epoch)
        self.host.ledger.append("step", {"item": name, "epoch": item.epoch, "step": step, "note": note})
        self._pushed()
        return {"result": "done", "step": step}

    def _read(self, item: str, name: str) -> str:
        """That name, when it is a file of the documents or of a worktree of the item."""
        documents = self.home / "repos" / self.config.home_repo.rpartition("/")[2]
        for root in (documents, *(Path(w.path) for w in Registry(self.home).read() if w.item == item)):
            path = (root / name).resolve()
            if not Path(name).is_absolute() and path.is_relative_to(root.resolve()) and path.is_file():
                return path.relative_to(root.resolve()).as_posix()
        raise Refused(f"{name!r} is no file of the documents or of a worktree of {item}")

    def look(self, name: str, cell: str, found: str, owner: str, read: list[str]) -> dict:
        """What this host found of the cause of something that it has blocked."""
        if not found:
            raise Refused("a look says what it found")
        if owner in _ASKED and not read:
            raise Refused("look for a ruling first, and name each document that you read with --read")
        read = [self._read(name, one) for one in read]
        if not any((row.item, row.cell) == (name, cell) for row in blocked(self.view.with_own(self.host.ledger), self.host.host_id)):
            raise Refused(f"this host has not blocked {f'{cell} of {name}' if cell else name}")
        epoch = current(self.records, name).epoch
        if not cell:
            self._mine(name, epoch)          # a look at the block of another host would end with `plan`
        self.host.ledger.append("look", {"item": name, "epoch": epoch, "cell": cell, "found": found, "owner": owner, "read": read})
        self._pushed()
        return {"result": "done", "found": found}

    def move(self, name: str, to: str, head: str, why: str) -> dict:
        item = current(self.records, name)
        if item is None:
            raise Refused(f"{name} is not planned")
        self._mine(name, item.epoch)
        if to not in STATES or item.state == "closed":
            raise Refused(f"{name} does not move from {item.state} to {to}")
        if to == "blocked":
            if not why or item.state == "blocked":
                raise Refused("a blocked item says why, once")
            return self._write(replace(item, state="blocked", from_=item.state, why=why))
        if to in _WORK and (ceiling := ceiling_of(self.view.control_text(CEILING))).level == LEVELS[0]:
            raise Refused(f"the ceiling is {ceiling.level}{f', since {ceiling.why}' if ceiling.why else ''}: {name} stays {item.state}")
        if item.state == "blocked":
            # The way back for a finding, and not the way forward of a state whose gates are still owed.
            back = to == "implementing" and to in TRANSITIONS.get(item.from_, ()) and not REQUIRED.get((item.from_, to))
            if to != item.from_ and not (back and why):
                raise Refused(f"a blocked item returns to {item.from_}, or to implementing for a finding of what was implemented")
            return self._enter(item, replace(item, state=to, from_="", why=why))
        if to not in TRANSITIONS.get(item.state, ()):
            raise Refused(f"{name} does not move from {item.state} to {to}")
        required = REQUIRED.get((item.state, to))
        if not required:
            if not why:
                raise Refused("a move back says why")
            return self._enter(item, replace(item, state=to, why=why))
        if not _HEAD.match(head):
            raise Refused("give the whole commit that the gates ran on")
        if item.state in _ON_GATED_HEAD and head != item.head:
            # Every later gate is of the commit the repository gates passed on.
            raise Refused(f"the gates of {name} passed on {item.head}" + ("; a new head goes back to implementing"
                                                                            if item.state in ("gated", "proving", "ready") else ""))
        missing = [gate for gate in required if not self._passed(item, head, gate)]
        missing += [f"finding {name}" for name in still_open(self.records, item.item)]
        if to == "gated":
            missing += [f"step {step}" for step in STEPS if step not in self._steps(name)]
        if missing:
            raise Refused("not every gate passed on that head", missing)
        return self._enter(item, replace(item, state=to, head=head, why=why))

    def show(self, name: str) -> dict:
        item = current(self.records, name)
        return {"result": "done", "item": None if item is None else item.body(),
                "findings": [shown(b, "detail") for b in open_ones(self.records, name)]}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gates/items.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("plan", "move", "step", "look", "show")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        for name in ("item", "nonce", "token"):
            p.add_argument(f"--{name}", required=True)
    made["plan"].add_argument("--epoch", required=True, type=int)
    made["step"].add_argument("--name", required=True, choices=STEPS)
    made["step"].add_argument("--note", required=True)
    made["look"].add_argument("--cell", default="")
    made["look"].add_argument("--found", required=True)
    made["look"].add_argument("--owner", default="", choices=OWNER)
    made["look"].add_argument("--read", default=[], action="append")
    made["move"].add_argument("--to", required=True)
    made["move"].add_argument("--head", default="")
    made["move"].add_argument("--why", default="")
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        config = read_config(args.home)
        if config is None:
            raise Refused("the supervisor's configuration cannot be read")
        why = main_problem(args.home, host_platform(), args.nonce, args.token)
        if why is not None:
            raise Refused(why)
        work = Items(args.home, host, config)
        if args.what == "plan":
            got = work.plan(args.item, args.epoch)
        elif args.what == "move":
            got = work.move(args.item, args.to, args.head, " ".join(args.why.split()))
        elif args.what == "look":
            got = work.look(args.item, args.cell, ascii_only(" ".join(args.found.split()))[:_FOUND], args.owner, args.read)
        elif args.what == "step":
            got = work.step(args.item, args.name, " ".join(args.note.split()))
        else:
            got = work.show(args.item)
    except Refused as exc:
        got = {"result": "refused", "why": str(exc), "missing": exc.missing}
    except (ValueError, gitcmd.GitError, OSError) as exc:
        got = {"result": "refused", "why": str(exc), "missing": []}
    print(json.dumps(got))
    return 0 if got["result"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
