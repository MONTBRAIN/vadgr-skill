"""Whether a host is out, which it is when it is retired or off the host map. An admission answers a
retirement by its id, since two hosts write the two records and no clock orders them."""

from __future__ import annotations

from commands.view import LedgerView
from ledger import gitcmd
from ledger.records import Record
from ledger.store import Ledger

ENABLED_FILE = "enabled"
RETIRED = "this host is retired: run /vadgr setup --readmit on it"
OFF_MAP = "the host map does not name this host"


def answered(records: list[Record], host: str) -> set[str]:
    """What every admission of that host answered. A later run of setup answers nothing."""
    rows = [r.body.get("answers") for r in records if r.kind == "setup" and not r.opaque and r.host == host and r.body.get("state") == "admitted"]
    return {one for row in rows if isinstance(row, list) for one in row if isinstance(one, str)}


def named_out(records: list[Record], host: str) -> list[str]:
    """The ids of what puts that host out, or asks for it."""
    return sorted(r.id for r in records if r.kind in ("retirement", "retire-request") and not r.opaque and r.body.get("host") == host)


def answers(records: list[Record], host: str, before: set[str]) -> list[str]:
    """What an admission answers: `before` is what its ledger named when its test began. A request that came since is
    newer than the owner's word for this admission, so it holds, and so does the retirement that it gave."""
    named = named_out(records, host)
    since = {r.id for r in records if r.kind == "retire-request" and r.id in named and r.id not in before}
    return [r.id for r in sorted(records, key=lambda r: r.id) if r.id in named and r.id not in since and str(r.body.get("request")) not in since]


def retired(records: list[Record]) -> set[str]:
    rows = [r for r in records if r.kind == "retirement" and not r.opaque and isinstance(r.body.get("host"), str)]
    return {r.body["host"] for r in rows if r.id not in answered(records, r.body["host"])}


def set_up(host_map: dict | None, records: list[Record]) -> list[dict]:
    """The rows of the map whose host was admitted once. Before that there is no machine to judge or to give work."""
    been = {r.host for r in records if r.kind == "setup" and not r.opaque and r.body.get("state") == "admitted"}
    return [h for h in (host_map or {"hosts": []})["hosts"] if h["host_id"] in been]


def why_out(host_map: dict | None, records: list[Record], host: str) -> str | None:
    if host_map is not None and host not in [h["host_id"] for h in host_map["hosts"]]:
        return OFF_MAP
    return RETIRED if host in retired(records) else None


def out_here(ledger: Ledger, control_branch: str) -> str | None:
    """The same for this host, by what its clone has. Nothing is fetched, and what is not there is no reason."""
    view = LedgerView(ledger.clone, control_branch=control_branch)
    try:
        host_map = view.host_map()
    except (gitcmd.GitError, OSError):
        host_map = None
    try:
        records = view.with_own(ledger)
    except (gitcmd.GitError, OSError):
        records = ledger.records(ledger.host_id)     # nothing was ever fetched
    return why_out(host_map, records, ledger.host_id)
