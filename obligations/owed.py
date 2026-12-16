"""Who owes which parts of a runbook for the head of an item. It fails closed:
what no reviewed rule exempts, everybody owes. One JSON answer.

    owed.py --key <worktree of the product> --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from gates import repo  # noqa: E402
from gates.desk import Desk, Refused, Unjudged  # noqa: E402
from gates.findings import closures, findings  # noqa: E402
from gates.items import Item, current  # noqa: E402
from gates.repo import Context  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger.records import Record  # noqa: E402
from obligations import heads  # noqa: E402
from verify import cells  # noqa: E402
from verify.parts import PLATFORMS, Runbook, parse  # noqa: E402

RULES = Path(__file__).resolve().parent / "rules.json"
# A dependency, a lock file, a toolchain pin, a packaging input or a CI change: the diff
# shows no gating by platform for those, so no rule exempts anybody from them.
_ALWAYS = re.compile(r"(^|/)(Cargo\.(toml|lock)|pyproject\.toml|requirements[^/]*\.txt|pubspec\.(yaml|lock)|package(-lock)?\.json|"
                     r"[^/]*\.lock|go\.(mod|sum)|rust-toolchain[^/]*|build\.rs|Dockerfile[^/]*|\.tool-versions|install\.(sh|ps1))$|"
                     r"(^|/)(\.github|\.cargo|packaging|legal)/")


# -- the rules ------------------------------------------------------------------------

def checked(rules: object) -> dict:
    if not isinstance(rules, dict) or rules.get("schema") != 1 or not isinstance(rules.get("repos"), dict):
        raise ValueError("the rule file cannot be read")
    for rows in rules["repos"].values():
        for row in rows if isinstance(rows, list) else [None]:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str) or not row["path"].startswith("^") \
                    or not isinstance(row.get("why"), str) or not row["why"] or not isinstance(row.get("owes"), list) \
                    or not set(row["owes"]) <= set(PLATFORMS):
                raise ValueError(f"a rule is not whole: {row}")
            try:
                re.compile(row["path"])
            except re.error as exc:
                raise ValueError(f"a rule is not whole: {row['path']}: {exc}") from exc
    return rules


def read_rules() -> dict:
    return checked(json.loads(RULES.read_text(encoding="utf-8")))


def platforms_of(rules: dict, name: str, paths: list[str]) -> tuple[set[str], str]:
    rows, owes = rules["repos"].get(name, []), set()
    for path in paths:
        row = None if _ALWAYS.search(path) else next((r for r in rows if re.search(r["path"], path)), None)
        if row is None:
            return set(PLATFORMS), f"no rule exempts {path}"
        owes |= set(row["owes"])
    return owes, "by the rules of every changed path"


def parts_of(book: Runbook, rules: dict, name: str, platform: str, changed: list[str] | None,
             proved: dict[str, str]) -> tuple[list[str], str]:
    """What that platform owes. `changed` is since its last proved head, or None when it has
    none; `proved` is the definition of each cell that it proved there."""
    mine = book.owed(platform)
    if not mine:
        return [], "its matrix has no part for this platform"
    if changed is None:
        return mine, "it has proved no head of this item"
    owes, why = platforms_of(rules, name, changed)
    if platform in owes:
        return mine, why
    voided = sorted({c.part for c in book.cells_of(platform) if proved.get(c.id) != c.definition})
    if voided:
        return [p for p in mine if p in voided], "the definition of a cell changed"
    return [], why if changed else "nothing changed since it passed"


def asked(records: list[Record], item: str, platform: str) -> list[str]:
    """The fix of each request of the owner that the conductor relayed and that names the
    platform, or "" while it is open. A request closed by a reply alone asks for no proof."""
    closed, fixes = closures(records, item), []
    for r in findings(records, item):
        if r.kind == "owner-finding" and platform in (r.body.get("platforms") or []):
            how = closed.get(r.body["finding"])
            if how is None or how.get("fix"):
                fixes.append("" if how is None else str(how["fix"]))
    return fixes


# -- the command -----------------------------------------------------------------------

def planned(records: list[Record], c: Context) -> tuple[Item, Runbook]:
    """The item of this worktree of its product, and the runbook at this head."""
    item = current(records, c.worktree.item)
    if item is None or item.epoch != c.worktree.epoch:
        raise Unjudged(f"{c.worktree.item} is not planned under this epoch")
    if c.worktree.repo != item.repo.rpartition("/")[2]:
        raise Unjudged(f"this is no worktree of {item.repo}")
    return item, parse((c.tree / "E2E" / item.minor / "e2e.md").read_text(encoding="utf-8"))


def _primary(desk: Desk) -> dict[str, str]:
    """The host of each platform, or "" when the map has none: the conductor then tells the owner, and gives the
    cells to the first host that comes."""
    host_map = desk.view.host_map()
    if host_map is None:
        raise Unjudged("there is no host map that can be read")
    return dict.fromkeys(PLATFORMS, "") | {h["platform"]: h["host_id"] for h in host_map["hosts"] if h["role"] == "primary"}


def _since(tree: Path, old: str, new: str) -> list[str] | None:
    """What changed since a proved head, or None when that head is not here to compare."""
    try:
        return heads.changed(tree, old, new)
    except gitcmd.GitError:
        return None


def owes(records: list[Record], c: Context, item: Item, book: Runbook, platform: str, final: bool = False) -> tuple[list[str], str]:
    """The parts that a platform owes at this head, and why: the same for the obligation and the own-cells gate."""
    last = cells.last_proved(records, item.item, platform)
    changed = None if last is None else _since(c.tree, last[0], c.head)
    parts, why = parts_of(book, read_rules(), c.worktree.repo, platform, changed, last[1] if last else {})
    if book.owed(platform) and any(not fix or last is None or not heads.holds(c.tree, last[0], fix)
                                   for fix in asked(records, item.item, platform)):
        # His word is that this platform runs it, whatever the rules exempt.
        parts, why = book.owed(platform), f"the owner asked for {platform}"
    if final and book.owed(platform):
        # A computed exemption never replaces the final pass.
        parts, why = book.owed(platform), "the final pass on the final head"
    return parts, why


def raised(desk: Desk, c: Context, final: bool = False) -> list[dict]:
    records = desk.view.all_records()
    item, book = planned(records, c)
    hosts, qualified = _primary(desk), heads.qualified(c.tree, c.head)
    rows = []
    for platform in PLATFORMS:
        parts, why = owes(records, c, item, book, platform, final)
        # The runbook is outside the qualified head, so the definitions say what is asked.
        definitions = {p: {c.id: c.definition for c in book.cells_of(platform, p)} for p in parts}
        rows.append({"what": "cells", "host": hosts[platform], "platform": platform, "parts": parts, "why": why,
                     "definitions": definitions})
        if platform == "wsl" and parts:
            # Building is no cell, so without this nothing tells a Linux host to build.
            rows.append({"what": "wsl-archive", "host": hosts["linux"], "platform": "linux", "parts": [], "why": "WSL owes a cell of it"})
    return [{"item": item.item, "epoch": item.epoch, "head": c.head, "qualified": qualified, "repo": item.repo,
             "branch": c.worktree.branch, **row} for row in rows]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="obligations/owed.py")
    parser.add_argument("--home", type=Path, default=H.default_home())
    for name in ("key", "nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--final", action="store_true")
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        rows = raised(desk, repo.context(desk, args.key, None, merged=True), args.final)
        there = [r.body for r in desk.view.records(host.host_id) if r.kind == "obligation" and not r.opaque]
        desk.append(*(("obligation", row) for row in rows if row not in there))
        got = {"result": "done", "owed": [{k: row[k] for k in ("what", "host", "parts", "why")} for row in rows]}
    except (Unjudged, Refused, ValueError, KeyError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
