"""Live e2e on this host: the real admission cells of the products, at their default heads, from a
temporary home. It clones from GitHub and pushes nothing. On a native host the home gets the Flutter of
setup, and a copy of the Android licences that this account accepted before. In WSL it makes and removes
one distribution of its own.

    python tests/e2e_admission.py --evidence <dir> [--licences <folder>] [--java <folder of a JDK>]
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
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

from commands import admission, clones, probes, protections, throwaway, toolchain  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402

PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile"]
LICENCES = "android licences"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=1200, **kwargs)


def own_tools(home: Path, platform: str, licences: Path | None) -> dict:
    """What step 6 puts into the home itself: its Flutter, and the licences that a person brings."""
    def left() -> list[str]:
        mine = {"flutter", LICENCES}
        return [m.why for m in toolchain.missing(probes.run_tool, platform, 6, home) if m.tool in mine]
    before = left()
    only = [t for t in toolchain.TOOLS if t.name == "flutter"]
    with mock.patch.object(toolchain, "TOOLS", only):
        toolchain.ensure(probes.run_tool, platform, 6, lambda: False, home)
    without = left()
    if licences is not None:
        shutil.copytree(licences, home / "tools" / "android-sdk" / "licenses")
    return {"before": before, "with_flutter": without, "after": left()}


def distributions() -> tuple[bool, bool]:
    """Whether the one of the admission is there, by its own name, and whether its folder is."""
    there = call(["wsl.exe", "-d", throwaway.NAME, "--", "true"]).returncode == 0
    place = call(["wslpath", "-u", throwaway._WHERE]).stdout.strip()
    return there, Path(place).exists()


def main(evidence: Path, licences: Path | None, java: str) -> int:
    run_id = "admission-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    platform = host_platform()
    home = Path(tempfile.mkdtemp(prefix="va-"))
    work = clones.Work(home, "e2e", "nobody", {}, "https://github.com", protections.Api(probes.run_tool),
                       probes.run_tool, time.sleep)
    cells: list[dict] = []
    if java:
        os.environ["JAVA_HOME"] = java
    vadgr = Path(call(["wslpath", "-u", r"C:\vadgr"]).stdout.strip()) if platform == "wsl" else None
    had = vadgr is not None and vadgr.exists()

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    try:
        if platform != "wsl":
            tools = own_tools(home, platform, licences)
            cell("E2E-A0 what step 6 puts in the home", "with nothing both are missing; its Flutter is installed there; the licences are asked for "
                 "until a person brings them", tools, len(tools["before"]) == 2 and len(tools["with_flutter"]) == 1
                 and LICENCES in tools["with_flutter"][0] and tools["after"] == [])
        wanted = {c.product for c in admission.cells_for(platform)}
        used_here = [p for p in PRODUCTS if clones.name_of(p) in wanted]
        for repo in used_here:
            why = clones.ensure_clone(home / "repos" / clones.name_of(repo), work.url(repo), work.url(repo))
            assert why is None, why
        mine = admission.cells_for(platform)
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
        ran = [o for o in outcomes if o.result != "absent"]
        waits = ["wsl-archive"] if platform == "wsl" else [f"vadgr-package-{platform}"]
        cell("E2E-A1 every cell", "each cell of this platform passes, and the one that waits for a script of the product is absent with its reason",
             {"platform": platform, "cells": shown},
             bool(ran) and all(o.result == "pass" for o in ran)
             and [o.id for o in outcomes if o.result == "absent" and "yet" in o.why] == waits and [o.id for o in outcomes] == [c.id for c in mine])
        heads = {}
        for repo in used_here:
            api = call(["gh", "api", f"repos/{repo}/commits/HEAD", "--jq", ".sha"], check=True).stdout.strip()
            used = {o.head for o in outcomes if next(c.product for c in mine if c.id == o.id) == clones.name_of(repo)}
            heads[repo] = {"github": api, "used": sorted(used)}
        cell("E2E-A2 heads", "every cell ran at the head GitHub gives for the default branch", heads,
             all(v["used"] == [v["github"]] for v in heads.values()))
        text = "\n".join(p.read_bytes().decode("utf-8", "replace") for p in logs.glob("*.log"))
        token = call(["gh", "auth", "token"]).stdout.strip()
        cell("E2E-A3 no token", "the host's token is in no log", {"logs": len(list(logs.glob("*.log"))),
                                                                "found": bool(token) and token in text},
             bool(token) and token not in text)
        if platform == "wsl":
            there, folder = distributions()
            cell("E2E-A4 the distribution", "the one that the admission made is gone, and so is its folder", {"there": there, "folder": folder},
                 not there and not folder)
    finally:
        if vadgr is not None and vadgr.exists() and not had:
            vadgr.rmdir()                # made by this run, and empty
        try:
            clones.remove_tree(home)
            left = home.exists()
        except OSError:
            left = True
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": platform, "home_removed": not left,
                  "tools": {"rustc": call(["rustc", "--version"]).stdout.strip() if shutil.which("rustc") else "",
                            "python": sys.version.split()[0], "git": call(["git", "--version"]).stdout.strip()},
                  "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                  "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                  "cells": cells}
        (out / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if not left else "HOME LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--licences", type=Path, help="the folder `licenses` of an SDK where this account accepted them")
    parser.add_argument("--java", default="", help="a JDK 17, where no Java is installed")
    args = parser.parse_args()
    sys.exit(main(args.evidence, args.licences, args.java))
