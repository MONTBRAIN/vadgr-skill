"""What authorises an effect, read from a fresh fetch."""

from __future__ import annotations

from typing import Any

from commands.view import LedgerView
from effects.phone import PHONE
from ledger.store import LedgerUnreachable
from obligations.named import named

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
        if claim == ESCALATION:
            same = kind == "issue" and fields["repo"] == self._home_repo and fields["label"] == LABEL
            return None if same else "an escalation is an issue with its label in the home repository"
        if claim.get("by") == "assignment":
            return self._assignment(kind, fields, claim.get("item"), claim.get("epoch"))
        if claim.get("by") == "request":
            return self._request(kind, fields, claim.get("id"))
        return "nothing authorises this effect"

    def _request(self, kind: str, fields: dict, name: Any) -> str | None:
        """A review that the holder of the item asked this host for, and nothing else."""
        found = [a.body for a in named(self._view.all_records(), self._host) if a.id == name]
        if found and kind in PHONE and found[0]["what"] in ("closing", "cells"):
            return None
        if kind != "submit-review" or not found or found[0]["what"] != "code-review":
            return "this host was not asked for that"
        if (fields["repo"], fields["head"], fields["host"]) != (found[0]["repo"], found[0]["head"], self._host):
            return "that is not the review that this host was asked for"
        return None

    def _assignment(self, kind: str, fields: dict, item: Any, epoch: Any) -> str | None:
        newest: list[dict] = []
        for record in self._view.all_records():
            body = record.body if isinstance(record.body, dict) else {}
            if record.kind != "assignment" or body.get("item", item) != item:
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
        if not fields.get("branch", f"{self._host}/").startswith(f"{self._host}/"):
            return f"{fields['branch']} is not a branch of this host"
        if fields.get("host", self._host) != self._host:
            return "a review is in the name of its own host"
        return None
