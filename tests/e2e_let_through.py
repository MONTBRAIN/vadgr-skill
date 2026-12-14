"""Live e2e: what a gate, a stop and a report must not let through. One real supervisor over local remotes:
the owner stops the host while a session lives, the agent's login is gone, an effect never settles, a blocked
item asks for a state whose gates are owed, and a product clone is damaged while a commit is only there.

The agent tool is a stand-in that starts nothing, and the limits are short. `tick.py begin` asks the real
GitHub for this login's rate limit, and nothing else of it.

    python tests/e2e_let_through.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.view import LedgerView  # noqa: E402
from ledger import lease as L  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402

LIMITS = dict(supervisor_cycle_s=1, heartbeat_period_s=5, stale_limit_s=15, wip_snapshot_interval_s=600, reprobe_interval_s=3,
              backoff_initial_s=1, backoff_max_s=2)
ITEM = {"phase": 0, "iteration": 14, "repo": "ORG/vadgr", "minor": "0.9.9", "repos": ["ORG/vadgr"], "host": HOST, "epoch": 1}


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "let-through-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    w, left = World("vadgr-through-", **LIMITS), -1
    state = State(w.home)
    w.env["VADGR_HOME"] = str(w.home)         # as the settings of a session's folder say it
    try:
        w.owner_writes("hosts.json", json.dumps(host_map([host(HOST, "m1", "windows", (20000, 20099))])))
        tool = w.bin / "stand_in.py"
        tool.write_text(tool.read_text().replace(
            'print(json.dumps({"loggedIn": True}))', 'print(json.dumps({"loggedIn": not os.path.exists(book.replace("sessions.json", "out"))}))'))
        upstream, fork, seed = w.work / "upstream.git", w.work / "fork.git", w.work / "seed"
        for bare in (upstream, fork):
            w.git(w.work, "init", "-q", "--bare", "-b", "main", str(bare))
        w.git(w.work, "init", "-q", "-b", "main", str(seed))
        for a in (("user.name", "s"), ("user.email", "s@vadgr.invalid"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            w.git(seed, "config", *a)
        (seed / "code.txt").write_text("one", newline="\n")
        w.git(seed, "add", "-A")
        w.git(seed, "commit", "-q", "-m", "seed")
        w.git(seed, "push", "-q", upstream.as_uri(), "main")
        product = w.home / "repos" / "vadgr"
        w.git(w.work, "clone", "-q", fork.as_uri(), str(product))
        w.git(product, "remote", "add", "upstream", upstream.as_uri())
        write_config(w.home, Config(w.remote.as_uri(), "control", [
            Clone("skill", w.docs.as_uri(), None), Clone("repos/vadgr", fork.as_uri(), upstream.as_uri())], "", w.storage.as_uri()))
        L.conductor_record(w.ledger, "assignment", {"item": "item-1", **ITEM})
        w.ledger.push()
        w.git(w.work, "clone", "-q", "--branch", "ledger", w.remote.as_uri(), str(w.work / "phone"))
        view = LedgerView(w.work / "phone")

        def told(name: str) -> list[str]:
            view.refresh()
            return [r.body.get("state", "once") for r in view.all_records() if r.kind == "escalation" and r.body["condition"] == name]

        def why(name: str) -> str:
            return next((r.body["why"] for r in view.all_records() if r.kind == "escalation" and r.body["condition"] == name), "")

        def screen(*name: str) -> list[str]:
            return w.run(str(SKILL / "commands" / "status.py"), *name)["out"].splitlines()

        def command(name: str) -> dict:
            return w.run(str(SKILL / "commands" / f"{name}.py"), "--home", str(w.home))

        def call(script: str, *a: str) -> dict:
            got = w.run(str(SKILL / script), *a, "--nonce", state.read_text("nonce"), "--token", state.read_text("main-token"),
                        "--home", str(w.home))
            try:
                return {"exit": got["exit"], **json.loads(got["out"])}
            except ValueError:
                return got

        def live() -> list[str]:
            return [r["id"] for r in w.sessions() if r["live"]]

        def acting() -> bool:
            s = Sessions(w.home, w.platform, state.read_text("nonce"), None)
            main_ = s.live_main()
            return w.running(w.one) and main_ is not None and main_.nonce == state.read_text("nonce")

        begun = command("resume")
        up = w.until(acting, 120)
        plain = screen()
        cell("E2E-LT1 nothing is wrong", "the supervisor runs with one live session, and `status` finds the ledger by itself",
             {"resume": begun, "live": len(live()), "screen": plain}, up and len(live()) == 1 and any(HOST[6:] in line for line in plain))

        planned = call("gates/items.py", "plan", "--item", "item-1", "--epoch", "1")
        row = {**call("gates/items.py", "show", "--item", "item-1").get("item", {}), "state": "designed"}
        # What the gates of the design write when they pass, which this world has no reviewer for.
        w.ledger.append("item", row)
        w.ledger.append("finding", {"item": "item-1", "finding": "f1", "gate": "design-review", "title": "a title", "where": "a.md",
                                    "detail": "the whole text", "epoch": 1})
        w.ledger.push()
        blocked = call("gates/items.py", "move", "--item", "item-1", "--to", "blocked", "--why", "e2e")
        past = call("gates/items.py", "move", "--item", "item-1", "--to", "implementing", "--why", "e2e")
        back = call("gates/items.py", "move", "--item", "item-1", "--to", "designed")
        begin, shown = call("supervisor/tick.py", "begin"), call("gates/items.py", "show", "--item", "item-1")
        cell("E2E-LT2 a blocked item", "an item that was blocked at `designed` is refused at `implementing` and goes back; `begin` lists "
             "its open finding and `show` has the whole text",
             {"planned": planned.get("result"), "blocked": blocked.get("result"), "past": past, "back": back.get("result"),
              "begin": begin.get("findings"), "shown": shown.get("findings")},
             blocked["exit"] == 0 and past["exit"] != 0 and back["exit"] == 0 and [f["finding"] for f in begin.get("findings", [])] == ["f1"]
             and shown["findings"][0]["detail"] == "the whole text")

        was = live()
        stopped = command("stop")
        ended = w.until(lambda: not live(), 60)
        free = w.until(lambda: (State(w.home).read("lease") or {}).get("holds") is False, 60)
        halted = screen()
        none = not w.until(lambda: bool(live()), 15)
        cell("E2E-LT3 the owner stops the host", "the live session ends at once and no other begins, the role is let go, the screen says "
             "who stopped it, and nobody is told of it as a fault",
             {"was": len(was), "stop": stopped, "ended": ended, "holds": not free, "screen": halted, "start": told("start")},
             len(was) == 1 and ended and free and none and any("owner" in line for line in halted) and told("start") == [])

        (w.bin / "out").write_text("")
        on = command("auto_implement")
        gone = w.until(lambda: told("start") == ["set"], 120)
        (w.bin / "out").unlink()
        in_ = w.until(acting, 120)
        ticked = call("supervisor/tick.py", "begin").get("state"), call("supervisor/tick.py", "finish").get("state")
        over = w.until(lambda: told("start") == ["set", "cleared"], 60)
        cell("E2E-LT4 the agent's login is gone", "a host that cannot start a session is told once, with the reason, and the first whole tick of the next session ends that",
             {"start": on, "tick": ticked, "told": told("start"), "why": why("start")}, gone and in_ and over)

        w.ledger.append("intent", {"key": "e2e", "kind": "push-branch", "fields": {"repo": "ORG/vadgr", "branch": "x"}, "reason": "e2e", "claim": {}})
        w.ledger.push()
        open_ = w.until(lambda: told("effects") == ["set"], 120)
        w.ledger.append("completion", {"key": "e2e", "result": "failed", "detail": "e2e"})
        w.ledger.push()
        settled = w.until(lambda: told("effects") == ["set", "cleared"], 120)
        cell("E2E-LT5 an effect that does not settle", "an intent older than the stale limit is told, and its end too",
             {"told": told("effects"), "why": why("effects")}, open_ and settled)

        made = call("supervisor/work.py", "open", "--repo", "vadgr", "--item", "item-1", "--epoch", "1", "--branch", "fix")
        path = Path(made.get("path", w.work / "none"))
        (path / "code.txt").write_text("only here", newline="\n")
        w.git(path, "commit", "-q", "-am", "never pushed")
        tip = w.git(path, "rev-parse", "HEAD")
        blob = w.git(path, "rev-parse", "HEAD~1:code.txt")
        machine.end(w.holder(), w.platform)
        torn = product / ".git" / "objects" / blob[:2] / blob[2:]
        whole = torn.exists()
        if whole:
            torn.chmod(0o644)
            torn.write_bytes(b"")
        else:                                    # the objects came as a pack: the list of refs is torn
            (product / ".git" / "config").write_bytes(b"\0" * 40)
        state.write_text("boot", "an earlier boot")
        command("resume")
        up = w.until(acting, 180)
        aside = [p.name[:14] for p in product.parent.iterdir() if ".damaged-" in p.name]
        lost = w.git(product, "branch", "--list", f"{HOST}/fix")
        resumed = call("supervisor/work.py", "resume", "--key", made.get("key", ""))
        cell("E2E-LT6 a damaged clone", "the clone is set aside and made again without the branch, and the resume brings back the commit that "
             "was never pushed", {"aside": aside, "branch_after_the_new_clone": lost, "state": resumed.get("state"), "why": resumed.get("why"),
                                  "same_commit": resumed.get("base") == tip, "torn": "one object" if whole else "the configuration"},
             up and len(aside) == 1 and lost == "" and resumed.get("state") == "resumed" and resumed.get("base") == tip
             and (path / "code.txt").read_text() == "only here")
    finally:
        log = w.home / "logs" / "supervisor.log"
        logged = log.read_text(errors="replace")[-2000:] if log.exists() else ""
        left = w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": w.platform,
                  "supervisors_left": left, "log": logged, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if not left else "SUPERVISORS LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and not left else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
