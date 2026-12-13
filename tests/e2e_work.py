"""Live e2e: the calls of a session as processes, against bare repositories
that stand for the upstream, the fork and the snapshot store, with the supervisor's own
process taking the snapshots. The cut is a supervisor killed, a worktree torn, and
another boot id on disk. Then one item works for longer than it may. `tick.py begin` asks the real
GitHub for this login's rate limit, and nothing else of it.

    python tests/e2e_work.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ledger import lease as L  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402
from tests.set_one import full_constants  # noqa: E402

# Cut in two, so that no scanner takes this file for one that holds a credential.
SECRET = "ghp_" + "A1b2" * 9


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "work-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    w = World("vadgr-work-", supervisor_cycle_s=2, wip_snapshot_interval_s=5)
    left = -1
    upstream, fork, store = (w.work / f"{n}.git" for n in ("upstream", "fork", "store"))
    state = State(w.home)

    def call(*a: str, script: str = "supervisor/work.py") -> dict:
        nonce, token = state.read_text("nonce"), state.read_text("main-token")
        got = w.run(str(SKILL / script), *a, "--nonce", nonce, "--token", token, "--home", str(w.home))
        try:
            return {"exit": got["exit"], **json.loads(got["out"])}
        except ValueError:
            return got

    def tick(*a: str) -> dict:
        return call(*a, script="supervisor/tick.py")

    def gate(*a: str) -> dict:
        return call(*a, "--item", "item-3", script="gates/items.py")

    def refs() -> dict:
        # The snapshots only: the supervisor's heartbeat ref is in the store too.
        shown = w.git(store, "for-each-ref", "--format=%(refname) %(objectname)", "refs/vadgr/wip/")
        return dict(line.split() for line in shown.splitlines())

    def held(name: str, text: str) -> bool:
        """Some snapshot in the store holds this text under this name."""
        for commit_id in refs().values():
            try:
                if w.git(store, "show", f"{commit_id}:{name}") == text:
                    return True
            except RuntimeError:
                continue
        return False

    def running() -> bool:
        return w.running(w.one)

    def resume() -> dict:
        return w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))

    def acting() -> bool:
        """The stand-in has no process, so the driver gives the main session its own."""
        s = Sessions(w.home, w.platform, state.read_text("nonce"), None)
        main_ = s.live_main()
        return main_ is not None and main_.nonce == state.read_text("nonce")

    try:
        for bare in (upstream, fork, store):
            w.git(w.work, "init", "-q", "--bare", "-b", "main", str(bare))
        seed = w.work / "seed"
        w.git(w.work, "init", "-q", "-b", "main", str(seed))
        for a in (("config", "user.name", "s"), ("config", "user.email", "s@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("config", "core.autocrlf", "false")):
            w.git(seed, *a)
        (seed / "code.txt").write_text("one", newline="\n")
        w.git(seed, "add", "-A")
        w.git(seed, "commit", "-q", "-m", "seed")
        w.git(seed, "push", "-q", upstream.as_uri(), "main")
        product = w.home / "repos" / "vadgr"
        w.git(w.work, "clone", "-q", fork.as_uri(), str(product))
        w.git(product, "remote", "add", "upstream", upstream.as_uri())
        w.git(product, "config", "core.autocrlf", "false")
        write_config(w.home, Config(w.remote.as_uri(), "control", [
            Clone("skill", w.docs.as_uri(), None), Clone("repos/vadgr", fork.as_uri(), upstream.as_uri())], "", store.as_uri()))
        L.conductor_record(w.ledger, "assignment", {"item": "item-1", "host": HOST, "epoch": 1, "repos": ["ORG/vadgr"]})
        resume()
        up = w.until(lambda: running() and acting(), 60)

        wrong = call("open", "--repo", "vadgr", "--item", "item-1", "--epoch", "2", "--branch", "fix")
        opened = call("open", "--repo", "vadgr", "--item", "item-1", "--epoch", "1", "--branch", "fix")
        path = Path(opened.get("path", w.work / "none"))
        cell("E2E-WK1 open", "an epoch that this host does not hold is refused; its own opens a worktree of the upstream on "
             "a branch of this host", {"wrong": wrong, "opened": {k: opened.get(k) for k in ("state", "branch", "exit")}, "up": up},
             up and wrong["exit"] == 1 and opened["exit"] == 0 and (path / "code.txt").read_text() == "one"
             and w.git(path, "branch", "--show-current") == f"{HOST}/fix")

        (path / "code.txt").write_text("edited", newline="\n")
        (path / "new.txt").write_text("new", newline="\n")
        stored = w.until(lambda: held("code.txt", "edited") and held("new.txt", "new"), 60)
        cell("E2E-WK2 the snapshot", "the supervisor alone stores uncommitted work, tracked and not, and the worktree is as it "
             "was", {"refs": len(refs()), "status": w.git(path, "status", "--porcelain").split("\n")},
             stored and (path / "code.txt").read_text() == "edited" and "new.txt" in w.git(path, "status", "--porcelain"))

        (path / "leak.txt").write_text(f"key {SECRET}", newline="\n")
        (path / "after.txt").write_text("after the secret", newline="\n")
        time.sleep(20)
        leaked = held("leak.txt", f"key {SECRET}") or held("after.txt", "after the secret")
        (path / "leak.txt").unlink()
        again = w.until(lambda: held("after.txt", "after the secret"), 60)
        cell("E2E-WK3 a secret", "no snapshot that holds a credential reaches the store, and the snapshots go on when it is "
             "gone", {"leaked": leaked, "goes_on": again}, not leaked and again)

        (path / "code.txt").write_text("committed later", newline="\n")
        w.git(path, "commit", "-q", "-am", "later")
        machine.end(w.holder(), w.platform)
        (path / "new.txt").write_bytes(b"\0\0\0")
        (path / "lost.txt").write_text("after the last snapshot")
        for lock in (product / ".git" / "worktrees" / path.name / "index.lock", w.home / "ledger" / ".git" / "index.lock"):
            lock.write_text("")
            # As a real cut leaves it: written before this boot.
            os.utime(lock, (time.time() - time.monotonic() - 3600,) * 2)
        state.write_text("boot", "an earlier boot")
        before = refs()
        resume()
        up = w.until(lambda: running() and acting(), 120)
        listed = call("list")
        time.sleep(12)
        untouched = refs() == before
        resumed = call("resume", "--key", opened["key"])
        cell("E2E-WK4 the cut", "after a restart the stale locks are gone, the torn worktree is listed and not snapshotted, and "
             "its resume restores the snapshot, keeps the later commit, and drops the torn file",
             {"listed": listed.get("worktrees", [{}])[0].get("resume"), "not_snapshotted": untouched,
              "resumed": {k: resumed.get(k) for k in ("state", "applied", "kept_aside", "why")}},
             up and listed["worktrees"][0]["resume"] is True and untouched and resumed["exit"] == 0
             and (path / "new.txt").read_text() == "new" and (path / "code.txt").read_text() == "committed later"
             and not (path / "lost.txt").exists() and (path / "after.txt").read_text() == "after the secret")

        (path / "more.txt").write_text("goes on", newline="\n")
        on = w.until(lambda: held("more.txt", "goes on"), 60)
        recorded = [b["key"] for b in w.recorded("resume")]
        w.git(path, "add", "-A")
        w.git(path, "commit", "-q", "-m", "all")
        early = call("close", "--key", opened["key"])
        w.git(path, "push", "-q", "origin", "HEAD")
        closed = call("close", "--key", opened["key"])
        cell("E2E-WK5 goes on and closes", "the resume is recorded, the snapshots go on, and a worktree closes only when its "
             "work is pushed", {"recorded": len(recorded), "snapshots": on, "early": early.get("why"), "closed": closed.get("state")},
             on and recorded == [opened["key"]] and early["exit"] == 1 and closed["exit"] == 0 and not path.exists())

        L.conductor_record(w.ledger, "assignment", {"item": "item-2", "host": HOST, "epoch": 1, "repos": ["ORG/vadgr"]})
        two = call("open", "--repo", "vadgr", "--item", "item-2", "--epoch", "1", "--branch", "two")
        path = Path(two.get("path", w.work / "none"))
        (path / "half.txt").write_text("half done", newline="\n")
        mine = call("abandon", "--key", two["key"])
        L.conductor_record(w.ledger, "assignment", {"item": "item-2", "host": "vadgr-other-01", "epoch": 2, "repos": ["ORG/vadgr"]})
        row = next(r for r in call("list")["worktrees"] if r["key"] == two["key"])
        gone = call("abandon", "--key", two["key"])
        # The archive is under refs/vadgr/archive/, which the snapshot listing above leaves out.
        archive = gone.get("ref", "")
        listed = w.git(store, "for-each-ref", "--format=%(objectname)", archive) if archive.startswith("refs/vadgr/") else ""
        text = w.git(store, "show", f"{listed}:half.txt") if listed else ""
        L.conductor_record(w.ledger, "assignment", {"item": "item-2", "host": HOST, "epoch": 3, "repos": ["ORG/vadgr"]})
        places = call("inherit", "--item", "item-2").get("places", [])
        told = [(p.get("what"), p.get("ref")) for p in places]
        # Every place of the old work: the archive, and any snapshot the supervisor took of that worktree first.
        snapshots = [ref for what, ref in told if what == "snapshot"]
        cell("E2E-WK6 the lost epoch", "work of an epoch that this host holds is not given up; of one that it lost, it is listed, its uncommitted work is "
             "archived, its worktree is gone, and the next holder is told every place of the work: the archive, and any snapshot of it",
             {"held": mine.get("why"), "lost": row.get("lost"), "abandoned": gone.get("state"), "ref": archive, "archived": text,
              "places": told},
             mine["exit"] == 1 and row.get("lost") is True and gone["exit"] == 0 and text == "half done" and not path.exists()
             and ("abandoned", archive) in told and len(told) == 1 + len(snapshots)
             and all(ref.startswith(f"refs/vadgr/wip/{two['key']}/") for ref in snapshots))

        L.conductor_record(w.ledger, "assignment", {"item": "item-3", "host": HOST, "epoch": 1, "repos": ["ORG/vadgr"], "phase": 0,
                                                    "iteration": 14, "repo": "ORG/vadgr", "minor": "0.9.9"})
        declared = "declare", "--kind", "own-build", "--item", "item-3", "--seconds", "600"
        planned = gate("plan", "--epoch", "1")
        tick("begin")
        idle = tick("finish"), w.recorded("worked")
        began = tick("begin")
        gate("step", "--name", "analyze", "--note", "read the code")
        time.sleep(5)
        ended = tick("finish", "--busy")
        charged = w.recorded("worked")
        cell("E2E-WK7 a tick is charged", "a tick that did nothing costs nothing, and one that recorded a step costs its item the seconds of the tick",
             {"planned": planned.get("state"), "idle": idle[1], "began": began.get("state"), "ended": ended.get("state"), "charged": charged},
             planned.get("state") == "planned" and idle[0]["exit"] == 0 and idle[1] == [] and began.get("state") == "go"
             and [(b["item"], b["epoch"]) for b in charged] == [("item-3", 1)] and 5 <= charged[0]["seconds"] < 120)

        tick("begin")
        first, again = tick(*declared), tick(*declared)
        gate("step", "--name", "red", "--note", "a test that fails")
        step = tick(*declared)
        w.ledger.append("gate", {"item": "item-3", "epoch": 1, "gate": "suites", "head": "a" * 40, "result": "fail"})
        new = tick(*declared)
        cell("E2E-WK8 a chain of declarations", "a second one is refused, also after a step, until this host has a new result",
             {"first": first.get("state"), "again": again, "after_a_step": step.get("state"), "after_a_result": new.get("state")},
             (first["exit"], again["exit"], step["exit"], new["exit"]) == (0, 1, 1, 0) and again.get("state") == "refused")

        limit = {**full_constants(), "supervisor_cycle_s": 2, "wip_snapshot_interval_s": 5}
        w.owner_writes("constants.json", json.dumps({**limit, "item_working_clock_s": 1}))
        stopped, twice = (next((b for b in tick("begin").get("blocked", []) if b["item"] == "item-3"), {}) for _ in range(2))
        blocks = [b["from"] for b in w.recorded("item") if b["item"] == "item-3" and b["state"] == "blocked"]
        kept = gate("move", "--to", "planned")
        w.owner_writes("constants.json", json.dumps(limit))
        freed = gate("move", "--to", "planned")
        cell("E2E-WK9 over the limit", "the next tick blocks the item once for the owner, it does not come back by itself, and it does when the "
             "owner raises the constant", {"blocked": {k: stopped.get(k) for k in ("why", "owner")}, "blocks": blocks, "kept": kept, "freed": freed},
             stopped.get("owner") == "change" and "item_working_clock_s" in stopped.get("why", "") and twice.get("owner") == "change"
             and blocks == ["planned"] and kept["exit"] == 1 and freed["exit"] == 0 and freed.get("state") == "planned")
    finally:
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": w.platform, "supervisors_left": left, "skill_commit": commit, "uncommitted_changes": dirty,
                  "cells": cells}
        (out / "results.json").write_text(w.hidden(result).replace(SECRET, "<secret>"), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 9 and all(c["result"] == "pass" for c in cells) and left == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
