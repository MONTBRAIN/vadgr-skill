"""The conductor relays what the owner asks: his reviews and comments on the open and the merged
pull requests of an iteration, his comments on a report issue, and what he typed into the
conductor's own session, each once, as a record on the ledger. A request on an item is an
`owner-finding` that its assignee closes as any finding, and that names the platforms it
asks for; one on no item is an `owner-request` that the conductor answers. None of them is
an approval: the gates read those from GitHub alone.

    relay.py add [--item <id>] --text <text> --nonce <n> --token <t>
    relay.py requests --nonce <n> --token <t>
    relay.py answered --request <id> --reply <text> --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import LABEL  # noqa: E402
from effects.branches import DESIGN, parsed  # noqa: E402
from gates.desk import Unjudged  # noqa: E402
from gates.findings import findings, still_open  # noqa: E402
from gates.items import Item, current  # noqa: E402
from gates.mode import listed, settings_of  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Record  # noqa: E402
from ledger.store import Ledger, LedgerUnreachable, PushOutcome  # noqa: E402
from supervisor.config import read_config  # noqa: E402
from supervisor.cycle import SAME  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402

FINDING, REQUEST, ANSWER = "owner-finding", "owner-request", "owner-answer"
# Before the merge a request can still change what is built.
OPEN_STATES = ("planned", "designed", "implementing", "gated", "proving", "ready", "blocked")
SESSION = "the conductor's session"
_WORDS = re.compile(r"\b(windows|wsl2?|linux|mac ?os|mac)\b", re.IGNORECASE)
DETAIL = 4000


def _iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def platforms(text: str) -> list[str]:
    named = {m.group(1).lower() for m in _WORDS.finditer(text)}
    return sorted({"macos" if word.startswith("mac") else "wsl" if word.startswith("wsl") else word for word in named})


def finding(item: str, epoch: int, name: str, text: str, where: str, head: str, came: str) -> dict:
    return {"item": item, "epoch": epoch, "finding": name, "gate": "owner-request", "head": head, "kind": "owner",
            "title": "the owner's request", "where": where, "detail": text[:DETAIL], "observed": 0, "on_demand": False,
            "platforms": platforms(text), "from": came}


def open_items(records: list[Record]) -> dict[str, Item]:
    found = {}
    for name in {r.body.get("item") for r in records if r.kind == "item" and not r.opaque and isinstance(r.body.get("item"), str)}:
        try:
            found[name] = current(records, name)
        except ValueError:
            continue                     # it is not known to be open; once it reads again, it is relayed
    return {name: one for name, one in found.items() if one is not None and one.state in OPEN_STATES}


def _relayed(records: list[Record]) -> set[tuple[str, str]]:
    """(item, finding) of every relayed finding, and ("", request) of every request."""
    return {(str(r.body.get("item")), str(r.body.get("finding"))) for r in records if r.kind == FINDING and not r.opaque} | \
        {("", str(r.body.get("request"))) for r in records if r.kind == REQUEST and not r.opaque}


def _comment(c: dict) -> str:
    """A comment's name; an edit gives it a new one, so what he changed is said again."""
    edited = c.get("updated_at")
    return f"comment-{c.get('id')}" + (f"-{edited}" if isinstance(edited, str) else "")


def _owners(rows: list[dict], owner: str) -> list[dict]:
    return [r for r in rows if isinstance(r.get("user"), dict) and str(r["user"].get("login", "")).casefold() == owner.casefold()]


class Relay:
    def __init__(self, ledger: Ledger, view: LedgerView, api, *, holds: Callable[[], bool], home_repo: str,
                 interval_s: float, monotonic: Callable[[], float], date: Callable[[], datetime | None]):
        self._ledger, self._view, self._api, self._holds, self._home = ledger, view, api, holds, home_repo
        self.interval_s, self._monotonic, self._last, self._date = interval_s, monotonic, None, date
        self._read: dict[tuple[str, int], str] = {}         # each merged pull request, as it was when it was relayed

    def step(self) -> str | None:
        if not self._holds():
            return None
        now = self._monotonic()
        if self._last is not None and now - self._last < self.interval_s:
            return SAME
        self._last = now
        try:
            self._view.refresh()
            if self._view.halted() is not None:
                return SAME
            found, read = self.found()
            for kind, body in found:
                outcome = L.conductor_record(self._ledger, kind, body)
                if outcome is not PushOutcome.PUSHED:
                    # Each record that waits costs a retry window; what is in the clone is not written twice.
                    return f"the owner's requests wait: the ledger push is {outcome.value}"
            if read is None:
                return "the merged pull requests are not read: GitHub gives no time"
            self._read = read                 # only now: what was not written is read again
            return None
        except (Unjudged, LedgerUnreachable, ValueError, gitcmd.GitError, OSError) as exc:
            return f"the owner's requests are not relayed: {exc}"
        except L.NotHolder:
            return None                  # the role is gone, and so is the right to relay

    def _records(self) -> list[Record]:
        me = self._ledger.host_id
        return [r for r in self._view.all_records() if r.host != me] + self._ledger.records(me)

    def _said(self, repo: str, number: int, owner: str) -> list[tuple[str, str]]:
        """Each review and comment of his on that pull request, by a name that GitHub keeps."""
        reviews = _owners(listed(self._api, f"repos/{repo}/pulls/{number}/reviews?"), owner)
        inline = listed(self._api, f"repos/{repo}/pulls/{number}/comments?")
        said = []
        for r in reviews:
            parts = [str(r.get("body") or "").strip(), *(f"{c.get('path')}:{c.get('line')}: {c.get('body')}" for c in inline
                                                         if c.get("pull_request_review_id") == r.get("id"))]
            text = "\n".join(p for p in parts if p)
            if text:
                said.append((f"review-{r.get('id')}", text))
        for c in _owners(listed(self._api, f"repos/{repo}/issues/{number}/comments?"), owner):
            if str(c.get("body") or "").strip():
                said.append((_comment(c), str(c["body"]).strip()))
        return said

    def _merged(self, repo: str, owner: str, now: datetime, read: dict) -> list[tuple[str, str, str]]:
        """(name, text, where) of each word of his on the merged pull requests of iteration branches
        that changed in the last soak. A comment changes its pull request."""
        since = _iso(now - timedelta(seconds=self._view.constants()["evidence_soak_attended_s"]))
        settled, found = _iso(now - timedelta(minutes=1)), []
        for pull in listed(self._api, f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&", until=since, by="updated_at"):
            head, number, updated = pull.get("head"), pull.get("number"), str(pull.get("updated_at"))
            if pull.get("merged_at") is None or not isinstance(head, dict) or parsed(str(head.get("ref", ""))) is None \
                    or not isinstance(number, int) or updated < since:
                continue
            if updated < settled:             # a second word in the same minute can leave the time as it was
                read[(repo, number)] = updated
            if self._read.get((repo, number)) != updated:
                found += [(f"owner-{repo.rpartition('/')[2]}-{name}", text, f"{repo}#{number}") for name, text in self._said(repo, number, owner)]
        return found

    def found(self) -> tuple[list[tuple[str, dict]], dict[tuple[str, int], str] | None]:
        """What to record, and each merged pull request that this reads to its end. Without the time of
        GitHub no merged one is read."""
        now = self._date()
        settings = settings_of(self._view)
        owner, docs = settings["owner"], settings["docs"]
        records = self._records()
        live, known = open_items(records), _relayed(records)
        out: list[tuple[str, dict]] = []
        read: dict[tuple[str, int], str] = {}

        def request(name: str, text: str, where: str) -> None:
            known.add(("", name))
            out.append((REQUEST, {"request": name, "where": where, "detail": text[:DETAIL], "from": "github"}))

        def relay(item: Item, name: str, text: str, where: str, head: str) -> None:
            if (item.item, name) not in known:
                known.add((item.item, name))
                out.append((FINDING, finding(item.item, item.epoch, name, text, where, head, "github")))

        for repo in (docs, *settings["products"]):
            for pull in listed(self._api, f"repos/{repo}/pulls?state=open&sort=created&direction=desc&"):
                head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
                named = parsed(str(head.get("ref", "")))
                if named is None or not isinstance(pull.get("number"), int):
                    continue
                phase, number, rest = named
                of = [i for i in live.values() if (i.phase, i.iteration) == (phase, number)]
                # The design in the documents is of every item of the iteration; any other branch, of its item.
                targets = of if (repo, rest) == (docs, DESIGN) else [i for i in of if i.item == rest]
                if not targets:
                    continue
                for said_id, text in self._said(repo, pull["number"], owner):
                    for item in sorted(targets, key=lambda i: i.item):
                        relay(item, f"owner-{repo.rpartition('/')[2]}-{said_id}", text, f"{repo}#{pull['number']}", str(head.get("sha", "")))
            for name, text, where in self._merged(repo, owner, now, read) if now is not None else ():
                if name not in {n for _, n in known}:
                    request(name, text, where)
        # With no home repository there is no report issue.
        for issue in listed(self._api, f"repos/{self._home}/issues?labels={LABEL}&state=open&") if self._home else []:
            if "pull_request" in issue or not isinstance(issue.get("number"), int):
                continue
            for c in _owners(listed(self._api, f"repos/{self._home}/issues/{issue['number']}/comments?"), owner):
                text, name = str(c.get("body") or "").strip(), f"owner-{self._home.rpartition('/')[2]}-{_comment(c)}"
                where = f"{self._home}#{issue['number']}"
                named = [i for n, i in sorted(live.items()) if re.search(rf"(?<![\w.-]){re.escape(n)}(?![\w-])", text)]
                for item in named:
                    relay(item, name, text, where, "")
                if text and not named and name not in {n for _, n in known}:
                    request(name, text, where)
        return out, read if now is not None else None


# -- the conductor's own session --------------------------------------------------------

def add(ledger: Ledger, records: list[Record], item: str | None, text: str) -> dict:
    """What he typed into this session, relayed once. NotHolder on a host that is not the conductor."""
    text = text.strip()
    if not text:
        raise ValueError("give the text he typed")
    base = "owner-session-" + hashlib.sha256(f"{item}\0{text}".encode()).hexdigest()[:12]
    if item is None:
        names = [r.body.get("request") for r in records if r.kind == REQUEST and not r.opaque
                 and str(r.body.get("request")).startswith(base)]
        waiting = [r["request"] for r in requests(records) if str(r["request"]).startswith(base)]
        if waiting:
            return {"request": waiting[0], "already": True}
        name = base if not names else f"{base}-{len(names)}"
        L.conductor_record(ledger, REQUEST, {"request": name, "where": SESSION, "detail": text[:DETAIL], "from": SESSION})
        return {"request": name, "already": False}
    one = open_items(records).get(item)
    if one is None:
        raise ValueError(f"{item} is not an open item")
    # The same words while the first is open are that request; after it closed, a new one.
    names = [r.body.get("finding") for r in findings(records, item) if str(r.body.get("finding")).startswith(base)]
    still = [n for n in still_open(records, item) if n in names]
    if still:
        return {**finding(one.item, one.epoch, still[0], text, SESSION, "", SESSION), "already": True}
    body = finding(one.item, one.epoch, base if not names else f"{base}-{len(names)}", text, SESSION, "", SESSION)
    L.conductor_record(ledger, FINDING, body)
    return {**body, "already": False}


def requests(records: list[Record]) -> list[dict]:
    answered = {r.body.get("request") for r in records if r.kind == ANSWER and not r.opaque}
    seen, left = set(), []
    for r in records:
        if r.kind == REQUEST and not r.opaque and r.body.get("request") not in answered | seen:
            seen.add(r.body.get("request"))
            left.append({k: r.body.get(k) for k in ("request", "where", "detail", "from")})
    return left


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fleet/relay.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("add", "requests", "answered")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        p.add_argument("--nonce", required=True)
        p.add_argument("--token", required=True)
    made["add"].add_argument("--item")
    made["add"].add_argument("--text", required=True)
    made["answered"].add_argument("--request", required=True)
    made["answered"].add_argument("--reply", required=True)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    why = main_problem(args.home, host_platform(), args.nonce, args.token)
    if why is not None:
        print(json.dumps({"result": "error", "why": why}))
        return 1
    config = read_config(args.home)
    view = LedgerView(host.ledger.clone, ledger_branch=host.ledger.branch,
                      control_branch=config.control_branch if config is not None else "control")
    try:
        view.refresh()
        me = host.host_id
        records = [r for r in view.all_records() if r.host != me] + host.ledger.records(me)
        if args.what == "add":
            got = {"result": "done", **add(host.ledger, records, args.item, args.text)}
        elif args.what == "requests":
            got = {"result": "done", "requests": requests(records)}
        else:
            if args.request not in [r["request"] for r in requests(records)]:
                raise ValueError(f"no request {args.request} is waiting")
            L.conductor_record(host.ledger, ANSWER, {"request": args.request, "reply": args.reply.strip()[:DETAIL]})
            got = {"result": "done"}
    except (ValueError, L.NotHolder) as exc:
        got = {"result": "refused", "why": str(exc)}
    except (LedgerUnreachable, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
