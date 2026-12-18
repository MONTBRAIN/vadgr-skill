"""What may leave with an effect that is authorised: its texts, the commits of a push, and a branch
that is deleted only once it is merged or kept. A reason is for what the session can change; what
GitHub or the ledger does not answer is raised, and then an open intent stays open."""

from __future__ import annotations

from pathlib import Path

from commands.view import LedgerView
from effects.branches import design_branch, item_branch
from effects.github import branch_repo, checked, object_at, rows, text_of
from effects.tools import Tools
from gates.repo import _PRIVATE, PUBLIC         # the verifying job reads both there, by these names
from ledger import gitcmd
from scripts.check_no_ai_attribution import findings
from scripts.check_style import DASHES, ENCODED
from supervisor.scan import Scanner, tailnet
from verify.records import current

_TIMEOUT_S = 60
GATES = ("secrets", "attribution", "style", "public-text")
TEXTS = ("title", "body", "branch")
ONES = ("edit-pull-request", "close-pull-request", "comment", "close-issue")       # each on one number that is there already


class Leaving:
    def __init__(self, view: LedgerView, host_id: str, tools: Tools, scanner: Scanner):
        self._view, self._host, self._tools, self._scanner = view, host_id, tools, scanner

    def why_not(self, kind: str, fields: dict, claim: dict) -> str | None:
        for name in TEXTS if kind != "delete-branch" else ():
            why = self._text(name, fields[name], fields["repo"]) if name in fields else None
            if why is not None:
                return why
        ask = {"push-branch": self._push, "delete-branch": self._deletion, **{name: self._whose for name in ONES}}.get(kind)
        if ask is None:
            return None
        try:
            checked(fields)
        except ValueError as exc:
            return str(exc)
        return ask(fields, claim.get("item"), kind) if kind in ONES else ask(fields, claim.get("item"))

    def _text(self, name: str, text: str, repo: str) -> str | None:
        """The reason never holds what was found, since it can reach the ledger."""
        data = text.encode("utf-8", "replace")
        if tailnet(data) is not None:
            return f"the {name} names a machine of a tailnet: write <tailnet address>"
        if findings(text, name):
            return f"the {name} credits a tool with the work"
        if any(sign in text for sign in DASHES) or any(sign in text.lower() for sign in ENCODED):
            return f"the {name} has a long dash"
        if repo.rpartition("/")[2] in PUBLIC and (found := _PRIVATE.search(text)) is not None:
            return f"the {name} is public and names what is private: {found.group()}"
        return self._scanner.found(f"the {name}", data)

    def _push(self, fields: dict, item: str | None) -> str | None:
        path, commit = Path(self._tools.worktree(fields["repo"])), fields["commit"]
        if gitcmd.run(path, "cat-file", "-e", f"{commit}^{{commit}}", timeout=_TIMEOUT_S, check=False).returncode != 0:
            return f"{commit[:12]} is not in the clone"
        results = {r.body.get("gate"): r.body.get("result") for r in self._view.records(self._host)
                   if r.kind == "gate" and not r.opaque and (r.body.get("item"), r.body.get("head")) == (item, commit)}
        missing = [gate for gate in GATES if results.get(gate) != "pass"]
        if missing:
            return f"not passed on {commit[:12]}: {', '.join(missing)}"
        # The gates know the shape of a credential, and only this scan the values of this host.
        return self._scanner(path, commit, commit)

    def _whose(self, fields: dict, item: str | None, kind: str) -> str | None:
        """The number is a pull request of the item, or a place where somebody asked for an answer."""
        where, records = f"{fields['repo']}#{fields['number']}", self._view.all_records()
        if kind == "comment" and any(r.body.get("where") == where and (r.kind == "owner-request" or r.body.get("item") == item)
                                     for r in records if r.kind in ("owner-request", "owner-finding", "finding") and not r.opaque):
            return None
        record = current(records, item) if item else None
        if record is None:
            return f"{item} has no record, so no pull request of it is known"
        pull = object_at(self._tools, f"repos/{fields['repo']}/pulls/{fields['number']}", missing=True)
        ours = (item_branch(record.phase, record.iteration, item), design_branch(record.phase, record.iteration))
        head = text_of(pull, "head", "ref") if pull is not None else None
        if kind in ("close-pull-request", "close-issue") and head == ours[1]:      # GitHub closes a pull request by either
            return f"{where} is the design pull request of the iteration: every item of it has its design there"
        return None if head in ours else f"{where} is no pull request of {item}"

    def _deletion(self, fields: dict, item: str | None) -> str | None:
        fork, repo, branch = branch_repo(self._tools, fields["repo"]), fields["repo"], fields["branch"]
        ref = object_at(self._tools, f"repos/{fork}/git/ref/heads/{branch}", missing=True)
        if ref is None:
            return None
        tip, records = text_of(ref, "object", "sha"), self._view.all_records()
        if any(r.kind == "judgement" and not r.opaque and (r.body.get("what"), r.body.get("commit")) == ("archived", tip) for r in records):
            return None
        record = current(records, item) if item else None
        if record is None:
            return f"{item} has no record, so no pull request of it is known"
        for head in (item_branch(record.phase, record.iteration, item), design_branch(record.phase, record.iteration)):
            for pull in rows(self._tools, f"repos/{repo}/pulls?head={fork.partition('/')[0]}:{head}&state=closed"):
                if pull.get("merged_at") and self._holds(fork, text_of(pull, "head", "sha"), tip):
                    return None
        return f"{branch} is at {tip[:12]}, which no merged pull request of {item} holds and no archive keeps"

    def _holds(self, fork: str, merged: str, tip: str) -> bool:
        """Whether the merged head is the tip or went on from it, as when another item's work came after."""
        if merged == tip:
            return True
        compared = object_at(self._tools, f"repos/{fork}/compare/{tip}...{merged}", missing=True)
        return compared is not None and text_of(compared, "status") == "ahead"
