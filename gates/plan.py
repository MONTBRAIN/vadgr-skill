"""The planning and design gates, for the exact head of the item's worktree of the docs
repository. Each result is recorded; one JSON answer on standard output.

    plan.py <gate> --key <worktree key> --nonce <n> --token <t>
"""

from __future__ import annotations

import re
from datetime import date, timedelta
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.view import LedgerView  # noqa: E402
from gates import repo  # noqa: E402
from gates.desk import Refused, Unjudged  # noqa: E402
from gates.items import Item, current  # noqa: E402
from gates.repo import Context  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger.records import Record  # noqa: E402
from oracle.plans import iterations, patch_named, patched  # noqa: E402

_SECTIONS = ("Purpose", "Research basis", "Interfaces", "File layout", "Data flow", "Key decisions", "Test plan")
_STANDS_IN = re.compile(r"\bTBD\b|\bto be (confirmed|decided|determined)\b|^#+\s*open questions?\b", re.IGNORECASE | re.MULTILINE)
_STARTED = re.compile(r"Iteration research started:\s*(\d{4}-\d{2}-\d{2})")
_TABLE = "### The pairing table"
_PRODUCT_BESIDE = "vadgr"                 # whose routes check_iteration.py reads


def planned_day(records: list[Record], item: str) -> str | None:
    days = [r.at[:10] for r in records if r.kind == "item" and not r.opaque and r.body.get("item") == item]
    return min(days) if days else None


def _documents(c: Context, item: Item) -> dict[str, str]:
    name = item.repo.rpartition("/")[2]
    found = sorted((c.tree / "design").glob(f"phase-{item.phase}-*/{name}/{item.minor}/*.md"))
    if not found:
        raise Refused(f"there is no design of {name} {item.minor} in phase {item.phase}")
    return {p.name: p.read_text(encoding="utf-8") for p in found}


def _prose(text: str) -> str:
    """The text with each code block as one word, so a heading or a question inside it is neither,
    and a section that holds only a block, such as a file tree, is still written."""
    return re.sub(r"^```.*?^```\s*$", "(code)", text, flags=re.MULTILINE | re.DOTALL)


def _sections(text: str) -> dict[str, str]:
    """Each section of the second level."""
    parts = re.split(r"^## +(.+?)\s*$", _prose(text), flags=re.MULTILINE)
    return {name: body for name, body in zip(parts[1::2], parts[2::2])}


# -- the gates ------------------------------------------------------------------------

def _iteration(c: Context, item: Item, records: list[Record]) -> str:
    if patch_named(item.item) is not None:
        return "a patch: no row of the plan names it"
    judge = "scripts/check_iteration.py"
    hit = repo.changes_its_judge(c.changed(), repo.judged_by(c.tree, judge)) if c.head != c.base else None
    if hit is not None:
        raise Refused(f"the head changes {hit}, which judges it")
    # Beside the product as it is now: with no routes to read, that check says nothing.
    home = c.home / "judged" / "planning"
    product = c.home / "repos" / _PRODUCT_BESIDE
    remote = "upstream" if "upstream" in gitcmd.run(product, "remote", timeout=60).stdout.split() else "origin"
    gitcmd.run(product, "fetch", "-q", "--no-tags", "--refmap=", remote, "+HEAD:refs/vadgr-work/beside", timeout=600)
    beside = gitcmd.run(product, "rev-parse", "refs/vadgr-work/beside", timeout=60).stdout.strip()
    tree = repo.exact_tree(c.home / "repos" / c.worktree.repo, home / c.worktree.repo, c.head)
    repo.exact_tree(product, home / _PRODUCT_BESIDE, beside)
    code, said = repo.script(tree / judge, tree, str(item.phase), str(item.iteration))
    if code != 0:
        raise Refused(said)
    return ""


def _pairing(c: Context, item: Item, records: list[Record]) -> str:
    if item.repo.rpartition("/")[2] != "vadgr-mobile":
        return "not a mobile minor"
    path = c.tree / "PLANS.md"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if _TABLE not in text:
        raise Refused("PLANS.md has no pairing table")
    minor, patch = item.minor, patch_named(item.item)
    if patch is not None:                   # the table names the version that it patches
        of = patched(iterations(text), *patch)
        if of is None:
            raise Refused(f"no row of the plan has a version below {patch[1]} on its line")
        minor = of[1]
    table = re.split(r"^#{1,3} ", text.split(_TABLE, 1)[1], flags=re.MULTILINE)[0]
    for line in table.splitlines():
        cells = [part.strip() for part in line.strip().strip("|").split("|")]
        if line.startswith("|") and f"`{minor}`" in cells[0]:
            if len(cells) < 2 or not cells[1]:
                raise Refused(f"the pairing table's row of {minor} names no backing")
            return cells[1]
    raise Refused(f"the pairing table has no row of {minor}")


def _design(c: Context, item: Item, records: list[Record]) -> str:
    for name, text in _documents(c, item).items():
        sections = _sections(text)
        for wanted in _SECTIONS:
            body = next((b for n, b in sections.items() if n.lower().startswith(wanted.lower())), None)
            if body is None or not body.strip():
                raise Refused(f"{name} has no {wanted}")
        prose = _prose(text)              # all of it, the text before its first section too
        found = _STANDS_IN.search(prose) or next((m for m in [re.search(r"\?\s*$", line) for line in prose.splitlines()] if m), None)
        if found is not None:
            raise Refused(f"{name} leaves something undecided")
    return ""


def _research(c: Context, item: Item, records: list[Record]) -> str:
    planned = planned_day(records, item.item)
    for name, text in _documents(c, item).items():
        started = _STARTED.search(text)
        if started is None:
            raise Refused(f"{name} does not say when its research started")
        try:
            day = date.fromisoformat(started.group(1))
        except ValueError:
            raise Refused(f"{name} gives no real day for its research: {started.group(1)}")
        # The item's day is of UTC and the document's of where it was written, so a
        # day earlier can be the same moment.
        if planned is None or day < date.fromisoformat(planned) - timedelta(days=1):
            raise Refused(f"the research of {name} is of {started.group(1)}, before the item was planned on {planned}")
    return ""


GATES: dict[str, Callable[[Context, Item, list[Record]], str]] = {
    "iteration": _iteration, "pairing": _pairing, "design-documents": _design, "research-date": _research}


def _with_item(gate: Callable[[Context, Item, list[Record]], str], view: LedgerView) -> Callable[[Context], str]:
    def run(c: Context) -> str:
        records = view.all_records()
        item = current(records, c.worktree.item)
        if item is None or item.epoch != c.worktree.epoch:
            raise Unjudged(f"{c.worktree.item} is not planned under this epoch")
        if not (c.tree / "PLANS.md").exists() and not (c.tree / "scripts" / "check_iteration.py").exists():
            raise Unjudged("this is not a worktree of the documents")
        return gate(c, item, records)
    return run


def main(argv: list[str]) -> int:
    return repo.judge(argv, "gates/plan.py", lambda view: {n: _with_item(g, view) for n, g in GATES.items()}, sorted(GATES),
                      merged=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
