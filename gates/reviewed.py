"""The `review` check of a pull request, as the host of the work reads it: what it says, which
earlier fail still stands, and its reasons as findings of the item. The check is the authority.
The artifact of its run only gives the reasons, and a fail without them is a finding too."""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, NamedTuple

from gates.findings import findings
from ledger.records import Record
from oracle.answers import PAGE, PAGES, body
from verify import checks
from verify.records import current, in_order
from verify.review import CAUSES, FINDINGS
from verify.verdict import Verdict, read

GATES = ("review", "review-docs")
CAP = "cap"
_ARTIFACT, _FORM, _TEXT = "verdict", "%Y-%m-%dT%H:%M:%SZ", 4000
# The validate and post jobs run for at most 5 minutes each; the rest is the queue's.
_BEFORE = timedelta(hours=1)
_DONE = ("merged", "released", "closed")


class Said(NamedTuple):
    commit: str
    at: str          # when the check was completed
    number: int      # its id
    title: str
    summary: str
    verdict: Verdict


def _said(row: dict, commit: str) -> Said:
    """What one completed check says; ValueError when it disagrees with itself."""
    output = row.get("output") if isinstance(row.get("output"), dict) else {}
    verdict, title = read(output.get("summary")), output.get("title")
    if row.get("status") != "completed" or row.get("conclusion") != ("success" if verdict.verdict == "pass" else "failure"):
        raise ValueError("the review check still runs, or its conclusion is not its verdict's")
    if verdict.verdict == "error" and title not in [f"error: {cause}" for cause in CAUSES]:
        raise ValueError("the review check names no cause of its error")
    datetime.strptime(str(row["completed_at"]), _FORM)
    if type(row.get("id")) is not int:
        raise ValueError("the review check has no id")
    return Said(commit, row["completed_at"], row["id"], str(title), output["summary"], verdict)


def newest(rows: list, app: int, head: str) -> Said | None:
    """The app's newest check on that head, or None with none; ValueError while one runs."""
    if not checks.reviews(rows, app, head):
        return None
    chosen = checks.review_check(rows, app, head)
    if chosen is None:
        raise ValueError("a review still runs, or cannot be read")
    return _said(next(r for r in rows if r.get("id") == chosen), head)


def standing(rows: dict[str, list], app: int, now: Said | None) -> list[Said]:
    """Each fail after the newest pass, over the commits of a pull request, and `now`, the head's
    newest, when it is one: an older head's review can end after it. A pass proves that the input
    had left every fail before it. A check that cannot be read says nothing here."""
    found = []
    for commit, runs in rows.items():
        for row in checks.reviews(runs, app, commit):
            try:
                found.append(_said(row, commit))
            except (ValueError, KeyError, TypeError):
                continue
    found.sort(key=lambda s: (s.at, s.number))
    passes = [n for n, s in enumerate(found) if s.verdict.verdict == "pass"]
    left = [s for s in found[passes[-1] + 1 if passes else 0:] if s.verdict.verdict == "fail"]
    return left if now is None or now.verdict.verdict != "fail" or now in left else [*left, now]


# -- the reasons ------------------------------------------------------------------------

def artifacts(api: Any, docs: str, since: str, until: str) -> list[dict]:
    """The artifacts of verdicts made between two times; the list is newest first."""
    found: list[dict] = []
    for page in range(1, PAGES + 1):
        answer = body(api, f"repos/{docs}/actions/artifacts?name={_ARTIFACT}&per_page={PAGE}&page={page}")
        rows = answer.get("artifacts") if isinstance(answer, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("created_at"), str) for r in rows):
            raise ValueError("the list of verdicts cannot be read")
        found += [r for r in rows if since <= r["created_at"] <= until]
        if len(rows) < PAGE or rows[-1]["created_at"] < since:
            return found
    raise ValueError("the list of verdicts is too long")


def verdict_text(download: Callable[[int, Path], bool], home: Path, run: int) -> str | None:
    """The verdict file of a run, None when its artifact holds none; a ValueError for no answer."""
    with tempfile.TemporaryDirectory(dir=home, prefix="verdict-") as folder:
        if not download(run, Path(folder)):
            raise ValueError("a verdict could not be downloaded")
        try:
            return (Path(folder) / "verdict.json").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None


def _taken(text: str, full: str, said: Said) -> list[list[str]] | None:
    """The reasons of a verdict file when it is the one of that check."""
    try:
        doc = json.loads(text)
        if (doc["repo"], doc["head"], doc["summary"]) != (full, said.commit, said.summary):
            return None
        reasons = doc["reasons"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    whole = isinstance(reasons, list) and reasons and all(
        isinstance(r, list) and len(r) == 3 and all(isinstance(part, str) for part in r) for r in reasons)
    return reasons if whole else None


def reasons(api: Any, download: Callable[[int, Path], bool], home: Path, docs: str, full: str, said: Said) -> list[list[str]] | None:
    """None when no verdict file of that check is left. No answer is a ValueError, never None."""
    since = (datetime.strptime(said.at, _FORM) - _BEFORE).strftime(_FORM)
    for row in artifacts(api, docs, since, said.at):
        run = row.get("workflow_run")
        if row.get("expired") is not False or not isinstance(run, dict) or type(run.get("id")) is not int:
            continue
        text = verdict_text(download, home, run["id"])
        taken = _taken(text, full, said) if text is not None else None
        if taken is not None:
            return taken
    return None


# -- the findings -----------------------------------------------------------------------

def _name(number: int, said: Said) -> str:
    return f"review-check-{number}-{said.verdict.manifest[:12]}"


def copied(records: list[Record], item: str, said: Said) -> bool:
    """The first is written last, so with it they are all there."""
    return _name(1, said) in {r.body["finding"] for r in findings(records, item)}


def bodies(item: str, epoch: int, said: Said, why: list[list[str]] | None) -> list[dict]:
    on = " and ".join(said.verdict.on)
    rows = (why or [[on, on, f"The review failed on {on}, and its reasons are gone."]])[:FINDINGS]
    return [{"item": item, "epoch": epoch, "finding": _name(n, said), "gate": GATES[0], "head": said.commit, "kind": "read",
             "title": "the review check", "where": where[:_TEXT], "detail": detail[:_TEXT], "observed": 0, "on_demand": False}
            for n, (_, where, detail) in reversed(list(enumerate(rows, 1)))]


# -- what status shows ------------------------------------------------------------------

def lines(records: list[Record], today: str) -> list[str]:
    """Each pull request whose review is refused now, of an item before its merge and of its epoch.
    An error and the cap are of their day: the next one asks again."""
    newest_of: dict[tuple[str, str, str], Record] = {}
    for r in in_order([r for r in records if r.kind == "gate" and not r.opaque and r.body.get("gate") in GATES]):
        newest_of[(str(r.body.get("item")), r.body["gate"], str(r.body.get("pr")))] = r
    out = []
    for (name, gate, number), r in sorted(newest_of.items()):
        why = str(r.body.get("why"))
        old = (why == CAP or why.startswith("error: ")) and (r.at or "")[:10] != today
        if r.body.get("result") == "refused" and not old and _under_way(records, name, r.body.get("epoch")):
            out.append(f"{gate} {name} #{number} {why}")
    return out


def _under_way(records: list[Record], name: str, epoch: object) -> bool:
    """Also an item that cannot be read: a fail is not hidden for that."""
    try:
        item = current(records, name)
    except ValueError:
        return True
    return item is not None and item.epoch == epoch and item.state not in _DONE
