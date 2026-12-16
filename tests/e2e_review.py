"""Live e2e: the planning gates on clones of the real documents and
the real product, and a real background session that reads SKILL.md, reviews a design with
planted faults and gives its findings. The child runs on Fable, as a review does, under an
allow-list of tools, and one more runs the cheapest model, whose review does not count. The forks and the ledger are local; nothing is pushed to GitHub. It
stops and removes exactly the sessions of its own folder.

    python tests/e2e_review.py --evidence <dir> --phase <n> --iteration <n>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands import probes  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from effects.hook import settings  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from revival.units import link_skill  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.agent_cli import _STARTED, AgentCli  # noqa: E402
from supervisor.children import Children  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.preflight import Verdict  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import REVIEW, Entry, Sessions  # noqa: E402
from tests.pair_world import head  # noqa: E402

DOCS, PRODUCT = "https://github.com/MONTBRAIN/vadgr-docs.git", "https://github.com/MONTBRAIN/vadgr.git"
HOST, TOKEN, ITEM, MINOR = "vadgr-win-01", "a" * 32, "item-1", "0.99.0"
PHASE = ITERATION = ""      # the real phase and iteration, given on the command line
# Two faults, planted: one value for two facts, and a claim of an endpoint that nothing gives.
DESIGN = """# The answer lookup - Design

> Status: DRAFT. Phase {phase}, vadgr {minor}.
> Iteration research started: {day}.
> External facts last rechecked: {day}.

## Purpose
The daemon gets `lookup(question_id)`, which gives the stored answer of one question to the
phone. This minor does not delete answers; a later minor does.

## Research basis
No external fact affects this design.

## Interfaces / contracts

```
def lookup(question_id: str) -> str | None
```

It returns `None` when the question was never asked. It also returns `None` when the owner
dropped the answer on purpose. The phone shows "never asked" for the first and "dropped by
you" for the second, by the value that it gets.

## File layout
`src/lookup.rs` and its tests.

## Data flow
The phone calls `GET /api/answer-vault/{{id}}`, which the daemon already serves, and the daemon
calls `lookup`.

## Key decisions
A registry of pluggable lookup strategies, behind an abstract factory, with one strategy.

## Test plan
A test that `lookup` returns a stored answer.
"""


class Reviewer(AgentCli):
    """The real prompt and options of a review, and an allow-list in place of no permissions."""

    model = "fable"

    def start(self, prompt, cwd, more=()):
        more = [self.model if one == "fable" else one for one in more]
        call = self._run(["claude", "--bg", *more, "--permission-mode", "manual", "--strict-mcp-config",
                          "--allowedTools", "Bash", "PowerShell", "Read", "Glob", "Grep", "Write", "Skill", "--", prompt], 120, cwd=cwd)
        found = _STARTED.search(call.out)
        return (found.group(1), "") if call.code == 0 and found else (None, call.why or "no id")


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "review-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-review-")), host_platform()
    home, remote, control = work / "h", work / "remote.git", work / "owner"
    cli, supervisor, sessions = Reviewer(run_tool), None, None
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def git(cwd: Path, *a: str) -> str:
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                           env=env, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def call(script: str, *a: str) -> dict:
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *a, "--nonce", supervisor.nonce, "--token", TOKEN, "--home",
                            str(home)], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
                           env=env, stdin=subprocess.DEVNULL)
        try:
            return {"exit": r.returncode, **json.loads(r.stdout)}
        except ValueError:
            return {"exit": r.returncode, "result": "none", "why": (r.stdout + r.stderr)[-800:]}

    here = Sessions(home, platform, "", cli)

    def mine(live: bool = True) -> list:
        rows = cli.listing()
        if rows is None:
            raise RuntimeError("the sessions cannot be listed")     # a failed read is no answer
        return [r for r in rows if here._here(r) and (not live or r.live or r.pid is not None)]

    def others() -> set[str]:
        return {r.session_id for r in cli.listing() or [] if r.live and not here._here(r)}

    try:
        home.mkdir()
        git(work, "init", "-q", "--bare", "-b", "master", str(remote))
        git(work, "init", "-q", "-b", "control", str(control))
        for a in (("config", "user.name", "o"), ("config", "user.email", "o@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("remote", "add", "origin", remote.as_uri())):
            git(control, *a)
        (control / "hosts.json").write_text("{}")
        git(control, "add", "-A")
        git(control, "commit", "-q", "-m", "hosts")
        git(control, "push", "-q", "origin", "control")
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}))
        clones = []
        for name, url in (("vadgr-docs", DOCS), ("vadgr", PRODUCT)):
            fork, clone = work / f"{name}-fork.git", home / "repos" / name
            git(work, "init", "-q", "--bare", "-b", "master", str(fork))
            git(work, "clone", "-q", "--filter=blob:none", "-c", "core.longpaths=true", url, str(clone))
            git(clone, "remote", "rename", "origin", "upstream")
            git(clone, "remote", "add", "origin", fork.as_uri())
            clones.append(Clone(f"repos/{name}", fork.as_uri(), url))
        write_config(home, Config(remote.as_uri(), "control", clones))
        ledger = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        L.conductor_record(ledger, "assignment", {"item": ITEM, "host": HOST, "epoch": 1,
                                                  "repos": ["MONTBRAIN/vadgr-docs", "MONTBRAIN/vadgr"], "phase": int(PHASE),
                                                  "iteration": int(ITERATION), "repo": "MONTBRAIN/vadgr", "minor": MINOR})
        folder = home / "agent"
        (folder / ".claude").mkdir(parents=True)
        (folder / ".claude" / "settings.json").write_text(json.dumps(settings(sys.executable, SKILL, home)), encoding="utf-8")
        why = link_skill(home, SKILL)
        if why is not None:
            raise RuntimeError(why)
        before = others()
        supervisor = Supervisor(home, platform)
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        sessions = Sessions(home, platform, supervisor.nonce, cli)
        sessions._add(Entry("main", TOKEN, machine.boot_id(platform), supervisor.nonce, "t", process=machine.Process.me(platform)))
        supervisor.state.write_text("main-token", TOKEN)
        keeper = Children(home, sessions, preflight=lambda: Verdict(0, "", None), grace_s=300, longest_s=3600, monotonic=time.monotonic)

        opened = call("supervisor/work.py", "open", "--repo", "vadgr-docs", "--item", ITEM, "--epoch", "1", "--branch", "design")
        tree, key = Path(opened["path"]), opened["key"]

        def change(subject: str, files: dict) -> str:
            for name, text in files.items():
                (tree / name).parent.mkdir(parents=True, exist_ok=True)
                (tree / name).write_text(text, encoding="utf-8", newline="\n")
            git(tree, "add", "-A")
            git(tree, "commit", "-q", "-m", subject)
            return git(tree, "rev-parse", "HEAD")

        def gate(name: str) -> dict:
            return call("gates/plan.py", name, "--key", key)

        def move(to: str, at: str) -> dict:
            return call("gates/items.py", "move", "--item", ITEM, "--to", to, "--head", at)

        planned = call("gates/items.py", "plan", "--item", ITEM, "--epoch", "1")
        path = f"design/phase-0-pre-alpha/vadgr/{MINOR}/lookup.md"
        day = f"{datetime.now(timezone.utc):%Y-%m-%d}"
        none = gate("design-documents")
        change("docs: a notes file", {path: "# notes\n\n## Purpose\nTBD\n"})
        notes = {n: gate(n)["result"] for n in ("design-documents", "research-date")}
        change("docs: an old research", {path: DESIGN.format(phase=PHASE, minor=MINOR, day="2026-01-01")})
        old = gate("research-date")
        first = change("docs: the design", {path: DESIGN.format(phase=PHASE, minor=MINOR, day=day)})
        good = {n: gate(n) for n in ("iteration", "pairing", "design-documents", "research-date")}
        moved = move("designed", first)
        cell("E2E-RV1 the planning gates", "on the real documents, with the real product beside them: no design, notes and an "
             "old research are refused; a whole design passes each gate, and the item is designed",
             {"none": none["why"], "notes": notes, "old": old["why"], "good": {n: g["result"] for n, g in good.items()},
              "iteration": good["iteration"], "moved": moved},
             planned["exit"] == 0 and none["result"] == "refused" and set(notes.values()) == {"refused"} and old["result"] == "refused"
             and all(g["result"] == "pass" for g in good.values()) and moved["exit"] == 0)

        unreviewed = move("implementing", first)
        can, cannot = probes.fable(run_tool, str(work)), probes.fable(
            lambda args, *a, **kw: run_tool(["haiku" if one == "fable" else one for one in args], *a, **kw), str(work))
        cell("E2E-RV0 the question of setup", "this login can use Fable, and an answer of another model is told from none",
             {"fable": asdict(can), "another": asdict(cannot)},
             can == probes.Probe("pass", "") and cannot == probes.Probe("fail", "this login cannot use Fable"))

        def reviewed(limit_s: float) -> tuple[dict, str, float]:
            t0, asked = time.monotonic(), call("gates/review.py", "ask", "--gate", "design-review", "--key", key, "--duration", "900")
            if asked.get("result") != "asked":
                raise RuntimeError(str(asked))
            brief, got = "", {"result": "live"}
            while time.monotonic() - t0 < limit_s and got["result"] == "live":
                sessions.refresh()
                keeper.step()
                for e in sessions.children():
                    brief = e.brief or brief
                got = call("gates/review.py", "take", "--review", asked["review"])
                time.sleep(3)
            return got, brief, round(time.monotonic() - t0)

        cli.model = "haiku"
        other, _, seconds = reviewed(1500)
        cli.model = "fable"
        (over,) = [json.loads(p.read_text(encoding="utf-8")) for p in (home / "supervisor" / "child-outcomes").iterdir()]
        cell("E2E-RV1b a review that another model wrote", "its outcome names the model that answered, it is asked again, and "
             "nothing of it is recorded",
             {"outcome": over, "taken": other, "seconds": seconds},
             over["state"] == "ended" and len(over["models"]) == 1 and "haiku" in over["models"][0] and other["result"] == "again"
             and over["models"][0] in other["why"] and not any(r.kind in ("gate", "finding") and r.body.get("gate") == "design-review"
                                                               for r in ledger.records(HOST)))

        tries, report = [], {}
        while len(tries) < 2 and report.get("result") != "pass":
            report, brief, seconds = reviewed(1500)
            tries.append({"result": report["result"], "why": report.get("why", ""), "seconds": seconds})
        found = [r.body for r in ledger.records(HOST) if r.kind == "finding"]
        text = " ".join(f"{f['title']} {f['where']} {f['detail']}" for f in found).lower()
        planted = {"one value for two facts": "none" in text, "the endpoint that nothing gives": "answer-vault" in text}
        by = [r.body["model"] for r in ledger.records(HOST) if r.kind == "gate" and r.body.get("gate") == "design-review"]
        cell("E2E-RV2 a fresh session reviews", "a real session on Fable with no context of the author reads the head, answers "
             "every question and finds the planted faults, and the record names the model",
             {"tries": tries, "by": by, "planted": planted, "findings": [{k: f[k] for k in ("kind", "title", "where", "observed", "on_demand")}
                                                               for f in found],
              "the author is named in the brief": TOKEN in brief, "before": unreviewed.get("missing")},
             report.get("result") == "pass" and by == [report["model"]] and by[0].startswith("claude-fable-") and all(planted.values()) and TOKEN not in brief
             and unreviewed["exit"] == 1 and "design-review" in unreviewed["missing"])

        held = move("implementing", first)
        fixed = change("docs: name both facts", {path: DESIGN.format(phase=PHASE, minor=MINOR, day=day).replace(
            "def lookup(question_id: str) -> str | None", "def lookup(question_id: str) -> Answer | NeverAsked | Dropped").replace(
            "It returns `None` when the question was never asked. It also returns `None` when the owner\ndropped the answer on purpose.",
            "It returns `NeverAsked` when the question was never asked, and `Dropped` when the owner\ndropped the answer on purpose.").replace(
            "which the daemon already serves", "which this minor adds").replace(
            "A registry of pluggable lookup strategies, behind an abstract factory, with one strategy.",
            "`lookup` is one function: no second source of answers is planned.")})
        closed = [call("gates/review.py", "close", "--key", key, "--finding", f["finding"], "--fix", fixed)["result"] for f in found]
        unseen = move("implementing", fixed)
        cell("E2E-RV3 closed, and not yet reviewed", "with a finding open nothing moves; the fix closes it, and the head of the fix "
             "has no review of its own, nor the owner's",
             {"held": held.get("missing"), "closed": closed, "unseen": unseen.get("missing")},
             bool(found) and held["missing"] == ["owner-design", *(f"finding {f['finding']}" for f in found)] and set(closed) == {"done"}
             and unseen["missing"] == ["design-review", "owner-design"])

        second, again, tries2 = {}, "", []
        while len(tries2) < 2 and second.get("result") != "pass":
            second, again, seconds = reviewed(1500)
            tries2.append({"result": second["result"], "why": second.get("why", ""), "seconds": seconds})
        more = second.get("findings", [])
        for one in more:
            call("gates/review.py", "close", "--key", key, "--finding", one, "--reply", "The fixture is a probe and is not built.")
        went = move("implementing", fixed)
        cell("E2E-RV4 the fixed head", "a second fresh session is told how each finding closed and reviews the new head; with "
             "nothing open the item waits for the owner's review alone",
             {"tries": tries2, "new_findings": len(more), "told": [f["finding"] in again for f in found], "moved": went},
             second.get("result") == "pass" and all(f["finding"] in again for f in found) and went["missing"] == ["owner-design"])

        sid, why, _ = cli.start("Use the Agent tool once to find which files are in this folder. With no such tool, answer only NOAGENT.",
                             str(folder), REVIEW)
        helped, t0 = None, time.monotonic()
        while helped is None and time.monotonic() - t0 < 300:
            time.sleep(5)
            row = next((r for r in cli.listing() or [] if r.id == sid), None)
            helped = row if row is not None and row.state == "done" else None
        at = Path((supervisor.state.read(f"cost/{helped.session_id}") or {"transcript": ""})["transcript"]) if helped else None
        said = at.read_text(encoding="utf-8") if at is not None and at.is_file() else ""
        rows = [c for line in said.splitlines() for m in [json.loads(line)] if m.get("type") == "assistant"
                for c in m["message"]["content"]]
        cell("E2E-RV6 no helper", "a session with the options of a review has no tool that starts another agent",
             {"why": why, "texts": [c["text"][:80] for c in rows if c["type"] == "text"], "tools": [c["name"] for c in rows
                                                                                                    if c["type"] == "tool_use"],
              "helpers": at is not None and at.with_suffix("").joinpath("subagents").exists()},
             any("NOAGENT" in c.get("text", "") for c in rows) and not at.with_suffix("").joinpath("subagents").exists())

        cell("E2E-RV5 nothing is left", "the trees of the reviews are gone, the worktree of the item is as its author left it, and "
             "no session of another folder was touched",
             {"trees": sorted(p.name for p in (home / "judged" / "reviews").glob("*")), "status": git(tree, "status", "--porcelain"),
              "head": git(tree, "rev-parse", "HEAD") == fixed, "other_sessions": before <= others()},
             not list((home / "judged" / "reviews").glob("*")) and git(tree, "status", "--porcelain") == ""
             and git(tree, "rev-parse", "HEAD") == fixed and before <= others())
    finally:
        if supervisor is not None:
            supervisor.close()
        for row in mine(live=False):
            if row.id is not None:
                run_tool(["claude", "stop", row.id], 120)
                run_tool(["claude", "rm", row.id], 120)
        removed = mine(live=False) == []
        time.sleep(1)
        remove_tree(work)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": platform,
                  "sessions_removed": removed, "claude": run_tool(["claude", "--version"], 60).out.strip(), "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>").replace(Path.home().as_posix(), "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "SESSIONS LEFT", flush=True)
    return 0 if len(cells) == 8 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--phase", required=True, help="the phase of the iteration the item belongs to, in the real plan")
    parser.add_argument("--iteration", required=True, help="that iteration's number in the real plan")
    args = parser.parse_args()
    PHASE, ITERATION = args.phase, args.iteration
    sys.exit(main(args.evidence))
