"""Live e2e of the watch of the two scheduled workflows, read only with the host's own `gh`.

`since` asks for the last success of real workflows, next to the same fact taken from the whole list
of runs. `stall` runs the chore on a repository whose workflows stopped, with a ledger in memory, and
shows what `status` would. `absent` runs it on files that the repository never had. `costs` downloads
a real artifact, which holds no verdict, through the function that the chore uses. Nothing is written
on GitHub or in a ledger, and the downloads are in a folder the driver removes.

    python tests/e2e_hosted.py --stopped <owner/name> --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from gates import delivery, reviewed  # noqa: E402
from ledger.records import Record  # noqa: E402
from supervisor import hosted  # noqa: E402

PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile", "MONTBRAIN/vadgr-skill"]
HOST = "vadgr-e2e-01"


def get(path: str):
    answer = delivery.api_of().get(path)
    if answer.status != 200:
        raise RuntimeError(f"{path}: {answer.status}")
    return answer.body


def files_of(repo: str) -> list[str]:
    """The workflow files of a repository, without the ones that GitHub makes itself."""
    return [w["path"].rsplit("/", 1)[1] for w in get(f"repos/{repo}/actions/workflows?per_page=100")["workflows"]
            if w["path"].startswith(".github/workflows/")]


def branch_of(repo: str) -> str:
    return get(f"repos/{repo}")["default_branch"]


def since_cell(stopped: str, home: Path) -> dict:
    """The last success of each real workflow is the newest one in the list of all its runs, and a
    workflow with none gives its own start."""
    rows = []
    for repo in [stopped, *PRODUCTS]:
        branch = branch_of(repo)
        for file in files_of(repo):
            got = hosted.since(delivery.api_of(), repo, file, branch)
            runs = get(f"repos/{repo}/actions/workflows/{file}/runs?branch={branch}&per_page=100")
            good = [r for r in runs["workflow_runs"] if r["conclusion"] == "success"]
            if not good and runs["total_count"] > len(runs["workflow_runs"]):
                continue                  # its last success is further back than one page
            start = datetime.fromisoformat(get(f"repos/{repo}/actions/workflows/{file}")["created_at"])
            want = datetime.fromisoformat(good[0]["updated_at"]) if good else start
            rows.append({"workflow": f"{repo}/{file}", "since": str(got), "from": "a success" if good else "its start", "same": got == want})
    return {"rows": rows, "holds": all(r["same"] for r in rows) and {r["from"] for r in rows} >= {"a success"} and len(rows) > 5}


def chore(repo: str, home: Path, conducts: bool):
    """The chore itself with its own thread, and what it recorded and told."""
    ledger: list[Record] = []
    raised: list[list[str]] = []

    def record(kind: str, body: dict) -> None:
        ledger.append(Record(str(len(ledger)), HOST, kind, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), body))
    one = hosted.Hosted(home, delivery.api_of(), docs=lambda: repo, download=delivery.download, mine=lambda: ledger, records=lambda: ledger,
                        record=record, cap=lambda: 40, holds=lambda: conducts, raise_it=lambda *said: raised.append(list(said)),
                        monotonic=time.monotonic)
    return one, ledger, raised


def settle(one) -> str | None:
    """Steps as the cycle does until the reading is done."""
    one.step()
    deadline = time.monotonic() + 120
    while one._flight is not None and time.monotonic() < deadline:
        time.sleep(0.2)
        why = one.step()
    return why if one._flight is None else "the reading did not end"


def stall_cell(stopped: str, home: Path) -> dict:
    """Two real workflows that stopped are one record and two escalations, told once also at a second
    reading, and `status` shows both."""
    with mock.patch.object(hosted, "FILES", tuple(files_of(stopped)[:2])):
        one, ledger, raised = chore(stopped, home, False)
        whys = [settle(one)]
        one._due = None                    # the next reading now, and not in 15 minutes
        whys.append(settle(one))
        lines = hosted.lines(ledger)
        observed = {"files": list(hosted.FILES), "whys": whys, "records": [[r.kind, r.body] for r in ledger], "raised": raised, "status": lines}
    observed["holds"] = whys == [None, None] and len(ledger) == 1 and len(raised) == 2 and len(lines) == 2
    return observed


def absent_cell(stopped: str, home: Path) -> dict:
    """The two files are not in that repository yet, so nothing is recorded or told, by the conductor
    too; a repository that is not there is a failure."""
    one, ledger, raised = chore(stopped, home, True)
    why = settle(one)
    none, more, _ = chore(f"{stopped}-none", home, True)
    failed = settle(none)
    return {"files": list(hosted.FILES), "why": why, "records": len(ledger) + len(more), "raised": raised, "no_repository": failed is not None,
            "holds": why is None and not ledger and not more and not raised and failed is not None}


def costs_cell(stopped: str, home: Path) -> dict:
    """A real artifact goes in the book with no cost, since it is no verdict, and is not downloaded twice."""
    repo, row = next((repo, r) for repo in PRODUCTS for r in get(f"repos/{repo}/actions/artifacts?per_page=100")["artifacts"]
                     if not r["expired"] and r["size_in_bytes"] < 5_000_000
                     and r["workflow_run"]["repository_id"] == r["workflow_run"]["head_repository_id"])
    name, branch, day, real, seen = row["name"], row["workflow_run"]["head_branch"], row["created_at"][:10], delivery.run_tool, []

    def tool(args, timeout_s, cwd=None):
        got = real([name if a == "verdict" else a for a in args], timeout_s)
        if args[:3] == ["gh", "run", "download"]:
            seen.append(got.code)
        return got
    with mock.patch.object(reviewed, "_ARTIFACT", name), mock.patch.object(delivery, "run_tool", tool):
        book = hosted.costs(delivery.api_of(), delivery.download, home, repo, branch, {}, day)
        first = len(seen)
        again = hosted.costs(delivery.api_of(), delivery.download, home, repo, branch, book, day)
    return {"repository": repo, "artifact": name, "day": day, "book": book, "downloads": seen, "left_in_the_home": len(list(home.iterdir())),
            "holds": first > 0 and len(seen) == first and not any(seen) and again == book and str(row["workflow_run"]["id"]) in book
            and all(usd is None for _, usd in book.values()) and not list(home.iterdir())}


def main(stopped: str, evidence: Path) -> int:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / f"hosted-{stamp}"
    out.mkdir(parents=True)
    cells = []
    for name in ("since", "stall", "absent", "costs"):
        ask = globals()[f"{name}_cell"]
        with tempfile.TemporaryDirectory(prefix="vadgr-e2e-") as home:
            got = ask(stopped, Path(home))
        cells.append({"id": name, "expected": " ".join(ask.__doc__.split()), "observed": got, "result": "pass" if got.pop("holds") else "fail"})
        print(f"{name}: {cells[-1]['result']}", flush=True)
    (out / "cells.json").write_text(json.dumps({"schema": 1, "platform": sys.platform, "at": stamp, "cells": cells}, indent=1) + "\n",
                                    encoding="utf-8", newline="\n")
    print(out)
    return 0 if all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stopped", required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    sys.exit(main(args.stopped, args.evidence))
