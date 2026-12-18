"""What authorises an effect, read from a fresh fetch."""

from __future__ import annotations

from typing import Any

from commands.gone import why_out
from commands.view import LedgerView
from effects.branches import ITERATION, archive_ref, design_branch, item_branch
from effects.phone import PHONE
from ledger.records import Record
from ledger.store import LedgerUnreachable
from obligations.named import named
from verify.control import settings
from verify.records import current

LABEL = "vadgr-escalation"
ESCALATION = {"by": "escalation"}


def work_claim(item: str, epoch: int) -> dict:
    return {"by": "assignment", "item": item, "epoch": epoch}


def request_claim(name: str) -> dict:
    return {"by": "request", "id": name}


class Authority:
    def __init__(self, view: LedgerView, host_id: str, home_repo: str):
        self._view, self._host, self._home_repo = view, host_id, home_repo

    def halted(self) -> str | None:
        """Fetches, so it is asked before the claim. It fails closed."""
        try:
            self._view.refresh()
        except LedgerUnreachable as exc:
            return f"the ledger cannot be reached: {exc}"
        halt = self._view.halted()
        return None if halt is None else f"HALT by {halt.who}: {halt.why}"

    def why_not(self, kind: str, fields: dict, claim: dict) -> str | None:
        out = why_out(self._view.host_map(), self._view.all_records(), self._host)
        if out is not None and (claim != ESCALATION or fields.get("title") != f"{self._host}: enabled"):
            return out                   # its one issue says that it is off the map
        if claim == ESCALATION:
            same = kind == "issue" and fields["repo"] == self._home_repo and fields["label"] == LABEL
            return None if same else "an escalation is an issue with its label in the home repository"
        if kind == "issue":
            # A label is dropped in a repository the machine account only reads, so the issue is not found and is opened again.
            return "an issue is only the escalation of this host"
        if claim.get("by") == "assignment":
            return self._assignment(kind, fields, claim.get("item"), claim.get("epoch"))
        if claim.get("by") == "request":
            return self._request(kind, fields, claim.get("id"))
        return "nothing authorises this effect"

    def _request(self, kind: str, fields: dict, name: Any) -> str | None:
        """A review that the holder of the item asked this host for, or the conductor's answer to the owner
        where he asked, and nothing else."""
        if kind == "comment":
            return self._answer(fields, name)
        found = [a.body for a in named(self._view.all_records(), self._host) if a.id == name]
        if found and kind in PHONE and found[0]["what"] in ("closing", "cells"):
            return None
        if kind != "submit-review" or not found or found[0]["what"] != "code-review":
            return "this host was not asked for that"
        if (fields["repo"], fields["head"], fields["host"], fields["gate"]) != (
                found[0]["repo"], found[0]["head"], self._host, found[0]["what"]):
            return "that is not the review that this host was asked for"
        return self._reviewed(fields, found[0]["item"])

    def _answer(self, fields: dict, name: Any) -> str | None:
        """One comment where the owner asked, by the conductor, which answers him."""
        asked = {r.body.get("where") for r in self._view.all_records()
                 if r.kind == "owner-request" and not r.opaque and r.body.get("request") == name}
        if f"{fields['repo']}#{fields['number']}" not in asked:
            return "the owner did not ask that there"
        if any(r.kind == "owner-answer" and not r.opaque and r.body.get("request") == name for r in self._view.all_records()):
            return "the owner was answered already"
        lease = self._view.lease()
        return None if lease is not None and lease.holder == self._host else "only the conductor answers the owner"

    def _reviewed(self, fields: dict, item: str) -> str | None:
        """What a pull request is told of a review is what this host recorded of it."""
        mine = [r.body for r in self._view.records(self._host) if r.kind == "gate" and not r.opaque
                and (r.body.get("item"), r.body.get("gate"), r.body.get("head")) == (item, fields["gate"], fields["head"])]
        if mine and (mine[-1].get("result"), mine[-1].get("why"), mine[-1].get("model")) == (
                "pass", f"{fields['findings']} findings", fields["model"]):
            return None
        return "this host has no record of that review with that count of findings and that model"

    def _assignment(self, kind: str, fields: dict, item: Any, epoch: Any) -> str | None:
        newest: list[dict] = []
        for record in self._view.all_records():
            body = record.body if isinstance(record.body, dict) else {}
            if record.kind != "assignment":
                continue
            if not isinstance(body.get("item"), str):
                return f"an assignment of {item} cannot be read"          # it would else be one of every item
            if body["item"] != item:
                continue
            if record.opaque or type(body.get("epoch")) is not int or not isinstance(body.get("repos"), list):
                return f"an assignment of {item} cannot be read"
            if newest and body["epoch"] < newest[0]["epoch"]:
                continue
            newest = [body] if not newest or body["epoch"] > newest[0]["epoch"] else [*newest, body]
        if {b.get("host") for b in newest} != {self._host} or newest[0]["epoch"] != epoch:
            return f"this host does not hold epoch {epoch} of {item}"
        if kind in PHONE:
            return None
        if fields["repo"] not in newest[0]["repos"]:
            return f"{fields['repo']} is not a repository of {item}"
        if kind == "push-branch" and (why := self._undesigned(item)) is not None:
            docs, unread = self._docs()
            if docs is None or fields["repo"] != docs:
                return unread or why
        branch = fields.get("branch", f"{self._host}/")
        if ITERATION.match(branch):
            why = self._iteration_branch(kind, fields, item, epoch)
            if why is not None:
                return why
        elif not branch.startswith(f"{self._host}/"):
            # What an earlier host of the item pushed there is its holder's to delete, and nothing else.
            records = self._view.all_records()
            if kind != "delete-branch" or not pushed_before(records, item, epoch, fields["repo"], branch):
                return f"{branch} is not a branch of this host"
            return _waits(records, item, epoch, fields["repo"], branch)
        if fields.get("host", self._host) != self._host:
            return "a review is in the name of its own host"
        return self._reviewed(fields, item) if kind == "submit-review" else None

    def _docs(self) -> tuple[str | None, str]:
        """The documents repository of the signed settings, or why it is not known."""
        found, _ = settings(self._view.control_text("authority/settings.json"))
        return (None, "authority/settings.json cannot be read, so the documents repository is not known") if found is None else (found["docs"], "")

    def _undesigned(self, item: str) -> str | None:
        """No code of a product leaves this host before the design of its item passed its gates."""
        try:
            record = current(self._view.all_records(), item)
        except ValueError:
            return f"the record of {item} cannot be read"
        if record is None:
            return f"{item} has no record: its design comes first"
        state = record.from_ if record.state == "blocked" else record.state
        return f"{item} is not implementing yet: its design comes first" if state in ("planned", "designed") else None

    def _iteration_branch(self, kind: str, fields: dict, item: str, epoch: int) -> str | None:
        """None when the branch is the one the item's record names, in a repository of its assignment,
        or its iteration's design branch in the documents repository of the signed settings; and,
        for a push or a deletion, when every push of it by an earlier epoch's own host is archived."""
        records, branch = self._view.all_records(), fields["branch"]
        try:
            record = current(records, item)
        except ValueError:
            return f"the record of {item} cannot be read"
        if record is None:
            return f"{item} has no record yet, so it has no iteration branch"
        if branch == design_branch(record.phase, record.iteration):
            docs, unread = self._docs()
            if docs is None:
                return unread
            if fields["repo"] != docs:
                return f"the design branch is in the documents repository, {docs}, alone"
        elif branch != item_branch(record.phase, record.iteration, item):
            return f"{branch} is not the iteration branch of {item}"
        if kind not in ("push-branch", "delete-branch"):
            return None
        return _waits(records, item, epoch, fields["repo"], branch)


def _waits(records: list[Record], item: str, epoch: int, repo: str, branch: str) -> str | None:
    kept = {r.body.get("ref") for r in records if r.kind == "judgement" and not r.opaque and r.body.get("what") == "archived"}
    waiting = [ref for ref in pushed_before(records, item, epoch, repo, branch) if ref not in kept]
    return None if not waiting else f"{branch} waits for the archive of an earlier epoch's push: {waiting[0]}"


def pushed_before(records: list[Record], item: str, epoch: int, repo: str, branch: str) -> list[str]:
    """The archive ref of each push of this branch of this repository that an earlier epoch of the
    item made from that epoch's own host: what the conductor keeps at a hand-over."""
    hosts: dict[int, str] = {}
    for r in records:
        b = r.body
        if r.kind == "assignment" and not r.opaque and b.get("item") == item and type(b.get("epoch")) is int \
                and isinstance(b.get("host"), str):
            hosts[b["epoch"]] = b["host"]
    refs = []
    for r in records:
        claim = r.body.get("claim") if r.kind == "intent" and not r.opaque and r.body.get("kind") == "push-branch" else None
        fields = r.body.get("fields")
        if not isinstance(claim, dict) or not isinstance(fields, dict) or claim.get("item") != item:
            continue
        before = claim.get("epoch")
        if type(before) is not int or before >= epoch or hosts.get(before) != r.host:
            continue
        if (fields.get("repo"), fields.get("branch")) != (repo, branch):
            continue
        try:
            ref = archive_ref(repo.rpartition("/")[2], item, branch, before, "pushed", r.host)
        except ValueError:
            continue
        if ref not in refs:
            refs.append(ref)
    return refs
