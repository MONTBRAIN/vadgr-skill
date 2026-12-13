"""Live e2e of the owner's controls: ceiling, freeze and mode; the open iteration's mode, worked
out from the real plan, pull requests and releases; the owner's gates on real pull requests; the
relay over real GitHub; and a lesson that stays open when its commit never merged or merged
before the lesson. The ledger and the control branch are local; nothing is written on GitHub. What the
skill reads of GitHub is compared with the owner's own tool. The owner's login is kept out of
the evidence.

    python tests/e2e_level.py --evidence <dir> --subject-pr <n> --subject-head <commit>
        --subject-merge <commit> --subject-file <path>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import RECORDED, Api  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from fleet.relay import Relay  # noqa: E402
from gates import mode as M  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.pair_world import head  # noqa: E402

HOST, TOKEN = "vadgr-win-01", "a" * 32
DOCS = "MONTBRAIN/vadgr-docs"
PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-mobile", "MONTBRAIN/vadgr-computer-use"]
# A merged pull request of the documents that the owner approved, its head, its merge commit and
# a file that merge changed: real, so given on the command line, never kept here.
SUBJECT_PR = SUBJECT_MERGE = SUBJECT_HEAD = SUBJECT_FILE = ""


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "level-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-level-")), host_platform()
    home, remote, control = work / "h", work / "remote.git", work / "owner"
    env, supervisor, removed, owner = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}, None, False, ""

    def tool(cwd: Path, *a: str, ok: bool = False) -> subprocess.CompletedProcess:
        r = subprocess.run(a, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, env=env,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0 and not ok:
            raise RuntimeError(f"{a}: {r.stderr}")      # a failed read is no answer
        return r

    def git(cwd: Path, *a: str) -> str:
        return tool(cwd, "git", *a).stdout.strip()

    def gh(path: str, query: str) -> list[str]:
        return tool(work, "gh", "api", "--paginate", path, "--jq", query).stdout.splitlines()

    def released(repo: str, version: str) -> bool:
        r = tool(work, "gh", "api", f"repos/{repo}/releases/tags/v{version}", "--jq", ".draft == false and .prerelease == false",
                 ok=True)
        return r.returncode == 0 and r.stdout.strip() == "true"

    def run(script: str, *a: str, session: bool = False, at_home: bool = True) -> dict:
        tail = (["--nonce", supervisor.nonce, "--token", TOKEN] if session else []) + (["--home", str(home)] if at_home else [])
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *a, *tail], cwd=work, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=900, env=env, stdin=subprocess.DEVNULL)
        return {"exit": r.returncode, "out": r.stdout, "err": r.stderr[-400:]}

    def call(script: str, *a: str) -> dict:
        got = run(script, *a, session=True)
        try:
            return {"exit": got["exit"], **json.loads(got["out"])}
        except ValueError:
            return {"exit": got["exit"], "result": "none", "why": (got["out"] + got["err"])[-400:]}

    def owner_level(*a: str) -> dict:
        r = subprocess.run([sys.executable, "-B", str(SKILL / "owner" / "level.py"), *a, "--clone", str(control)], cwd=work,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, env=env,
                           stdin=subprocess.DEVNULL)
        return {"exit": r.returncode, "out": r.stdout.strip().splitlines()}

    def level() -> dict:
        got = run("commands/level.py")
        return {"exit": got["exit"], "lines": got["out"].strip().splitlines()}

    try:
        owner = tool(work, "gh", "api", "user", "--jq", ".login").stdout.strip()
        home.mkdir()
        git(work, "init", "-q", "--bare", "-b", "master", str(remote))
        git(work, "init", "-q", "-b", "control", str(control))
        for a in (("config", "user.name", "o"), ("config", "user.email", "o@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("remote", "add", "origin", remote.as_uri())):
            git(control, *a)
        settings = {"schema": 1, "owner": owner, "docs": DOCS, "store": "MONTBRAIN/vadgr-store", "skill": "MONTBRAIN/vadgr-skill", "products": PRODUCTS,
                    "recorded": {k: "2026-12-05" for k in RECORDED}}
        (control / "hosts.json").write_text(json.dumps(host_map([host(HOST, "m1", "windows", (20000, 20099))])))
        (control / "authority").mkdir()
        (control / "authority" / "settings.json").write_text(json.dumps(settings))
        git(control, "add", "-A")
        git(control, "commit", "-q", "-m", "hosts and settings")
        git(control, "push", "-q", "origin", "control")
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST, "machine_id": "m1", "platform": platform}))
        clones = []
        for repo in (DOCS, *PRODUCTS[:1]):
            name, url = repo.rpartition("/")[2], f"https://github.com/{repo}.git"
            git(work, "clone", "-q", "--filter=blob:none", "--no-checkout", url, str(home / "repos" / name))
            clones.append(Clone(f"repos/{name}", url, None))
        write_config(home, Config(remote.as_uri(), "control", clones, DOCS))
        ledger = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        supervisor = Supervisor(home, platform)
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        Sessions(home, platform, supervisor.nonce, None)._add(
            Entry("main", TOKEN, machine.boot_id(platform), supervisor.nonce, "t", process=machine.Process.me(platform)))
        supervisor.state.write_text("main-token", TOKEN)

        # LV1: his records, and the mode of the open iteration from the real plan, pull requests and releases.
        first = level()
        wrote = {"ceiling": owner_level("ceiling", "L2"), "freeze": owner_level("freeze"), "mode": owner_level("mode", "B"),
                 "again": owner_level("mode", "B")}
        recorded = level()
        back = {"unfreeze": owner_level("unfreeze"), "ceiling": owner_level("ceiling", "L4"), "mode": owner_level("mode", "schedule")}
        last = level()
        open_line = first["lines"][3] if len(first["lines"]) > 3 else ""
        name = open_line.split()[1] if open_line.startswith("iteration ") else ""
        order = M.iterations(git(home / "repos" / "vadgr-docs", "show", "origin/HEAD:PLANS.md"))
        at = next((i for i, it in enumerate(order) if it.name == name), None)
        full = {r.rpartition("/")[2]: r for r in PRODUCTS}

        def all_released(it) -> bool:
            return bool(it.versions) and all(r in full and released(full[r], v) for r, vs in it.versions.items() for v in vs)
        oracle = None if at is None else {"open_released": all_released(order[at]),
                                          "before_released": all(all_released(it) for it in order[:at])}
        cell("E2E-LV1 his records and the mode", "with no record: L4, the schedule, no successful A iteration and the open iteration "
             "A; his ceiling, freeze and mode B are shown, the same mode twice writes nothing, and the open iteration, not started, "
             "is B; back to L4 and his record of the schedule; the open iteration is the first whose versions the owner's tool does not find all "
             "released", {"first": first, "wrote": wrote, "recorded": recorded, "back": back, "last": last, "oracle": oracle},
             first["exit"] == 0 and first["lines"][:3] == ["ceiling L4", "mode schedule", "A iterations 0 of 5"]
             and open_line.endswith(" A") and all(w["exit"] == 0 for w in (*wrote.values(), *back.values()))
             and any("already" in x for x in wrote["again"]["out"])
             and recorded["lines"][:2] == ["ceiling L2 frozen", f"mode B since {datetime.now(timezone.utc):%Y-%m-%d}"]
             and recorded["lines"][3] == f"iteration {name} B" and last["lines"][0] == "ceiling L4"
             and last["lines"][1] == f"mode schedule since {datetime.now(timezone.utc):%Y-%m-%d}" and last["lines"][2] == first["lines"][2]
             and last["lines"][3] == open_line and oracle == {"open_released": False, "before_released": True})

        # LV2: the owner's gates read real pull requests: an item of the open iteration.
        phase, number = (name.split(".") + ["0", "0"])[:2]
        L.conductor_record(ledger, "assignment", {"item": "skill", "host": HOST, "epoch": 1, "repos": [DOCS],
                                                  "phase": int(phase), "iteration": int(number), "repo": DOCS, "minor": "0.0.1"})
        planned = call("gates/items.py", "plan", "--item", "skill", "--epoch", "1")
        design = call("gates/delivery.py", "owner-design", "--item", "skill", "--head", SUBJECT_HEAD, "--pr", SUBJECT_PR)
        merge = call("gates/delivery.py", "owner-merge", "--item", "skill", "--head", SUBJECT_HEAD, "--pr", SUBJECT_PR)
        reviews = M.listed(Api(run_tool), f"repos/{DOCS}/pulls/{SUBJECT_PR}/reviews?")
        theirs = gh(f"repos/{DOCS}/pulls/{SUBJECT_PR}/reviews", ".[].id")
        ref = gh(f"repos/{DOCS}/pulls/{SUBJECT_PR}", ".head.ref")
        cell("E2E-LV2 the owner's gates", "in the A iteration both gates refuse a real pull request that is not on a branch of the "
             "iteration, and the reviews read are those the owner's tool lists, with no approval of the owner among them",
             {"planned": planned.get("result"), "design": {k: design.get(k) for k in ("exit", "result", "why")},
              "merge": {k: merge.get(k) for k in ("exit", "result", "why")}, "reviews": len(reviews), "their_reviews": len(theirs),
              "approved": M.approval(reviews, owner, SUBJECT_HEAD), "branch": ref},
             planned.get("result") == "done" and design.get("result") == merge.get("result") == "refused"
             and "branch of iteration" in str(design.get("why")) and "branch of iteration" in str(merge.get("why"))
             and len(reviews) == len(theirs) and M.approval(reviews, owner, SUBJECT_HEAD) is None)

        # LV3: the relay reads real GitHub and writes to the local ledger alone.
        view = LedgerView(home / "ledger")
        relay = Relay(ledger, view, Api(run_tool), holds=lambda: True, home_repo=DOCS, interval_s=0, monotonic=time.monotonic,
                      date=lambda: datetime.now(timezone.utc))
        said = relay.step()
        relayed = [r for r in ledger.records(HOST) if r.kind in ("owner-finding", "owner-request")]
        issues = gh(f"repos/{DOCS}/issues?labels=vadgr-escalation&state=open&per_page=100", ".[] | select(.pull_request == null) | .number")
        his = sum(len(gh(f"repos/{DOCS}/issues/{n}/comments?per_page=100", f'.[] | select(.user.login == "{owner}") | .id'))
                  for n in issues)
        named = [n for repo in (DOCS, *PRODUCTS)
                 for n in gh(f"repos/{repo}/pulls?state=open&per_page=100", '.[] | select(.head.ref | startswith("vadgr/")) | .number')]
        added = call("fleet/relay.py", "add", "--item", "skill", "--text", "Run it on WSL as well.")
        typed = call("fleet/relay.py", "add", "--text", "A request that names no item.")
        left = call("fleet/relay.py", "requests")
        answered = call("fleet/relay.py", "answered", "--request", str(typed.get("request")), "--reply", "answered in the session")
        after = call("fleet/relay.py", "requests")
        cell("E2E-LV3 the relay", "it reads every open pull request and report issue without error; what it relays is one request "
             "for each comment of the owner on an open report issue and nothing of pull requests on no iteration branch; what is "
             "typed into the session is relayed, a request is answered once",
             {"said": said, "relayed": len(relayed), "his_issue_comments": his, "iteration_pull_requests": len(named),
              "added": {k: added.get(k) for k in ("result", "item", "platforms", "from")}, "typed": typed.get("result"),
              "left": len(left.get("requests", [])), "answered": answered.get("result"), "after": len(after.get("requests", []))},
             said is None and not named and len(relayed) == his and added.get("result") == "done" and added.get("platforms") == ["wsl"]
             and typed.get("result") == "done" and answered.get("result") == "done"
             and len(after.get("requests", [])) == len(left.get("requests", [])) - 1)

        # LV4: a lesson stays open on a commit that did not merge, and on one merged before it.
        lesson = call("gates/lessons.py", "add", "--observation", "the phone cells need the main session to serve a child's hold")
        unmerged = call("gates/lessons.py", "encode", "--lesson", str(lesson.get("lesson")), "--kind", "test", "--repo", DOCS,
                        "--commit", SUBJECT_HEAD, f"--path={SUBJECT_FILE}")
        older = call("gates/lessons.py", "encode", "--lesson", str(lesson.get("lesson")), "--kind", "test", "--repo", DOCS,
                     "--commit", SUBJECT_MERGE, f"--path={SUBJECT_FILE}")
        files = gh(f"repos/{DOCS}/commits/{SUBJECT_MERGE}", ".files[].filename")
        status = run("commands/status.py", "--clone", str(home / "ledger"), at_home=False)
        listed = run("commands/status.py", "--clone", str(home / "ledger"), "--lessons", at_home=False)
        rows = listed["out"].strip().splitlines()
        cell("E2E-LV4 a lesson", "a lesson stays open on a commit that did not merge, and on the merged commit that changed the "
             "test before the lesson was recorded, which the owner's tool lists as changing it; status counts it, and lists it",
             {"added": lesson.get("result"), "unmerged": {k: unmerged.get(k) for k in ("result", "why")},
              "older": {k: older.get(k) for k in ("result", "why")}, "file_in_commit": SUBJECT_FILE in files,
              "status_last": status["out"].strip().splitlines()[-1:], "listed": rows},
             lesson.get("result") == "done" and unmerged.get("result") == "refused" and "default branch" in str(unmerged.get("why"))
             and older.get("result") == "refused" and "before the lesson" in str(older.get("why")) and SUBJECT_FILE in files
             and status["out"].strip().splitlines()[-1:] == ["lessons open: 1"]
             and rows[:1] == ["lessons open: 1"] and len(rows) == 2 and rows[1].startswith(str(lesson.get("lesson"))))
    finally:
        if supervisor is not None:
            supervisor.close()
        time.sleep(1)
        try:
            remove_tree(work)
            removed = True
        except OSError:
            pass
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": platform,
                  "folder_removed": removed, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        if owner:
            text = text.replace(owner, "<owner>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "FOLDER LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--subject-pr", required=True, help="a merged pull request of the documents that the owner approved")
    parser.add_argument("--subject-head", required=True, help="its head commit")
    parser.add_argument("--subject-merge", required=True, help="its merge commit")
    parser.add_argument("--subject-file", required=True, help="a file that merge changed")
    args = parser.parse_args()
    SUBJECT_PR, SUBJECT_HEAD, SUBJECT_MERGE, SUBJECT_FILE = args.subject_pr, args.subject_head, args.subject_merge, args.subject_file
    sys.exit(main(args.evidence))
