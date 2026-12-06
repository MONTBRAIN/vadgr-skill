"""The work item, its states, and the gates that each move needs. One
JSON answer on standard output; exit 0 only when what was asked holds.

    items.py plan --item <id> --epoch <n> --phase <n> --iteration <n> --repo <owner/name> --minor <v>
    items.py move --item <id> --to <state> [--head <commit>] [--why <text>]
    items.py show --item <id>
    each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from gates.findings import still_open  # noqa: E402
from gates.mode import digest  # noqa: E402
from ledger.control import MODE  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger.records import Record  # noqa: E402
from ledger.store import PushOutcome  # noqa: E402
from supervisor.config import Config, read_config  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402
from supervisor.worktrees import holds, refreshed  # noqa: E402

STATES = ("planned", "designed", "implementing", "gated", "proving", "ready", "merged", "released", "closed", "blocked")
TRANSITIONS = {
    "planned": ("designed",), "designed": ("implementing",), "implementing": ("gated",),
    "gated": ("proving", "implementing"), "proving": ("ready", "implementing"), "ready": ("merged", "implementing"),
    "merged": ("released",), "released": ("closed",)}
# What the script wants to see recorded, for the item, the epoch and the head.
REQUIRED = {
    ("planned", "designed"): ("iteration", "pairing", "design-documents", "research-date"),
    ("designed", "implementing"): ("design-review", "owner-design"),
    ("implementing", "gated"): ("suites", "lint", "format", "secrets", "attribution", "style", "commits", "negative-proof",
                                "changelog", "readme", "public-text"),
    ("gated", "proving"): ("own-cells",),
    ("proving", "ready"): ("every-platform", "closing-passes", "ci", "evidence", "code-review"),
    ("ready", "merged"): ("owner-merge", "merged-upstream"),
    ("merged", "released"): ("released-upstream",),
    ("released", "closed"): ("tracker", "clean-trees")}
# The states whose moves forward are of the commit that passed the repository gates.
_ON_GATED_HEAD = ("gated", "proving", "ready")
# The steps of the work that are done before the gates, each recorded.
STEPS = ("analyze", "red", "plan", "implement")
# A judgement of the author's own machine is none.
BY_ANOTHER = frozenset({"code-review"})
_ITEM = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_REPO = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_MINOR = re.compile(r"\A[0-9]+\.[0-9]+\.[0-9]+\Z")
_HEAD = re.compile(r"\A[0-9a-f]{40}\Z")


class Refused(Exception):
    def __init__(self, why: str, missing: list[str] | None = None):
        super().__init__(why)
        self.missing = missing or []


@dataclass(frozen=True)
class Item:
    item: str
    epoch: int
    state: str
    head: str
    from_: str
    why: str
    phase: int
    iteration: int
    repo: str
    minor: str

    def body(self) -> dict:
        return {("from" if k == "from_" else k): v for k, v in asdict(self).items()}

    @classmethod
    def of(cls, body: dict) -> "Item":
        texts = all(isinstance(body.get(k), str) for k in ("item", "state", "head", "from", "why", "repo", "minor"))
        numbers = all(type(body.get(k)) is int for k in ("epoch", "phase", "iteration"))
        if not texts or not numbers or body["state"] not in STATES:
            raise ValueError(f"a record of {body.get('item')} cannot be read")
        return cls(body["item"], body["epoch"], body["state"], body["head"], body["from"], body["why"], body["phase"],
                   body["iteration"], body["repo"], body["minor"])


def current(records: list[Record], item: str) -> Item | None:
    newest: Item | None = None
    for r in records:
        if r.kind != "item" or r.opaque or r.body.get("item") != item:
            continue
        one = Item.of(r.body)
        if newest is None or one.epoch >= newest.epoch:
            newest = one
    return newest


class Items:
    def __init__(self, home: Path, host: H.Host, config: Config):
        self.host = host
        self.view = LedgerView(host.ledger.clone, control_branch=config.control_branch)
        why = refreshed(self.view)
        if why is not None:
            raise Refused(why)
        self.records = self.view.all_records()

    def _mine(self, item: str, epoch: int) -> None:
        if not holds(self.view, self.host.host_id, item, epoch):
            raise Refused(f"this host does not hold epoch {epoch} of {item}")

    def _write(self, item: Item) -> dict:
        self.host.ledger.append("item", item.body())
        outcome = self.host.ledger.push()
        if outcome is not PushOutcome.PUSHED:
            raise Refused(f"the ledger push is {outcome.value}")
        return {"result": "done", "state": item.state, "head": item.head}

    def plan(self, item: str, epoch: int, phase: int, iteration: int, repo: str, minor: str) -> dict:
        if not _ITEM.match(item) or not _REPO.match(repo) or not _MINOR.match(minor) or phase < 0 or iteration < 1:
            raise Refused("give the item, its iteration, its repository as owner/name and its minor")
        self._mine(item, epoch)
        there = current(self.records, item)
        if there is not None and there.epoch == epoch:
            return {"result": "done", "state": there.state, "head": there.head}
        repos = [r.body.get("repos") for r in self.records if r.kind == "assignment" and r.body.get("item") == item
                 and r.body.get("epoch") == epoch]
        if not all(isinstance(names, list) and repo in names for names in repos):
            raise Refused(f"{repo} is not a repository of {item}")
        if there is not None:
            return self._write(replace(there, epoch=epoch))          # what another host did is kept
        return self._write(Item(item, epoch, "planned", "", "", "", phase, iteration, repo, minor))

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
        outcome = self.host.ledger.push()
        if outcome is not PushOutcome.PUSHED:
            raise Refused(f"the ledger push is {outcome.value}")
        return {"result": "done", "step": step}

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
        if item.state == "blocked":
            if to != item.from_ and not (to == "implementing" and to in TRANSITIONS.get(item.from_, ()) and why):
                raise Refused(f"a blocked item returns to {item.from_}, or to implementing for a finding")
            return self._write(replace(item, state=to, from_="", why=why))
        if to not in TRANSITIONS.get(item.state, ()):
            raise Refused(f"{name} does not move from {item.state} to {to}")
        required = REQUIRED.get((item.state, to))
        if not required:
            if not why:
                raise Refused("a move back says why")
            return self._write(replace(item, state=to, why=why))
        if not _HEAD.match(head):
            raise Refused("give the whole commit that the gates ran on")
        if item.state in _ON_GATED_HEAD and head != item.head:
            # Every later gate is of the commit the repository gates passed on.
            raise Refused(f"the gates of {name} passed on {item.head}; a new head goes back to implementing")
        missing = [gate for gate in required if not self._passed(item, head, gate)]
        missing += [f"finding {name}" for name in still_open(self.records, item.item)]
        if to == "gated":
            missing += [f"step {step}" for step in STEPS if step not in self._steps(name)]
        if missing:
            raise Refused("not every gate passed on that head", missing)
        return self._write(replace(item, state=to, head=head, why=why))

    def show(self, name: str) -> dict:
        item = current(self.records, name)
        return {"result": "done", "item": None if item is None else item.body()}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gates/items.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("plan", "move", "step", "show")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        for name in ("item", "nonce", "token"):
            p.add_argument(f"--{name}", required=True)
    for name in ("epoch", "phase", "iteration"):
        made["plan"].add_argument(f"--{name}", required=True, type=int)
    for name in ("repo", "minor"):
        made["plan"].add_argument(f"--{name}", required=True)
    made["step"].add_argument("--name", required=True, choices=STEPS)
    made["step"].add_argument("--note", required=True)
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
            got = work.plan(args.item, args.epoch, args.phase, args.iteration, args.repo, args.minor)
        elif args.what == "move":
            got = work.move(args.item, args.to, args.head, " ".join(args.why.split()))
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
