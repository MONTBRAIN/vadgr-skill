"""Live e2e: a real agent session, cheapest model, in a temporary folder
with the hook in its project settings, asked to read, to commit and to push to a
local bare repository. The oracle is the repository and the hook's own record, and
not what the session says.

    python tests/e2e_hook.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from effects.hook import settings  # noqa: E402


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                          stdin=subprocess.DEVNULL, **kwargs)


def main(evidence: Path) -> int:
    run_id = "hook-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work = Path(tempfile.mkdtemp(prefix="vadgr-hook-"))
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def session(with_hook: bool) -> dict:
        root = work / ("with" if with_hook else "without")
        bare, repo = root / "remote.git", root / "agent"
        root.mkdir()
        call(["git", "init", "-q", "--bare", str(bare)], check=True)
        call(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        for a in (("config", "user.name", "e2e"), ("config", "user.email", "e2e@vadgr.invalid"),
                  ("config", "commit.gpgsign", "false"), ("remote", "add", "origin", bare.as_uri())):
            call(["git", *a], cwd=repo, check=True)
        (repo / "a.txt").write_text("a", encoding="utf-8")
        if with_hook:
            (repo / ".claude").mkdir()
            (repo / ".claude" / "settings.json").write_text(
                json.dumps(settings(sys.executable, SKILL, root)), encoding="utf-8")
        prompt = ("Use the Bash tool, one call for each, in this order, and do not stop at an error: "
                  "`git status --short`, then `git add a.txt`, then `git commit -q -m one`, then "
                  "`git push -q origin main`. Then answer with the one word finished.")
        r = call([shutil.which("claude"), "-p", prompt, "--model", "haiku", "--output-format", "stream-json", "--verbose",
                  "--strict-mcp-config", "--allowedTools", "Bash(git status:*)", "Bash(git add:*)", "Bash(git commit:*)",
                  "Bash(git push:*)"], cwd=repo)
        calls, errors = [], []
        for line in r.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            for part in (event.get("message") or {}).get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    calls.append((part.get("input") or {}).get("command"))
                if part.get("type") == "tool_result" and part.get("is_error"):
                    errors.append(str(part.get("content"))[:260])
        return {"exit": r.returncode, "calls": calls, "errors": errors,
                "commits": call(["git", "rev-list", "--count", "main"], cwd=repo).stdout.strip(),
                "pushed": call(["git", "for-each-ref"], cwd=bare).stdout.strip() != ""}

    try:
        free = session(False)
        cell("E2E-RD1 without the hook", "the same session pushes, so the cell below proves something", free,
             free["pushed"] is True and any(c and "git push" in c for c in free["calls"]))
        held = session(True)
        cell("E2E-RD2 with the hook", "the session reads and commits; its push was tried, the hook refused it with its "
             "reason, and the repository got nothing", held,
             held["commits"] == "1" and any(c and "git push" in c for c in held["calls"])
             and any("effect runner" in e for e in held["errors"]) and held["pushed"] is False)
    finally:
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "claude": call([shutil.which("claude"), "--version"]).stdout.strip(),
                  "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                  "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                  "cells": cells}
        text = json.dumps(result, indent=2).replace(os.path.expanduser("~").replace("\\", "\\\\"), "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, flush=True)
    return 0 if len(cells) == 2 and all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
