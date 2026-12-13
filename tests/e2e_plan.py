"""Live e2e of the next item: the minors of the open iteration come from the real plan and the real
releases, and each call gives the next one. A patch comes first, for a defect that the driver wrote on
the ledger over a real commit that no release holds. The driver reads the same row, the same tags and
the same releases by itself, with the owner's own tool. The ledger and the control branch are local and nothing is written
on GitHub: the driver stops before the first call when the plan is in a state that is told with an
issue, and the settings of the run name no repository that an issue could go to.

    python tests/e2e_plan.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import re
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
from commands.protections import RECORDED  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.pair_world import head  # noqa: E402

HOST, OTHER, WSL, TOKEN = "vadgr-win-01", "vadgr-linux-01", "vadgr-wsl-01", "a" * 32
DOCS = "MONTBRAIN/vadgr-docs"
PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-mobile", "MONTBRAIN/vadgr-computer-use"]


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "plan-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-plan-")), host_platform()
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

    def given() -> list[dict]:
        return of_kind("assignment", lambda b: not b["item"].startswith("patch-"))

    def of_kind(kind: str, keep=lambda b: True) -> list[dict]:
        return [{k: v for k, v in r.body.items() if k != "lease"} for r in ledger.records(HOST) if r.kind == kind and keep(r.body)]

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
        (control / "hosts.json").write_text(json.dumps(host_map([
            host(HOST, "m1", "windows", (20000, 20099)), host(WSL, "m1", "wsl", (20100, 20199)), host(OTHER, "m2", "linux", (20000, 20099))])))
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
        write_config(home, Config(remote.as_uri(), "control", clones, ""))        # no repository for an issue
        ledger = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        supervisor = Supervisor(home, platform)
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        Sessions(home, platform, supervisor.nonce, None)._add(
            Entry("main", TOKEN, machine.boot_id(platform), supervisor.nonce, "t", process=machine.Process.me(platform)))
        supervisor.state.write_text("main-token", TOKEN)

        boot = machine.boot_id(platform)

        def lead() -> None:        # as the supervisor writes it each minute while this host holds the lease
            supervisor.state.write("lease", {"schema": 1, "boot": boot, "mono": time.monotonic(), "holds": True, "claimable": None})

        for name, at in ((HOST, ledger), (OTHER, Ledger(work / "other", OTHER, remote.as_uri())), (WSL, Ledger(work / "wsl", WSL, remote.as_uri()))):
            if at is not ledger:
                at.create_or_join(None)
            at.append("setup", {"state": "admitted"})
            at.push()

        # The driver's own reading: the first row with a version that has no release, by a plain split of the table.
        full, rows, phase, inside = {r.rpartition("/")[2]: r for r in PRODUCTS}, [], "", False
        for line in git(home / "repos" / "vadgr-docs", "show", "origin/HEAD:PLANS.md").splitlines():
            if line.startswith("## "):
                phase, inside = (line.split()[2].rstrip(":") if line.startswith("## Phase ") else ""), False
            elif line.startswith("#"):
                inside, names = line.startswith("### The iterations in this phase"), []
            elif inside and phase and line.startswith("|"):
                parts = [c.strip() for c in line.strip().strip("|").split("|")]
                if parts[0] == "#":
                    names = [c.strip("`") for c in parts]
                elif parts[0].isdigit():
                    rows.append((phase, parts[0], [(n, v) for n, c in zip(names, parts) if n.startswith("vadgr")
                                                   for v in re.findall(r"`([0-9]+[.][0-9]+[.][0-9]+)`", c)]))
        left, rows_all = [], list(rows)
        for phase, number, versions in rows:
            if any(n not in full for n, _ in versions):
                raise RuntimeError("the open iteration names a repository that is no product: that is told with an issue, so nothing is run")
            left = [(n, v) for n, v in versions if not released(full[n], v)]
            if left:
                break
        if not left:
            raise RuntimeError("the plan has run out: that is told with an issue, so nothing is run")
        want, name = [f"{n}-{v}" for n, v in left], f"{phase}.{number}"

        lead()
        looked = call("supervisor/assign.py", "--check")
        cell("E2E-PL1 the plan is read", "the open iteration and its free minors are those of the driver's own reading, and nothing is given",
             {"answer": looked, "wanted": want, "iteration": name, "given": len(given())},
             (looked["exit"], looked.get("state"), looked.get("iteration"), looked.get("free"), looked.get("astray")) == (0, "free", name, want, [])
             and given() == [])

        # A patch, by the driver's own reading of the tags: the highest version, and the row of the highest one below the next.
        product = PRODUCTS[0]
        tags = tool(work, "gh", "api", f"repos/{product}/tags?per_page=100", "--jq", ".[].name").stdout.split()
        versions = sorted(tuple(int(x) for x in t[1:].split(".")) for t in tags if re.fullmatch(r"v[0-9]+[.][0-9]+[.][0-9]+", t))
        top, short = versions[-1], product.rpartition("/")[2]
        after = tool(work, "gh", "api", f"repos/{product}/compare/v{'.'.join(map(str, top))}...HEAD", "--jq", ".commits[0].sha").stdout.strip()
        ships = f"{top[0]}.{top[1]}.{top[2] + 1}"
        below = [(tuple(int(x) for x in v.split(".")), p, i) for p, i, row in rows_all for n, v in row if n == short]
        _, of_phase, of_number = max(b for b in below if b[0][:2] == top[:2] and b[0] <= top)
        if not re.fullmatch(r"[0-9a-f]{40}", after) or any(v == ships for _, _, row in rows_all for n, v in row if n == short):
            raise RuntimeError("no commit waits after the highest tag, or the plan has the next patch: the cells of a patch do not fit")
        for key, at, source in (("second", "2026-12-02T00:00:00Z", f"regression:{short}-{'.'.join(map(str, top))}:linux:A1"),
                                ("first", "2026-12-01T00:00:00Z", f"revert:{after}")):
            L.conductor_record(ledger, "defect", {"key": key, "repo": short, "minors": [".".join(map(str, top))], "at": at, "weight": 1,
                                                  "kinds": [source.partition(":")[0]], "sources": [source]})
        patch, values = f"patch-{short}-{ships}", {"phase": int(of_phase), "iteration": int(of_number), "repo": product, "minor": ships}
        lead()
        asked = call("supervisor/assign.py", "--check")
        unwritten = (of_kind("finding"), of_kind("assignment"))
        fixes = []
        for _ in range(2):
            lead()
            fixes.append(call("supervisor/assign.py", "--next"))
        lead()
        quiet = call("supervisor/assign.py", "--check")
        found = [(b["item"], b["finding"]) for b in of_kind("finding")]
        cell("E2E-PL4 a defect gets a patch first", "the check names the two defects and writes nothing; the older one gets the patch of the "
             "next version, under the iteration that released the highest one, and the other one is added to it; then none asks",
             {"highest_tag": ".".join(map(str, top)), "commit_after_it": after, "check": asked, "answers": fixes, "findings": found,
              "records": of_kind("assignment"), "check_after": quiet},
             asked.get("defects") == ["first", "second"] and unwritten == ([], [])
             and [(f["exit"], f.get("state"), f.get("item"), f.get("finding")) for f in fixes] == [(0, "assigned", patch, "first"), (0, "added", patch, "second")]
             and of_kind("assignment") == [{"item": patch, "host": HOST, "epoch": 1, "repos": [product, DOCS], **values}]
             and found == [(patch, "first"), (patch, "second")] and "defects" not in quiet and quiet.get("free") == want and quiet.get("astray") == [])

        answers = []
        for n, (repo, version) in enumerate(left):
            lead()
            answers.append(call("supervisor/assign.py", "--next", *(["--host", OTHER] if n == 1 else [])))
        lead()
        last = call("supervisor/assign.py", "--next")
        bodies = [{"item": f"{n}-{v}", "host": OTHER if at == 1 else HOST, "epoch": 1, "repos": [full[n], DOCS], "phase": int(phase),
                   "iteration": int(number), "repo": full[n], "minor": v} for at, (n, v) in enumerate(left)]
        cell("E2E-PL2 each call gives the next one", "in the order of the plan, the second to another host, each with its iteration, its "
             "repository and its minor, and with the minors that are left; then none is left",
             {"answers": answers, "last": last, "records": given()},
             [a.get("item") for a in answers] == want and all(a["exit"] == 0 for a in answers) and given() == bodies
             and [a.get("free") for a in answers] == [want[n + 1:] for n in range(len(want))]
             and last.get("state") == "none" and last.get("held") == {b["item"]: b["host"] for b in bodies})

        planned = call("gates/items.py", "plan", "--item", want[0], "--epoch", "1")
        shown = call("gates/items.py", "show", "--item", want[0])
        lead()
        bad = {h: call("supervisor/assign.py", "--next", "--host", h) for h in (WSL, "vadgr-win-09")}
        there = {k: (shown.get("item") or {}).get(k) for k in ("state", "phase", "iteration", "repo", "minor")}
        cell("E2E-PL3 the item, and who gets none", "the item starts with the four values of its assignment; a WSL host and a host that nobody "
             "knows get nothing", {"planned": planned, "item": there, "refused": bad},
             planned.get("result") == "done" and there == {"state": "planned", **{k: bodies[0][k] for k in ("phase", "iteration", "repo", "minor")}}
             and all(b["exit"] == 1 and b.get("state") == "refused" for b in bad.values()) and given() == bodies)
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
    args = parser.parse_args()
    sys.exit(main(args.evidence))
