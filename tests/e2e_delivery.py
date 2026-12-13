"""Live e2e: the delivery gates as processes, read-only, against pull requests,
a release and the tracker that the real repositories have. The ledger is local. What the
gate says of the checks is compared with the owner's own tool. Nothing is written on GitHub.

    python tests/e2e_delivery.py --evidence <dir> --phase <n> --iteration <n>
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
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from tests.pair_world import head  # noqa: E402

HOST, TOKEN = "vadgr-win-01", "a" * 32
PRODUCT, DOCS = "MONTBRAIN/vadgr", "MONTBRAIN/vadgr-docs"
RELEASED, AFTER = "213", "281"          # 0.4.12 itself, and one that merged after its tag


PHASE = ITERATION = ""      # the real phase and iteration, given on the command line


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "delivery-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-delivery-")), host_platform()
    home, remote, control = work / "h", work / "remote.git", work / "owner"
    env, supervisor, removed = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}, None, False

    def tool(cwd: Path, *a: str) -> str:
        r = subprocess.run(a, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, env=env,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"{a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def git(cwd: Path, *a: str) -> str:
        return tool(cwd, "git", *a)

    def gh(path: str, query: str) -> list[str]:
        return tool(work, "gh", "api", "--paginate", path, "--jq", query).splitlines()

    def call(script: str, *a: str) -> dict:
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *a, "--nonce", supervisor.nonce, "--token", TOKEN, "--home",
                            str(home)], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                           env=env, stdin=subprocess.DEVNULL)
        try:
            return {"exit": r.returncode, **json.loads(r.stdout)}
        except ValueError:
            return {"exit": r.returncode, "result": "none", "why": (r.stdout + r.stderr)[-800:]}

    def gate(name: str, item: str, at: str, pr: str = "") -> dict:
        got = call("gates/delivery.py", name, "--item", item, "--head", at, *(("--pr", pr) if pr else ()))
        return {k: got.get(k) for k in ("exit", "result", "why")}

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
        for repo in (PRODUCT, DOCS):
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
        for item, repo, minor in (("shipped", PRODUCT, "0.4.12"), ("next", PRODUCT, "0.5.0"), ("skill", DOCS, "0.0.1")):
            L.conductor_record(ledger, "assignment", {"item": item, "host": HOST, "epoch": 1, "repos": [repo],
                                                      "phase": int(PHASE), "iteration": int(ITERATION), "repo": repo, "minor": minor})
            got = call("gates/items.py", "plan", "--item", item, "--epoch", "1")
            if got["exit"] != 0:
                raise RuntimeError(str(got))

        def pull(repo: str, number: str) -> str:
            (sha,) = gh(f"repos/{repo}/pulls/{number}", ".head.sha")
            return sha

        one, late = pull(PRODUCT, RELEASED), pull(PRODUCT, AFTER)
        (opened,) = gh(f"repos/{PRODUCT}/pulls?state=open&per_page=1", ".[0].number")
        unmerged = pull(PRODUCT, opened)
        got = {"released": {"merged": gate("merged-upstream", "shipped", one, RELEASED),
                            "published": gate("released-upstream", "shipped", one, RELEASED)},
               "after the tag": {"merged": gate("merged-upstream", "shipped", late, AFTER),
                                 "published": gate("released-upstream", "shipped", late, AFTER)},
               "not published": gate("released-upstream", "next", late, AFTER),
               "open": gate("merged-upstream", "next", unmerged, opened), "another head": gate("merged-upstream", "shipped", late, RELEASED)}
        cell("E2E-DL1 merged and released", "the pull request of the shipped minor is merged and its release holds it; one that "
             "merged later is merged and not in that release; an open one and another head are refused", got,
             got["released"]["merged"]["result"] == got["released"]["published"]["result"] == got["after the tag"]["merged"]["result"]
             == "pass" and "does not hold" in got["after the tag"]["published"]["why"] and "not published" in got["not published"]["why"]
             and "not merged" in got["open"]["why"] and "another head" in got["another head"]["why"])

        seen, agree = [], []
        for item, repo in (("next", PRODUCT), ("skill", DOCS)):
            for number in gh(f"repos/{repo}/pulls?state=open", ".[].number"):
                at = pull(repo, number)
                said = gate("ci", item, at, number)
                ends = gh(f"repos/{repo}/commits/{at}/check-runs?per_page=100", '.check_runs[] | .status + " " + (.conclusion // "")')
                bad = [e for e in ends if e.startswith("completed") and e.split()[1] not in ("success", "skipped", "neutral")]
                want = "refused" if bad else "error" if any(not e.startswith("completed") for e in ends) else \
                    "pass" if "completed success" in ends else "refused"
                seen.append({"repo": repo, "number": number, "checks": len(ends), "not_green": len(bad), "gate": said["result"], "want": want,
                             "why": said["why"][:120]})
                agree.append(said["result"] == want)
        merged_ci = gate("ci", "shipped", one, RELEASED)
        cell("E2E-DL2 the checks", "for every open pull request the gate says what the owner's own tool reads of the checks of its "
             "head; one that is merged has none to wait for", {"open": seen, "merged": merged_ci},
             bool(seen) and all(agree) and any(s["gate"] == "pass" for s in seen) and merged_ci["result"] == "refused")

        got = {"shipped": gate("tracker", "shipped", one), "next": gate("tracker", "next", one)}
        cell("E2E-DL3 the tracker", "the shipped minor has its row on the default branch, and the next one has none", got,
             got["shipped"]["result"] == "pass" and got["next"]["result"] == "refused")

        def pushed(item: str, repo: str, branch: str) -> None:
            ledger.append("intent", {"key": branch, "kind": "push-branch", "fields": {"repo": repo, "branch": branch, "commit": one},
                                     "reason": "e2e", "claim": {"by": "assignment", "item": item, "epoch": 1}})
            ledger.push()

        # A branch that stays: the head branch of a merged pull request is deleted with it.
        branch = "archive/vadgr-skill-ledger-00166bd9"
        pushed("skill", DOCS, f"{HOST}/never-was")
        none = gate("clean-trees", "skill", one)
        pushed("skill", DOCS, branch)
        left = gate("clean-trees", "skill", one)
        cell("E2E-DL4 nothing left", "a branch that is not there leaves nothing; a branch of the item that is there is named",
             {"none": none, "left": left}, none["result"] == "pass" and left["result"] == "refused" and branch in left["why"])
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
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "FOLDER LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--phase", required=True, help="the phase of the iteration the item belongs to, in the real plan")
    parser.add_argument("--iteration", required=True, help="that iteration's number in the real plan")
    args = parser.parse_args()
    PHASE, ITERATION = args.phase, args.iteration
    sys.exit(main(args.evidence))
