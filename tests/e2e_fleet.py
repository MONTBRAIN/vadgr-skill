"""Live e2e: two supervisors as real processes over one local ledger,
with a stand-in agent tool and short constants. One is the conductor. The other is killed
and started again, and a third host only ever beat once. The dates are GitHub's.

    python tests/e2e_fleet.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.gone import RETIRED, named_out  # noqa: E402
from commands.register import heartbeat  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import Authority, work_claim  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.config import Clone, Config, write_config  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402

LINUX, MAC = "vadgr-linux-01", "vadgr-macos-01"


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "fleet-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    w = World("vadgr-fleet-", supervisor_cycle_s=1, heartbeat_period_s=2, stale_limit_s=20, restart_grace_s=15, retirement_window_s=60,
              lease_renewal_interval_s=1, stuck_threshold_s=86400, stuck_grace_s=5)
    other, left, seen = w.work / "home2", -1, []
    try:
        other.mkdir()
        (other / "host.json").write_text(json.dumps({"schema": 1, "host_id": LINUX}))
        (other / "enabled").write_text("{}")
        write_config(other, Config(w.remote.as_uri(), "control", [Clone("skill", w.docs.as_uri(), None)], store_url=w.storage.as_uri()))
        theirs = Ledger(other / "ledger", LINUX, w.remote.as_uri(), lock_path=other / "ledger.lock")
        theirs.create_or_join(Lease(HOST, 1, 0, 900))
        mac = Ledger(w.work / "mac", MAC, w.remote.as_uri(), lock_path=w.work / "mac.lock")
        mac.create_or_join(Lease(HOST, 1, 0, 900))
        for ledger in (w.ledger, theirs, mac):
            ledger.append("setup", {"state": "admitted", "reason": ""})
            ledger.push()

        def start(home: Path) -> None:
            w.run(str(SKILL / "commands" / "resume.py"), "--home", str(home))

        def live(home: Path):
            named = holder(home)
            if named is not None and named not in seen:
                seen.append(named)
            return named if named is not None and named.alive(w.platform) else None

        def kill(home: Path) -> None:
            machine.end(live(home), w.platform)

        view = LedgerView(w.work / "view")
        w.git(w.work, "clone", "-q", "--branch", "ledger", w.remote.as_uri(), str(w.work / "view"))

        def probe() -> list:
            view.refresh()               # a clone of its own: the supervisors fetch in theirs
            return view.records(HOST)

        def probe_of(host: str) -> list:
            view.refresh()
            return view.records(host)

        def mine(kind: str, host: str | None = None) -> list[dict]:
            return [r.body for r in probe() if r.kind == kind and (host is None or r.body.get("host") == host)]

        def states(kind: str, host: str) -> list[str]:
            return [b["state"] for b in mine(kind, host)]

        def until(test, limit_s: float) -> bool:
            deadline = time.monotonic() + limit_s
            while time.monotonic() < deadline:
                if test():
                    return True
                time.sleep(1)
            return False

        def held(item: str) -> list[tuple[str, int]]:
            return [(b["host"], b["epoch"]) for b in mine("assignment") if b["item"] == item]

        def say() -> dict:
            a = w.alive()
            return {k: a.get(k) for k in ("phase", "reason")}

        start(w.home)
        start(other)
        up = until(lambda: live(w.home) is not None and live(other) is not None, 90)
        time.sleep(6)
        L.conductor_record(w.ledger, "assignment", {"item": "item-1", "host": LINUX, "epoch": 1, "repos": ["ORG/vadgr"]})
        w.ledger.push()
        holds = until(lambda: (State(w.home).read("lease") or {}).get("holds") is True, 60)
        time.sleep(40)
        cell("E2E-FL1 two that live", "both supervisors beat, the conductor holds the lease, and after twice the stale limit nothing is "
             "recorded of the living host and its item stays",
             {"up": up, "holds": holds, "first-stale": states("first-stale", LINUX), "held": held("item-1"), **say()},
             up and holds and states("first-stale", LINUX) == [] and held("item-1") == [(LINUX, 1)])

        kill(other)
        stale = until(lambda: states("first-stale", LINUX) == ["open"], 60)
        kept = held("item-1")
        dead = until(lambda: states("first-dead", LINUX) == ["open"], 60)
        moved = until(lambda: len(held("item-1")) == 2, 30)
        time.sleep(15)
        dates = [b["date"] for kind in ("first-stale", "first-dead") for b in mine(kind, LINUX)]
        cell("E2E-FL2 a killed host", "its beat goes stale and the item stays through the grace; then it is dead by GitHub's date and the item "
             "is given to the living host exactly once", {"dates": dates, "held_in_the_grace": kept, "held": held("item-1")},
             stale and kept == [(LINUX, 1)] and dead and moved and held("item-1") == [(LINUX, 1), (HOST, 2)])

        start(other)
        back = until(lambda: states("first-stale", LINUX) == ["open", "closed"] and states("first-dead", LINUX) == ["open", "closed"], 90)
        time.sleep(10)
        cell("E2E-FL3 a host that returns", "its fresh beat closes both records, and the item that was given away stays away",
             {"first-stale": states("first-stale", LINUX), "first-dead": states("first-dead", LINUX), "held": held("item-1")},
             back and held("item-1") == [(LINUX, 1), (HOST, 2)])

        heartbeat(w.storage.as_uri(), MAC, "running", "")
        L.conductor_record(w.ledger, "assignment", {"item": "item-2", "host": MAC, "epoch": 1, "repos": ["ORG/vadgr"]})
        w.ledger.push()
        # The mac host never beat, so it can be retired before this cell starts; its item is then
        # given away in a later pass. Wait for both before anything is recorded.
        retired = until(lambda: mine("retirement", MAC) != [] and len(held("item-2")) == 2, 180)
        cell("E2E-FL4 a host that stays away", "past the retirement window of being dead it is retired by the conductor, once",
             {"retirement": mine("retirement"), "held": held("item-2"), "first-dead": mine("first-dead", MAC)},
             retired and [b["by"] for b in mine("retirement", MAC)] == ["conductor"] and len(held("item-2")) == 2)

        asked = w.run(str(SKILL / "commands" / "retire.py"), LINUX, "the machine is sold", "--home", str(other))
        done = until(lambda: mine("retirement", LINUX) != [], 60)
        again = w.run(str(SKILL / "commands" / "retire.py"), LINUX, "the machine is sold", "--home", str(other))
        time.sleep(5)
        cell("E2E-FL5 the owner's retire", "a request from another host is done at once by the conductor although that host lives; a second "
             "one finds it retired", {"asked": asked, "again": again, "retirement": mine("retirement", LINUX)},
             asked["exit"] == 0 and done and again["out"].endswith("is retired already") and [b["by"] for b in mine("retirement", LINUX)] == ["owner"])

        enabled = other / "enabled"
        out_now = until(lambda: not enabled.exists(), 60)
        theirs_now = State(other)                # a stand-in session does nothing by itself, so its next tick is run here
        tick = w.run(str(SKILL / "supervisor" / "tick.py"), "begin", "--nonce", (theirs_now.read_text("nonce") or "").strip(),
                     "--token", (theirs_now.read_text("main-token") or "").strip(), "--home", str(other))
        told = until(lambda: (theirs_now.read("alive") or {}).get("reason") == "this host is not enabled", 60)
        says = {k: (theirs_now.read("alive") or {}).get(k) for k in ("phase", "reason")}
        stops = [b for r in probe_of(LINUX) if r.kind == "stop" for b in [r.body]]
        starts = w.run(str(SKILL / "commands" / "auto_implement.py"), "--home", str(other))
        theirs_seen = LedgerView(other / "ledger", control_branch="control")
        authority = Authority(theirs_seen, LINUX, "ORG/docs")
        halted = authority.halted()
        refused = authority.why_not("push-branch", {"repo": "ORG/vadgr", "branch": f"{LINUX}/item-3", "commit": "c"}, work_claim("item-3", 1))
        # What the pass of an admission writes, in its order: the record, and then the file.
        theirs.append("setup", {"state": "admitted", "reason": "", "answers": named_out(theirs_seen.with_own(theirs), LINUX)})
        theirs.push()
        enabled.write_text("{}")
        L.conductor_record(w.ledger, "assignment", {"item": "item-3", "host": LINUX, "epoch": 1, "repos": ["ORG/vadgr"]})
        w.ledger.push()
        time.sleep(40)
        cleared = [r.body["state"] for r in probe_of(LINUX) if r.kind == "stop"]
        cell("E2E-FL6 a retired host knows it, and comes back", "the retired host is no longer enabled and says why; its session leaves at the next tick, "
             "no other one starts, and an effect is refused; after an admission it keeps its file and its item, and the old request "
             "does not retire it again",
             {"out": out_now, "tick": tick["out"], "told": told, "says": says, "stops": stops, "auto-implement": starts,
              "refused": refused, "enabled_after": enabled.exists(),
              "stops_after": cleared, "retirement": mine("retirement", LINUX), "held": held("item-3")},
             out_now and '"state": "end"' in tick["out"] and '"code": 4' in tick["out"] and told and [b["reason"] for b in stops] == [RETIRED]
             and starts["exit"] == 4 and halted is None and refused == RETIRED
             and enabled.exists() and cleared == ["set", "cleared"] and len(mine("retirement", LINUX)) == 1 and held("item-3") == [(LINUX, 1)])
    finally:
        for named in (holder(other), w.holder()):
            if named is not None:
                machine.end(named, w.platform)
        others = [p for p in seen if p.alive(w.platform)]
        left = w.end() + len(others)
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": w.platform,
                  "supervisors_left": left, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 else "SOMETHING LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and left == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
