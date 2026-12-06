"""Live e2e on the bridge machine: a real supervisor on the bridge host, with its arbiter, a
real closing child of the stand-in agent tool, and `phone/use.py` called the way a session calls
it. The cells that need the phone itself are `blocked` while no phone answers, and
the cell that needs a second machine is `not run`.

    python tests/e2e_phone.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import probes  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from phone.arbiter import Arbiter  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import VERSION_ONE  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "phone-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []
    # Probed through the server's own protocol, which starts no server.
    phone = probes.phone()

    def cell(cell_id: str, expected: str, observed: dict, result: str) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": result})
        print(f"{cell_id}: {result} {datetime.now():%H:%M:%S}", flush=True)

    w = World("vadgr-phone-", supervisor_cycle_s=1, heartbeat_period_s=2, stale_limit_s=20, restart_grace_s=15,
              lease_renewal_interval_s=1, stuck_threshold_s=86400, stuck_grace_s=5)
    seen: list = []
    known: dict = {}
    left = -1
    try:
        # This machine is the bridge, so this host's home has the arbiter.
        mine = next(h for h in VERSION_ONE["hosts"] if h["host_id"] == HOST)
        w.owner_writes("hosts.json", json.dumps({**VERSION_ONE, "phone_bridge_machine": mine["machine_id"]}))
        w.ledger.append("setup", {"state": "admitted", "reason": ""})
        w.ledger.push()
        arbiter = Arbiter(w.home)
        view = LedgerView(w.work / "view")
        w.git(w.work, "clone", "-q", "--branch", "ledger", w.remote.as_uri(), str(w.work / "view"))

        def said() -> list[dict]:
            view.refresh()          # a clone of its own: the supervisor fetches in its own
            return [r.body for r in view.records(HOST) if r.kind == "phone"]

        def live():
            named = holder(w.home)
            if named is not None and named not in seen:
                seen.append(named)
            return named if named is not None and named.alive(w.platform) else None

        def held() -> dict | None:
            got = arbiter.holder()
            if got is None:
                return None
            whose = "the child" if got.get("session") == known.get("child") else "the main session" if got.get("session") == token() else "another"
            return {"host": got.get("host"), "cell": got.get("cell"), "session": whose}

        def noted() -> int:
            folder = State(w.home).path("phone-held")
            return len(list(folder.iterdir())) if folder.is_dir() else 0

        def call(script: str, *a: str) -> dict:
            got = w.run(str(SKILL / script), *a, "--home", str(w.home))
            try:
                return {"exit": got["exit"], **json.loads(got["out"])}
            except ValueError:
                return {"exit": got["exit"], "err": got["err"]}

        def token() -> str:
            return (State(w.home).read_text("main-token") or "").strip()

        def nonce() -> str:
            return (State(w.home).read_text("nonce") or "").strip()

        def use(what: str, session: str, *more: str) -> dict:
            got = call("phone/use.py", "--nonce", nonce(), "--token", session, what, *more)
            got.pop("out", None)            # what adb printed is the device's, not the evidence's
            return got

        w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))
        up = w.until(lambda: live() is not None and token() != "", 120)
        first = said()[0] if w.until(lambda: said() != [], 60) else None
        cell("E2E-PH0 the bridge host says how the phone is", "its supervisor records the phone once, free, with whether "
             "it answers and why not; no token, nonce or serial", {"records": said()},
             "pass" if first is not None and first.get("holder") is None and set(first) == {"holder", "reachable", "why"}
             and len(said()) == 1 else "fail")
        brief = w.work / "brief.md"
        brief.write_text("a phone cell", encoding="utf-8")
        asked = call("supervisor/ask.py", "child", "--kind", "closing", "--item", "item-1", "--duration", "600",
                     "--brief-file", str(brief), "--nonce", nonce(), "--token", token())
        answered: dict = {}
        w.until(lambda: answered.update(call("supervisor/ask.py", "answer", asked.get("request", "x" * 32)))
                or answered.get("state") != "waiting", 60)
        child = answered.get("token", "")
        known["child"] = child
        took = use("take", child, "--cell", "PH-1")
        second = use("take", token(), "--cell", "PH-1b")
        served = use("adb", token(), "devices")
        holding = held()
        recorded = w.until(lambda: (said()[-1].get("holder") or {}).get("cell") == "PH-1", 60)
        cell("E2E-PH1 one session at a time", "a real closing child of the bridge host takes the phone in its own name; the main "
             "session of the same host finds it busy, held by that child's cell, and the arbiter accepts its adb under the child's hold",
             {"supervisor": up, "child": answered.get("state"), "take": took, "second": second,
              "served": {"state": served.get("state"), "adb_exit": served.get("code")}, "holder": holding},
             "pass" if up and took.get("state") == "held" and second.get("state") == "busy" and recorded
             and child not in json.dumps(said()) and served.get("state") == "ran"
             and second.get("by") == {"host": HOST, "cell": "PH-1"} and holding and holding["session"] == "the child" else "fail")

        rows = w.sessions()
        for row in rows:
            if child and child in row.get("prompt", ""):
                row["live"], row["state"] = False, "done"
        (w.bin / "sessions.json").write_text(json.dumps(rows))
        released = w.until(lambda: arbiter.holder() is None and noted() == 0, 60)
        free = w.until(lambda: said()[-1].get("holder") is None, 30)
        cell("E2E-PH2 an ended child's hold", "the child ends; its own supervisor releases the phone, forgets the hold, and "
             "the record says free", {"holder": held(), "notes": noted(), "record": said()[-1]},
             "pass" if released and free else "fail")

        before = nonce()
        took_main = use("take", token(), "--cell", "PH-3")
        machine.end(live(), w.platform)
        w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))
        back = w.until(lambda: live() is not None and nonce() not in ("", before), 120)
        voided = w.until(lambda: arbiter.holder() is None, 60)
        after_restart = held()
        again = use("take", token(), "--cell", "PH-3b") if back and w.until(lambda: token() != "", 60) else {}
        cell("E2E-PH3 another supervisor", "the main session's hold ends with its supervisor: once restarted, the phone is free "
             "and the new main session can take it",
             {"before": took_main, "holder_after_restart": after_restart, "take_after": again},
             "pass" if took_main.get("state") == "held" and back and voided and again.get("state") == "held" else "fail")

        # The bridge host's own word, from the device read of its supervisor.
        last = said()[-1] if said() else {}
        reached = last.get("reachable") is True
        why = {"reachable": last.get("reachable"), "why": last.get("why")}
        need = "not run" if reached else "blocked"
        cell("E2E-PH4 an install for three requests", "three closing children ask for one build; one install, read back by "
             "its hash", why, need)
        cell("E2E-PH5 a typed code pairs the phone", "a closing child asks for a pairing code; the main session types it and "
             "the daemon records the device", why, need)
        cell("E2E-PH6 a restart sends no second code", "the main session ends after the request and before its intent; one "
             "code is typed", why, need)
        cell("E2E-PH7 a session of another machine", "a host of another machine takes the phone through ssh to the bridge's "
             "vadgr-phone account", {"why": "one machine, and no vadgr-phone account, in this run"}, "not run")
    finally:
        named = holder(w.home)
        if named is not None:
            machine.end(named, w.platform)
        # The record step's `adb devices` starts a server, which keeps the work folder as its own:
        # one that this run started is stopped first, as it was before the run.
        if phone.result != "pass" and phone.why == "no ADB server answers":
            probes.run_tool(["adb", "kill-server"], 30)
        try:
            left = w.end() + len([p for p in seen if p.alive(w.platform)])
        except OSError as exc:
            left = len([p for p in seen if p.alive(w.platform)])
            cells.append({"id": "cleanup", "expected": "the work folder is removed", "observed": {"error": str(exc)},
                          "result": "fail"})
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                  "platform": w.platform, "supervisors_left": left, "skill_commit": commit, "uncommitted_changes": dirty,
                  "phone_before": {"result": phone.result, "why": phone.why}, "cells": cells}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 else "SOMETHING LEFT", flush=True)
    ran = [c for c in cells if c["result"] in ("pass", "fail")]
    return 0 if len(cells) == 8 and all(c["result"] == "pass" for c in ran) and left == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
