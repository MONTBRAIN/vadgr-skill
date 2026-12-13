"""Live e2e of the host's half of the review, read only with the host's own `gh`.

`reasons` lists the artifacts of a real repository and downloads a real one, through the same
functions that the gate uses; only the artifact's name is another one while no review has run.
`ci` judges real merged heads, next to a second statement of the rule it had before the review
check got its own gate. `review` is asked of a real pull request. Nothing is written on GitHub,
and the downloads are in a folder the driver removes.

    python tests/e2e_reviewed.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from gates import delivery, reviewed  # noqa: E402
from gates.delivery import Delivery  # noqa: E402
from gates.desk import Refused, Unjudged  # noqa: E402
from verify.checks import GREEN  # noqa: E402
from verify.verdict import Verdict, dump  # noqa: E402

PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile", "MONTBRAIN/vadgr-skill"]
PULLS = 5           # the merged ones of each repository


def get(path: str):
    answer = delivery.api_of().get(path)
    if answer.status != 200:
        raise RuntimeError(f"{path}: {answer.status}")
    return answer.body


class Open(Delivery):
    """A merged pull request read as it was while it was open: its head and its checks are the same."""

    def pull(self, repo=None):
        return {**super().pull(repo), "state": "open"}


def said(ask) -> tuple[str, str]:
    try:
        return "pass", ask()
    except Refused as exc:
        return "refused", str(exc)
    except (Unjudged, ValueError) as exc:
        return "error", str(exc)


def before(one: Delivery) -> str:
    """The result of `ci` by the rule that counted every check of the head."""
    rows, total = one.runs(one.item.repo, one.head)
    older = one.read(f"repos/{one.item.repo}/commits/{one.head}/status")
    states = [older["state"]] if older["total_count"] else []
    if len(rows) != total:
        return "error"
    if any(r["status"] == "completed" and r["conclusion"] not in GREEN for r in rows) or any(s not in ("success", "pending") for s in states):
        return "refused"
    if any(r["status"] != "completed" for r in rows) or "pending" in states:
        return "error"
    return "pass" if any(r["conclusion"] == "success" for r in rows) else "refused"


def of(repo: str, pull: dict, kind=Open) -> Delivery:
    return kind(SimpleNamespace(view=None), SimpleNamespace(repo=repo, item="item-1", epoch=1), pull["head"]["sha"], str(pull["number"]))


def reasons_cell(home: Path) -> dict:
    """A real artifact is found in its hour and downloaded, and a file that is no verdict gives no reason."""
    repo, row = next((repo, r) for repo in PRODUCTS for r in get(f"repos/{repo}/actions/artifacts?per_page=100")["artifacts"]
                     if not r["expired"] and r["size_in_bytes"] < 5_000_000)
    name, real, seen = row["name"], delivery.run_tool, []

    def tool(args, timeout_s, cwd=None):
        args = [name if a == "verdict" else a for a in args]
        got = real(args, timeout_s)
        if args[:3] != ["gh", "run", "download"]:
            return got
        folder = Path(args[args.index("-D") + 1])
        seen.append({"exit": got.code, "files": sum(p.is_file() for p in folder.rglob("*")), "under_home": folder.is_relative_to(home)})
        return got
    verdict = Verdict("fail", "claude-fable-5-2", "0" * 64, "1" * 64, "2" * 64, ("diff",))
    check = reviewed.Said("0" * 40, row["created_at"], 1, "fail", dump(verdict), verdict)
    with mock.patch.object(reviewed, "_ARTIFACT", name), mock.patch.object(delivery, "run_tool", tool):
        why = reviewed.reasons(delivery.api_of(), lambda run, folder: Delivery._download(repo, run, folder), home, repo, repo, check)
    missing = Delivery._download(repo, row["workflow_run"]["id"], home)      # that run has no artifact named verdict
    observed = {"repository": repo, "artifact": name, "run": row["workflow_run"]["id"], "downloads": seen, "reasons": why,
                "a_name_the_run_does_not_have": missing, "left_in_the_home": len(list(home.iterdir()))}
    observed["holds"] = bool(seen) and all(s["exit"] == 0 and s["files"] and s["under_home"] for s in seen) and why is None \
        and missing is False and observed["left_in_the_home"] == 0
    return observed


def ci_cell() -> dict:
    """On real merged heads the result is the one the rule before gave."""
    rows = []
    for repo in PRODUCTS:
        merged = [p for p in get(f"repos/{repo}/pulls?state=closed&per_page=30") if p["merged_at"]][:PULLS]
        for pull in merged:
            one = of(repo, pull)
            result, why = said(one.ci)
            rows.append({"pull": f"{repo}#{pull['number']}", "now": result, "why": why, "before": before(one)})
    return {"rows": rows, "holds": len(rows) >= 2 * PULLS and all(
        r["now"] == r["before"] or r["why"] == "no check has run" for r in rows) and any(r["now"] == "pass" for r in rows)}


def review_cell() -> dict:
    """Where the rules name no review app the gate has no answer, and it says so."""
    rows = []
    for repo in PRODUCTS:
        pull = next(p for p in get(f"repos/{repo}/pulls?state=closed&per_page=30") if p["merged_at"])
        result, why = said(of(repo, pull).review)
        rows.append({"pull": f"{repo}#{pull['number']}", "result": result, "why": why})
    return {"rows": rows, "holds": all((r["result"], r["why"]) == ("error", "the rules name no review app") for r in rows)}


def main(evidence: Path) -> int:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / f"reviewed-{stamp}"
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="vadgr-e2e-") as home:
        asks = (("reasons", lambda: reasons_cell(Path(home))), ("ci", ci_cell), ("review", review_cell))
        cells = []
        for name, ask in asks:
            got = ask()
            cells.append({"id": name, "expected": (globals()[f"{name}_cell"].__doc__ or "").strip(), "observed": got,
                          "result": "pass" if got.pop("holds") else "fail"})
            print(f"{name}: {cells[-1]['result']}", flush=True)
    (out / "cells.json").write_text(json.dumps({"schema": 1, "platform": sys.platform, "at": stamp, "cells": cells}, indent=1) + "\n",
                                    encoding="utf-8", newline="\n")
    print(out)
    return 0 if all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    sys.exit(main(parser.parse_args().evidence))
