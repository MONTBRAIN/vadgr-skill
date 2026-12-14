"""The results of the cells, and the gates that read them. One JSON answer.

    cells.py record --key <worktree> | --id <what was asked> --part <X> --results <file>
    cells.py approve --key <worktree> --part <X> --platform <p>
    cells.py own-cells | every-platform | closing-passes --key <worktree>
    cells.py evidence --key <worktree> --docs-key <worktree of the documents>
        each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H, told  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from gates import repo  # noqa: E402
from gates.desk import Desk, Refused, Unjudged  # noqa: E402
from gates.repo import Context  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.store import PushOutcome  # noqa: E402
from obligations import carry, heads  # noqa: E402
from obligations.archive import local as archive_path  # noqa: E402
from obligations.handoff import context, find  # noqa: E402
from obligations.named import Asked  # noqa: E402
from obligations.owed import planned  # noqa: E402
from oracle.plans import patch_named  # noqa: E402
from oracle.read import PATCH_LOG  # noqa: E402
from oracle.signals import logged_of  # noqa: E402
from supervisor.scan import Scanner, tailnet  # noqa: E402
from supervisor.worktrees import Registry  # noqa: E402
from verify import cells as rules  # noqa: E402
from verify.cells import CLOSINGS  # noqa: E402,F401  read by callers
from verify.parts import PLATFORMS  # noqa: E402

RESULTS = ("pass", "fail", "blocked", "elsewhere")
_OBSERVED = 2000


def conducts(desk: Desk) -> bool:
    lease = desk.view.lease()
    return lease is not None and lease.holder == desk.host.host_id


# -- a result --------------------------------------------------------------------------

def _evidence(folder: Path, scanner: Scanner, named: object, known: Callable[[str], bool]) -> list[dict]:
    if not isinstance(named, list) or not all(isinstance(n, str) for n in named):
        raise Unjudged("the evidence is a list of files")
    kept, folder = [], folder.resolve()
    for name in named:
        path = (folder / name).resolve()
        place = path.relative_to(folder)                     # outside it, this raises
        if not carry.portable(place.as_posix()):
            raise Unjudged(f"{place.as_posix()} is no name that every platform can write")
        if not path.is_file() or path.stat().st_size == 0:
            raise Unjudged(f"{name} is no captured output of this item")
        data = path.read_bytes()
        why = scanner.found(path.name, data)
        if why is not None:
            raise Unjudged(why)
        if tailnet(data, known) is not None:
            raise Unjudged(f"{path.name} names a machine of a tailnet: write <tailnet address>")
        kept.append({"name": place.as_posix(), "sha256": hashlib.sha256(data).hexdigest(), "blob": rules.blob(data)})
    same = carry.case_clash([one["name"] for one in kept])
    if same is not None:
        raise Unjudged(f"{same} is one file on Windows and macOS with another name")
    return kept


def read_results(folder: Path, scanner: Scanner, ids: list[str], text: str, known: Callable[[str], bool]) -> tuple[dict, str]:
    """Each cell of the part, and what the part is."""
    given = json.loads(text)
    if not isinstance(given, dict) or set(given) != set(ids):
        raise Unjudged(f"give one result for each of {', '.join(ids)}, and no other")
    kept = {}
    for name, row in given.items():
        if not isinstance(row, dict) or row.get("result") not in RESULTS or not isinstance(row.get("observed"), str) \
                or not row["observed"].strip() or len(row["observed"]) > _OBSERVED:
            raise Unjudged(f"{name} does not say its result and what was observed")
        evidence = _evidence(folder, scanner, row.get("evidence"), known)
        if row["result"] == "pass" and not evidence:
            raise Unjudged(f"{name} has no captured output, so it is not a pass")
        kept[name] = {"result": row["result"], "observed": row["observed"].strip(), "evidence": evidence}
    ends = {row["result"] for row in kept.values()}
    if ends == {"elsewhere"}:
        raise Unjudged("no cell of this part ran here")
    return kept, "fail" if "fail" in ends else "blocked" if "blocked" in ends else "pass"


class Cells:
    def __init__(self, desk: Desk, c: Context, asked: Asked | None = None):
        self.desk, self.c, self.asked = desk, c, asked
        self.records = desk.view.all_records()
        self.item, self.book = planned(self.records, c)
        self.qualified = heads.qualified(c.tree, c.head)

    def record(self, part: str, results: Path, artifact: str) -> dict:
        platform = host_platform()
        found = rules.archive(self.records, self.item.item, self.qualified) if platform == "wsl" else None
        if platform == "wsl" and found is None:
            raise Unjudged("no producer for the WSL archive")
        if found is not None and artifact != found.body["sha256"]:
            raise Unjudged("the result is not of the newest archive of this head")
        if found is not None:
            here = archive_path(self.desk.home, found.body)
            if not here.is_file() or hashlib.sha256(here.read_bytes()).hexdigest() != artifact:
                raise Unjudged("fetch the archive first: its bytes are not on this host")
        owed = self.book.owed(platform) if self.asked is None else self.asked.body["parts"] if self.asked.body["platform"] == platform else []
        if part not in owed:
            raise Unjudged(f"{platform} owes no Part {part}")
        ids = self.book.parts()[part]
        folder = self.desk.home / "evidence" / self.item.item
        each, result = read_results(folder, Scanner(self.desk.home), ids, results.read_text(encoding="utf-8"),
                                    repo.held((self.c.tree, self.c.head)))
        names = [one["name"] for row in each.values() for one in row["evidence"]]
        if self.asked is not None and names:
            self.desk.halted()
            carry.push(self.desk.config.store_url, self.desk.home / "carry.git", self.item.item, self.desk.host.host_id, part, folder, names)
        self.desk.append(("cell", {"item": self.item.item, "epoch": self.item.epoch, "platform": platform, "head": self.c.head,
                                   "qualified": self.qualified, "part": part, "cells": each, "result": result, "artifact": artifact,
                                   "definitions": {c.id: c.definition for c in self.book.cells if c.part == part}}))
        return {"result": result, "head": self.c.head, "qualified": self.qualified}

    def _lack(self, part: str, platform: str, cell: str) -> dict:
        """The word of the host that says that its platform does not have that cell."""
        body = rules.newest_results(self.records, self.item.item, platform, self.qualified).get(part, {})
        row = body.get("cells", {}).get(cell, {})
        if row.get("result") != "elsewhere":
            raise Unjudged(f"no result of this head says that {platform} does not have {cell} of Part {part}")
        return {"cell": cell, "why": row["observed"], "definition": body["definitions"].get(cell)}

    def approve(self, part: str, platform: str, cell: str = "") -> dict:
        why = self.book.excluded.get((part, platform))
        if why is None and not cell:
            raise Unjudged(f"the matrix does not exclude Part {part} for {platform}")
        more = self._lack(part, platform, cell) if cell else {"why": why}
        if not conducts(self.desk):
            raise Unjudged("only the conductor approves an exclusion")
        outcome = L.conductor_record(self.desk.host.ledger, "judgement", {"what": "not-needed", "item": self.item.item, "part": part,
                                                                          "platform": platform, **more})
        if outcome is not PushOutcome.PUSHED:
            raise Unjudged(f"the ledger push is {outcome.value}")
        return {"result": "done", **({"why": more["why"]} if cell else {})}

    # -- the gates -----------------------------------------------------------------------

    def own(self) -> str:
        platform = host_platform()
        rows = [r.body for r in self.records if r.kind == "obligation" and not r.opaque and r.body.get("item") == self.item.item
                and r.host == rules.holder(self.records, self.item.item, self.item.epoch) and r.body.get("epoch") == self.item.epoch
                and r.body.get("what") == "cells" and r.body.get("platform") == platform and r.body.get("qualified") == self.qualified]
        if not rows:
            raise Refused("the obligations of this head are not raised")
        left = rules.unproved(self.book, self.records, self.item.item, platform, self.qualified, rows[-1]["parts"])
        if left:
            raise Refused(f"owed and not passed here: {', '.join(left)}")
        return ""

    def every(self) -> str:
        why = rules.every(self.book, self.records, self.item.item, self.qualified)
        if why:
            said = told.for_owner(self.records, [h["host_id"] for h in (self.desk.view.host_map() or {"hosts": []})["hosts"]])
            nobody = [p for p in PLATFORMS if told.no_host(p, self.item.item) in said]
            raise Refused(why + (f"; no host for {', '.join(nobody)}" if nobody else ""))
        return ""

    def closing(self) -> str:
        why = rules.closing(self.book, self.records, self.item.item, self.qualified, self.desk.view.host_map() or {"hosts": []})
        if why:
            raise Refused(why)
        return ""

    @staticmethod
    def _logged(tree: Path, name: str, version: str) -> bool:
        if PATCH_LOG not in heads.blobs(tree, "HEAD", PATCH_LOG):
            return False
        return bool(logged_of(gitcmd.run(tree, "show", f"HEAD:{PATCH_LOG}", timeout=60).stdout, name).get(version))

    def evidence(self, docs_key: str) -> str:
        found = [w for w in Registry(self.desk.home).read() if w.key == docs_key]
        if not found or found[0].item != self.item.item or found[0].repo != self.desk.config.home_repo.rpartition("/")[2]:
            raise Unjudged(f"{docs_key} is no worktree of the documents of this item")
        folder = f"e2e_evidence/{self.item.repo.rpartition('/')[2]}-{self.item.minor}/"
        listed = heads.blobs(Path(found[0].path), "HEAD", folder)
        why = rules.evidence(self.records, self.item.item, self.qualified, set(listed.values()))
        if not why and listed.get(f"{folder}.gitattributes") != rules.blob(rules.ATTRIBUTES):
            why = rules.CONVERTED                   # the rule saw its id; here it is at the top of the folder
        patch = patch_named(self.item.item)
        if not why and patch is not None and not self._logged(Path(found[0].path), *patch):
            why = f"{PATCH_LOG} has no row of {patch[0]} {patch[1]}"
        if why:
            raise Refused(why)
        return ""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="obligations/cells.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("record", "approve", "own-cells", "every-platform", "closing-passes", "evidence")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        for name in ("nonce", "token"):
            p.add_argument(f"--{name}", required=True)
    for name in ("approve", "own-cells", "every-platform", "closing-passes", "evidence"):
        made[name].add_argument("--key", required=True)
    place = made["record"].add_mutually_exclusive_group(required=True)
    place.add_argument("--key")
    place.add_argument("--id")
    for name in ("record", "approve"):
        made[name].add_argument("--part", required=True)
    made["record"].add_argument("--results", required=True, type=Path)
    made["record"].add_argument("--artifact", default="")
    made["approve"].add_argument("--platform", required=True, choices=PLATFORMS)
    made["approve"].add_argument("--cell", default="", help="one that this platform said is elsewhere")
    made["evidence"].add_argument("--docs-key", required=True)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        if getattr(args, "id", None):
            desk.refresh()
            asked = find(desk, args.id, "cells")
            cells = Cells(desk, context(desk, asked), asked)
        else:
            cells = Cells(desk, repo.context(desk, args.key, None, merged=True))
        if args.what == "record":
            got = cells.record(args.part, args.results, args.artifact)
        elif args.what == "approve":
            got = cells.approve(args.part, args.platform, args.cell)
        else:
            decide = {"own-cells": cells.own, "every-platform": cells.every, "closing-passes": cells.closing,
                      "evidence": lambda: cells.evidence(args.docs_key)}[args.what]
            got = desk.judged(cells.item.item, cells.item.epoch, args.what, cells.c.head, decide)
    except (Unjudged, ValueError, KeyError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] in ("pass", "done") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
