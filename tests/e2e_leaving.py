"""Live e2e: what leaves a host. A real supervisor and the real commands of a session, over local remotes. A text
that may not leave is refused and the clean one goes; a commit is pushed only after its gates; a branch is
deleted only once it is merged; and the conductor sweeps the refs of a closed item.

The session's calls need the process of a session that lives, and the agent tool starts none, so this driver gives
its own. GitHub is a stand-in for `gh` that reads the local fork and keeps every call. The pull request that merges is a
line that this driver writes in its book.

    python tests/e2e_leaving.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import sys
import time
import zipfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from pip._vendor import distlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from effects.leaving import GATES  # noqa: E402
from ledger import lease as L  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402
from verify.records import Item  # noqa: E402

# In parts, so that no check of this repository reads one here.
ADDRESS, SECRET = "100." + "101.102.103", "ghp_" + "A1b2" * 9
BAD = {"a credential": f"it said {SECRET}", "a machine of a tailnet": f"seen at {ADDRESS}", "a credit": "Generated " + "with Claude",
       "a long dash": "one " + chr(0x2014) + " two", "a private name": "as vadgr-" + "docs says"}
GH = '''
import json, os, re, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
fork, args, book = os.path.join(here, "..", "bot", "vadgr.git"), sys.argv[1:], os.path.join(here, "github.json")
state = json.load(open(book)) if os.path.exists(book) else {"calls": [], "comments": [], "pulls": []}
def git(*a):
    return subprocess.run(["git", "-C", fork, *a], capture_output=True, text=True)
def answer(status, body):
    print(f"HTTP/2.0 {status} x\\nX-A: b\\n\\n" + json.dumps(body))
    json.dump(state, open(book, "w"))
    sys.exit(0 if status < 300 else 1)
if args[:2] == ["api", "rate_limit"]:
    print(json.dumps({"resources": {"core": {"remaining": 5000, "reset": 9}}}))
    sys.exit(0)
read = args[:2] == ["api", "--include"]
path = args[2] if read else args[3] if args[:2] == ["api", "-X"] else ""
if not read and path:
    state["calls"].append([args[2], path])
ref = re.search(r"repos/bot/vadgr/git/refs?/heads/(.+)", path)
two = re.search(r"repos/bot/vadgr/compare/([0-9a-f]+)\\.\\.\\.(.+)", path)
if ref and read:
    tip = git("rev-parse", "--verify", "-q", "refs/heads/" + ref.group(1)).stdout.strip()
    answer(200, {"object": {"sha": tip}}) if tip else answer(404, {})
elif ref:
    answer(204 if git("update-ref", "-d", "refs/heads/" + ref.group(1)).returncode == 0 else 422, {})
elif two:
    answer(200, {"status": "ahead" if git("merge-base", "--is-ancestor", two.group(1), two.group(2)).returncode == 0 else "diverged"})
elif "/pulls?" in path:
    answer(200, [p for p in state["pulls"] if f"head=bot:{p['head']['ref']}&" in path])
elif path.startswith("repos/ORG/vadgr/issues/5/comments"):
    if not read:
        state["comments"].append({"body": args[-1].removeprefix("body=")})
    answer(200 if read else 201, state["comments"])
else:
    answer(404, {})
'''


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "leaving-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    w, left = World("vadgr-leaving-", supervisor_cycle_s=1, lease_renewal_interval_s=3, wip_snapshot_interval_s=600), -1
    upstream, fork, state = w.work / "ORG" / "vadgr.git", w.work / "bot" / "vadgr.git", State(w.home)
    book = w.bin / "github.json"

    def call(script: str, *a: str) -> dict:
        got = w.run(str(SKILL / script), *a, "--nonce", state.read_text("nonce") or "", "--token", state.read_text("main-token") or "",
                    "--home", str(w.home))
        try:
            return {"exit": got["exit"], **json.loads(got["out"])}
        except ValueError:
            return got

    def do(kind: str, item: str = "item-1", **fields: str) -> dict:
        return call("effects/run.py", "do", kind, *(part for k, v in {"repo": "ORG/vadgr", **fields}.items() for part in ("--field", f"{k}={v}")),
                    "--reason", "e2e", "--item", item, "--epoch", "1")

    def said(got: dict) -> list:
        return [got.get("state") or got.get("result"), got.get("why", "")]

    def github() -> dict:
        return json.loads(book.read_text()) if book.exists() else {"calls": [], "comments": [], "pulls": []}

    def at_fork(branch: str) -> str:
        return w.git(fork, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")

    def judged(key: str) -> dict:
        return {gate: said(call("gates/repo.py", gate, "--key", key)) for gate in GATES}

    def refs() -> set[str]:
        return set(w.git(w.storage, "for-each-ref", "--format=%(refname)", "refs/vadgr/").splitlines())

    try:
        (w.bin / "gh.py").write_text(GH, encoding="utf-8", newline="\n")
        if w.platform == "windows":
            # The launcher that pip gives each tool, since a .cmd file cuts an argument at its first line break.
            main_, made = f'import runpy, sys\nsys.argv[0] = r"{w.bin / "gh.py"}"\nrunpy.run_path(sys.argv[0], run_name="__main__")\n', io.BytesIO()
            with zipfile.ZipFile(made, "w") as z:
                z.writestr("__main__.py", main_)
            launcher = (Path(distlib.__file__).parent / "t64.exe").read_bytes()
            (w.bin / "gh.exe").write_bytes(launcher + f'#!"{sys.executable}"\n'.encode() + made.getvalue())
        else:
            (w.bin / "gh").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/gh.py" "$@"\n')
            (w.bin / "gh").chmod(0o755)
        w.owner_writes("hosts.json", json.dumps(host_map([host(HOST, "m1", "windows", (20000, 20099))])))
        for bare in (upstream, fork):
            bare.parent.mkdir()
            w.git(w.work, "init", "-q", "--bare", "-b", "main", str(bare))
        seed = w.work / "seed"
        w.git(w.work, "init", "-q", "-b", "main", str(seed))
        for a in (("config", "user.name", "s"), ("config", "user.email", "s@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("config", "core.autocrlf", "false")):
            w.git(seed, *a)
        (seed / "scripts").mkdir()
        for name in ("check_no_secrets", "secret_patterns", "check_no_ai_attribution"):
            shutil.copy(SKILL / "scripts" / f"{name}.py", seed / "scripts")
        (seed / "code.txt").write_text("one\n", newline="\n")
        w.git(seed, "add", "-A")
        w.git(seed, "commit", "-q", "-m", "seed")
        w.git(seed, "push", "-q", upstream.as_uri(), "main")
        product = w.home / "repos" / "vadgr"
        w.git(w.work, "clone", "-q", fork.as_uri(), str(product))
        w.git(product, "remote", "add", "upstream", upstream.as_uri())
        w.git(product, "config", "core.autocrlf", "false")
        write_config(w.home, Config(w.remote.as_uri(), "control", [Clone("skill", w.docs.as_uri(), None), Clone("repos/vadgr", fork.as_uri(), upstream.as_uri())],
                                    "", w.storage.as_uri()))
        for item in ("item-1", "item-2"):
            L.conductor_record(w.ledger, "assignment", {"item": item, "host": HOST, "epoch": 1, "repos": ["ORG/vadgr"], "phase": 0, "iteration": 14,
                                                        "repo": "ORG/vadgr", "minor": "0.9.9"})
        resumed = w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))
        up = w.until(lambda: w.running(w.one) and bool(state.read_text("main-token")), 120)
        sessions = Sessions(w.home, w.platform, state.read_text("nonce"), None)
        sessions._put(replace(sessions.live_main(), process=machine.Process.me(w.platform)))
        planned = call("gates/items.py", "plan", "--item", "item-1", "--epoch", "1")

        bad = {name: do("comment", number="5", body=text) for name, text in BAD.items()}
        before, nothing = w.recorded("intent"), github()["calls"]
        good = do("comment", number="5", body="the tests pass on Windows")
        shown = [c["body"].split("\n")[0] for c in github()["comments"]]
        cell("E2E-LV1 a text", "a comment on a public repository that holds a credential, a machine of a tailnet, a credit to a tool, a long dash or a private name "
             "is refused, with no intent and no call, and no reason holds the credential or the address; the clean one is there once",
             {"resume": resumed["exit"], "up": up, "planned": planned.get("state"), "refused": {k: said(v) for k, v in bad.items()}, "intents": len(before),
              "calls": nothing, "clean": said(good), "comments": shown},
             up and all(v.get("state") == "refused" for v in bad.values()) and before == [] and nothing == [] and good.get("state") == "done"
             and shown == ["the tests pass on Windows"] and not any(x in json.dumps(bad) for x in (SECRET, ADDRESS)))

        opened = call("supervisor/work.py", "open", "--repo", "vadgr", "--item", "item-1", "--epoch", "1", "--branch", "fix")
        tree, key, branch = Path(opened.get("path", w.work / "none")), opened.get("key", ""), f"{HOST}/fix"

        def commits(text: str) -> str:
            (tree / "code.txt").write_text(text, newline="\n")
            w.git(tree, "commit", "-q", "-am", "feat: more")
            return w.git(tree, "rev-parse", "HEAD")

        one = commits("two\n")
        early = do("push-branch", branch=branch, commit=one)
        gates = judged(key)
        pushed = do("push-branch", branch=branch, commit=one)
        two = commits(f"two\nfor {ADDRESS}\n")
        later = judged(key)
        second = do("push-branch", branch=branch, commit=two)
        cell("E2E-LV2 a push", "a commit with no gates is refused and names them, and goes after they pass; the next commit names a machine of a tailnet, its gate refuses, "
             "and the branch stays at the first",
             {"early": said(early), "gates": gates, "pushed": said(pushed), "then": later, "second": said(second), "at_first": at_fork(branch) == one},
             early.get("state") == "refused" and all(g in early["why"] for g in GATES) and {g[0] for g in gates.values()} == {"pass"}
             and pushed.get("state") == "done" and later["public-text"][0] == "refused" and second.get("state") == "refused" and at_fork(branch) == one)

        unkept = do("delete-branch", branch=branch)
        was = at_fork(branch)
        book.write_text(json.dumps({**github(), "pulls": [{"merged_at": "2026-12-13T00:00:00Z", "head": {"ref": "vadgr/0.14/item-1", "sha": one}}]}))
        merged = do("delete-branch", branch=branch)
        cell("E2E-LV3 a deletion", "a branch whose tip nobody merged or kept is refused and stays; after a pull request of the item merged at that tip it is deleted",
             {"unkept": said(unkept), "stayed": was == one, "merged": said(merged), "after": at_fork(branch), "writes": github()["calls"]},
             unkept.get("state") == "refused" and was == one and merged.get("state") == "done" and at_fork(branch) == "")

        its = {f"refs/vadgr/wip/vadgr/{i}/{HOST}/fix/1/{h}/0" for i in ("item-1", "item-2") for h in (HOST, "vadgr-macos-01")} \
            | {f"refs/vadgr/evidence/{i}/vadgr-macos-01/A" for i in ("item-1", "item-2")}
        stay = {f"refs/vadgr/archive/vadgr/item-1/{HOST}/fix/1/pushed/{HOST}", f"refs/vadgr/wip/probe-{HOST}"}
        w.git(seed, "push", "-q", w.storage.as_uri(), *(f"+HEAD:{name}" for name in sorted(its | stay)))
        ticked = [call("supervisor/tick.py", what).get("exit") for what in ("begin", "finish")]          # a conductor shows progress
        holds = w.until(lambda: (state.read("lease") or {}).get("holds") is True, 120)
        w.owner_writes("HALT", "e2e")
        time.sleep(5)
        w.ledger.append("item", Item("item-1", 1, "closed", "", one, "", 0, 14, "ORG/vadgr", "0.9.9").body())
        w.ledger.push()
        time.sleep(20)
        halted = its <= refs()
        (w.owner / "HALT").unlink()
        w.git(w.owner, "commit", "-q", "-am", "go on")
        w.git(w.owner, "push", "-q", "origin", "control")
        two_ = {name for name in its if "/item-2/" in name}
        swept = w.until(lambda: its & refs() == two_, 180)
        cell("E2E-LV4 a closed item", "under HALT its refs stay; then the conductor deletes the snapshots and the evidence of every host for that item, and "
             "an archive, the probe of setup and the refs of an open item stay",
             {"ticked": ticked, "holds": holds, "under_halt": halted, "swept": swept, "left": sorted(refs() - {f"refs/vadgr/heartbeat/{HOST}"})},
             holds and halted and swept and stay <= refs())
    finally:
        log = w.home / "logs" / "supervisor.log"
        logged = log.read_text(errors="replace")[-2000:] if log.exists() else ""
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": w.platform,
                  "supervisors_left": left, "log": logged, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        kept = w.hidden(result).replace(ADDRESS, "<tailnet address>").replace(SECRET, "<credential>")
        (out / "results.json").write_text(kept, encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if not left else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) and not left else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
