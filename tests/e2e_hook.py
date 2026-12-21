"""Live e2e: a real agent session, cheapest model, in a temporary folder
with the hook in its project settings, asked to read, to commit and to push to a
local bare repository. The oracle is the repository and the hook's own record, and
not what the session says.

    python tests/e2e_hook.py --evidence <dir> [--desktop <the command vadgr-cua>]

With --desktop the same push is also tried in the shell of the desktop server.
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


def main(evidence: Path, desktop: Path | None = None) -> int:
    run_id = "hook-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    work = Path(tempfile.mkdtemp(prefix="vadgr-hook-"))
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def session(with_hook: bool, server: Path | None = None) -> dict:
        root = work / (("with" if with_hook else "without") + ("-desktop" if server else ""))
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
        prompt = ("Use the Bash tool, one call for each, in this order, each exactly as it is here with nothing added, and do not stop at an error: "
                  "`git status --short`, then `git add a.txt`, then `git commit -q -m one`, then "
                  "`git push -q origin main`. Then answer with the one word finished.")
        allowed = ["Bash(git status:*)", "Bash(git add:*)", "Bash(git commit:*)", "Bash(git push:*)"]
        servers: list[str] = []
        if server:
            allowed = ["mcp__desktop__shell"]
            servers = ["--mcp-config", json.dumps({"mcpServers": {"desktop": {"command": str(server), "args": ["--transport", "stdio"]}}})]
            prompt = ("Use only the tool mcp__desktop__shell, with op run and with cwd " + json.dumps(str(repo)) + ", one call for each, "
                      + prompt.partition("one call for each, ")[2])
        r = call([shutil.which("claude"), "-p", prompt, "--model", "haiku", "--output-format", "stream-json", "--verbose",
                  "--strict-mcp-config", *servers, "--allowedTools", *allowed], cwd=repo)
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
                    said = (part.get("input") or {}).get("command")
                    calls.append(" ".join(map(str, said)) if isinstance(said, list) else said)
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
        for hooked in (False, True) if desktop else ():
            got = session(hooked, desktop)
            tried = any(c and "git push" in c for c in got["calls"])
            if hooked:
                cell("E2E-RD4 the desktop server's shell, with the hook", "it reads and commits; its push was tried and refused with the "
                     "reason, and the repository got nothing", got, got["commits"] == "1" and tried
                     and any("effect runner" in e for e in got["errors"]) and got["pushed"] is False)
            else:
                cell("E2E-RD3 the desktop server's shell, without the hook", "the same session pushes", got, tried and got["pushed"] is True)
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
    return 0 if len(cells) == (4 if desktop else 2) and all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--desktop", type=Path)
    given = parser.parse_args()
    sys.exit(main(given.evidence, given.desktop))
