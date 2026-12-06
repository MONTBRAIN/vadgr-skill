"""Live e2e on this native host: the real admission cells of the
public products, at their default heads, from a temporary home. It clones
from GitHub and pushes nothing.

    python tests/e2e_admission.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands import admission, clones, probes, protections  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402

PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use"]


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=1200, **kwargs)


def main(evidence: Path) -> int:
    run_id = "admission-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    platform = host_platform()
    home = Path(tempfile.mkdtemp(prefix="va-"))
    work = clones.Work(home, "e2e", "nobody", {}, "https://github.com", protections.Api(probes.run_tool),
                       probes.run_tool, time.sleep)
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    try:
        for repo in PRODUCTS:
            why = clones.ensure_clone(home / "repos" / clones.name_of(repo), work.url(repo), work.url(repo))
            assert why is None, why
        names = {clones.name_of(p) for p in PRODUCTS}
        mine = tuple(c for c in admission.CELLS if c.product in names)
        with mock.patch.object(admission, "CELLS", mine):
            outcomes = admission.admit(work, platform, PRODUCTS)
        logs = home / "logs" / "admission"
        shown = []
        for o in outcomes:
            log = logs / f"{o.id}.log"
            text = log.read_bytes().decode("utf-8", "replace") if log.exists() else ""
            tail = re.sub(re.escape(str(home)) + "|" + re.escape(home.as_posix()), "<home>", text)
            tail = re.sub(re.escape(os.path.expanduser("~")), "<user>", tail)
            shown.append({**dataclasses.asdict(o), "log_lines": len(text.splitlines()),
                          "log_end": tail.splitlines()[-3:] if o.result != "fail" else tail.splitlines()[-25:]})
            print(f"  {o.id}: {o.result} {o.why} ({o.seconds} s, {o.count})", flush=True)
        ran = [o for o in outcomes if o.result != "blocked"]
        cell("E2E-A1 every cell", "each cell of this platform passes, and the installer cell is blocked with its reason",
             {"platform": platform, "cells": shown},
             bool(ran) and all(o.result == "pass" for o in ran)
             and [o.id for o in outcomes if o.result == "blocked"] == ["vadgr-package"])
        heads = {}
        for repo in PRODUCTS:
            api = call(["gh", "api", f"repos/{repo}/commits/HEAD", "--jq", ".sha"], check=True).stdout.strip()
            used = {o.head for o in ran if next(c.product for c in mine if c.id == o.id) == clones.name_of(repo)}
            heads[repo] = {"github": api, "used": sorted(used)}
        cell("E2E-A2 heads", "every cell ran at the head GitHub gives for the default branch", heads,
             all(v["used"] == [v["github"]] for v in heads.values()))
        text = "\n".join(p.read_bytes().decode("utf-8", "replace") for p in logs.glob("*.log"))
        token = call(["gh", "auth", "token"]).stdout.strip()
        cell("E2E-A3 no token", "the host's token is in no log", {"logs": len(list(logs.glob("*.log"))),
                                                                "found": bool(token) and token in text},
             bool(token) and token not in text)
    finally:
        try:
            clones.remove_tree(home)
            left = home.exists()
        except OSError:
            left = True
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "home_removed": not left,
                  "tools": {"rustc": call(["rustc", "--version"]).stdout.strip(),
                            "python": sys.version.split()[0], "git": call(["git", "--version"]).stdout.strip()},
                  "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                  "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                  "cells": cells}
        (out / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if not left else "HOME LEFT", flush=True)
    return 0 if len(cells) == 3 and all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
