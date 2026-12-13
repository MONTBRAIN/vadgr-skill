"""Live e2e: three hosts as real processes over one local ledger and one local repository of this skill.
A merged commit goes to one host and then to the others; one whose sessions never tick comes back and is
taken by nobody; a pinned host stays; and when every session is broken, a fix recovers all three.

The agent tool is a stand-in whose sessions run the real calls of a tick, from the skill clone of their
host. Whoever calls a tool ends all that the call started, so this driver starts each session, as the
service of the real tool does. It also fires the launcher of each host, as the revival unit does. The dates are GitHub's.

    python tests/e2e_canary.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.view import LedgerView  # noqa: E402
from effects.hook import settings  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from revival.units import copy_app  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.config import Clone, Config, write_config  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.pairs import PairStore, SkillClone  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.pair_world import HOST, SKILL, World, head  # noqa: E402

LINUX, MAC = "vadgr-linux-01", "vadgr-macos-01"
# A commit with BAD has sessions that end before a tick. One with SICK has them from the moment the world is sick.
STAND_IN = '''
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
book, args = os.path.join(here, "sessions.json"), sys.argv[1:]
ended = lambda sid: os.path.join(here, "ended-" + sid)
rows = json.load(open(book)) if os.path.exists(book) else []
if args[:1] == ["session"]:
    sid, nonce, token = args[1], args[2], args[3]
    home = os.path.dirname(os.getcwd())
    skill = os.path.join(home, "skill")
    def tick(what):
        r = subprocess.run([sys.executable, "-B", os.path.join(skill, "supervisor", "tick.py"), what, "--nonce", nonce, "--token", token,
                            "--home", home], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return json.loads(r.stdout)["state"]
    broken = lambda: os.path.exists(os.path.join(skill, "BAD")) or (
        os.path.exists(os.path.join(skill, "SICK")) and os.path.exists(os.path.join(here, "..", "sick")))
    try:
        while not broken() and not os.path.exists(os.path.join(here, "stop-" + sid)):
            said = tick("begin")
            if said == "go":
                said = tick("finish")
            if said != "wait":
                break
            time.sleep(1)
    finally:
        open(ended(sid), "w").close()
elif args[:2] == ["agents", "--json"]:
    print(json.dumps([r for r in rows if "--all" in args or not os.path.exists(ended(r["id"]))]))
elif args[:1] == ["--bg"]:
    sid = f"{len(rows) + 0xa0b0c0d0:08x}"
    rows.append({"id": sid, "cwd": os.getcwd(), "kind": "background", "sessionId": "u" + sid, "state": "working",
                 "prompt": args[-1]})
    json.dump(rows, open(book + ".part", "w"))
    for _ in range(100):
        try:
            os.replace(book + ".part", book)
            break
        except PermissionError:              # a listing has it open
            time.sleep(0.05)
    print("backgrounded - " + sid)
elif args[:1] == ["stop"]:
    open(os.path.join(here, "stop-" + args[1]), "w").close()
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True}))
'''
_CADENCE_S = 8


class Host:
    """One host of the fleet: a home, a skill clone, an agent tool of its own, and a launcher that fires."""

    def __init__(self, w: World, host_id: str, n: int):
        self.w, self.id, self.home, self.bin = w, host_id, w.work / f"home{n}", w.work / f"bin{n}"
        self.seen, self.stop = [], threading.Event()
        for folder in (self.home / "agent" / ".claude", self.bin):
            folder.mkdir(parents=True)
        (self.bin / "stand_in.py").write_text(STAND_IN, encoding="utf-8", newline="\n")
        if w.platform == "windows":
            (self.bin / "claude.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n')
        else:
            (self.bin / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/stand_in.py" "$@"\n')
            (self.bin / "claude").chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        w.git(w.work, "clone", "-q", w.docs.as_uri(), str(self.home / "skill"))
        self.store = PairStore(self.home, SkillClone(self.home / "skill"))
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": host_id}))
        (self.home / "enabled").write_text("{}")
        (self.home / "agent" / ".claude" / "settings.json").write_text(json.dumps(settings(sys.executable, self.home / "skill", self.home)))
        write_config(self.home, Config(w.remote.as_uri(), "control", [Clone("skill", w.docs.as_uri(), None)], store_url=w.storage.as_uri()))
        ledger = Ledger(self.home / "ledger", host_id, w.remote.as_uri(), lock_path=self.home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        ledger.append("setup", {"state": "admitted", "reason": ""})
        ledger.push()
        why = self.store.build(w.one)
        self.store.install(w.one)
        why = why or copy_app(self.store.folder(w.one), self.home)
        if why is not None:
            raise RuntimeError(why)
        self.threads = [threading.Thread(target=one, daemon=True) for one in (self._fire, self._serve)]

    def _fire(self) -> None:
        while not self.stop.is_set():
            subprocess.run([sys.executable, "-B", str(self.home / "revival" / "app" / "revival" / "launcher.py"), "--home", str(self.home)],
                           cwd=self.w.work, env=self.env, capture_output=True, stdin=subprocess.DEVNULL, timeout=300)
            self.stop.wait(_CADENCE_S)

    def rows(self) -> list[dict]:
        try:
            return json.loads((self.bin / "sessions.json").read_text())
        except (OSError, ValueError):
            return []

    def _serve(self) -> None:
        begun: list[subprocess.Popen] = []
        more = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        while not self.stop.is_set():
            for row in self.rows()[len(begun):]:
                begun.append(subprocess.Popen([sys.executable, "-B", str(self.bin / "stand_in.py"), "session", row["id"], *row["prompt"].split()[-2:]],
                                              cwd=row["cwd"], env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                              stderr=(self.bin / "session.log").open("ab"), **more))
            self.stop.wait(0.2)
        for row, child in zip(self.rows(), begun):
            (self.bin / f"stop-{row['id']}").touch()
        for child in begun:
            child.wait(120)

    def look(self) -> None:
        named = holder(self.home)
        if named is not None and named not in self.seen:
            self.seen.append(named)

    def runs(self, commit: str) -> bool:
        a, named = State(self.home).read("alive") or {}, holder(self.home)
        return a.get("copy") == commit and a.get("phase") == "running" and named is not None and named.alive(self.w.platform)

    def copy(self) -> str:
        return ((State(self.home).read("alive") or {}).get("copy") or "")[:8]

    def state(self) -> dict:
        p, a = self.store.read(), State(self.home).read("alive") or {}
        return {"copy": self.copy(), "phase": a.get("phase"), "reason": a.get("reason"), "installed": (p.installed or "")[:8],
                "refused": (p.refused or "")[:8], "flag": (State(self.home).folder.parent / "revival" / "canary").exists()}

    def end(self) -> int:
        self.look()
        for process in self.seen:
            machine.end(process, self.w.platform)
        return sum(p.alive(self.w.platform) for p in self.seen)


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "canary-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    w = World("vadgr-canary-", supervisor_cycle_s=1, heartbeat_period_s=5, stale_limit_s=120, lease_renewal_interval_s=10,
              holder_safety_window_s=40, observer_takeover_window_s=60, lease_duration_s=60, tick_interval_idle_s=1, backoff_initial_s=1,
              backoff_max_s=2, supervisor_hang_limit_s=240, canary_ticks=3)
    hosts, left = [], -1
    try:
        hosts = [Host(w, host_id, n) for n, host_id in enumerate((HOST, LINUX, MAC), 1)]
        win, linux, mac = hosts
        w.git(w.work, "clone", "-q", "--branch", "ledger", w.remote.as_uri(), str(w.work / "view"))
        view = LedgerView(w.work / "view")

        def rows(kind: str) -> list[dict]:
            view.refresh()
            return [{"by": r.host, **{k: v for k, v in r.body.items() if k != "lease"}} for r in view.all_records() if r.kind == kind]

        def canary(c: str) -> list[tuple[str, str]]:
            return [(b["by"], b["result"]) for b in rows("canary") if b["commit"] == c]

        def bound(c: str) -> list[str]:
            return [b["host"] for b in rows("judgement") if b["what"] == "canary" and b["commit"] == c]

        def tested(c: str) -> list[tuple[str, str]]:
            return sorted((b["by"], b["result"]) for b in rows("self-test") if b["commit"] == c)

        def told(name: str) -> list[str]:
            return [b["by"] for b in rows("escalation") if b["condition"] == name]

        def until(test, limit_s: float) -> bool:
            deadline = time.monotonic() + limit_s
            while time.monotonic() < deadline:
                for host in hosts:
                    host.look()
                if test():
                    return True
                time.sleep(1)
            return False

        def on(c: str, *which: Host) -> bool:
            return all(host.runs(c) for host in which)

        def states() -> dict:
            return {host.id: host.state() for host in hosts}

        def pin(host: str | None, c: str | None) -> None:
            w.owner_writes("skill-pin", json.dumps({"schema": 1, "every": None, "hosts": {host: c} if host else {}}))

        for host in hosts:
            for thread in host.threads:
                thread.start()
        up = until(lambda: on(w.one, *hosts), 300)
        # The first commit is bound like any other: the canary already runs it.
        first = until(lambda: canary(w.one) == [(LINUX, "passed")] and len(tested(w.one)) == 3, 600)
        cell("E2E-CN1 the commit that they run", "three hosts run one commit, each tested it once on its machine, and the one that the conductor "
             "chose says that it passed", {"up": up, "bound": bound(w.one), "canary": canary(w.one), "self-test": tested(w.one), **states()},
             up and first and bound(w.one) == [LINUX] and tested(w.one) == [(LINUX, "pass"), (MAC, "pass"), (HOST, "pass")])

        two = w.commit("two", lambda skill: None)
        counts = until(lambda: on(two, linux) and linux.state()["flag"], 400)
        while_it_counts = [win.copy(), mac.copy(), canary(two)]
        good = until(lambda: canary(two) == [(LINUX, "passed")], 400)
        followed = until(lambda: on(two, *hosts) and len(tested(two)) == 3, 400)
        cell("E2E-CN2 a good commit", "one host takes it and counts its ticks while the others stay; it says that it passed, and then the others "
             "take it", {"counts": counts, "while_it_counts": while_it_counts, "bound": bound(two), "canary": canary(two),
                         "self-test": tested(two), **states()},
             counts and while_it_counts == [w.one[:8], w.one[:8], []] and good and followed and bound(two) == [LINUX]
             and tested(two) == [(LINUX, "pass"), (MAC, "pass"), (HOST, "pass")])

        pin(MAC, two)
        bad = w.commit("bad", lambda skill: (skill / "BAD").write_text("its sessions never tick\n"))
        marked = until(lambda: canary(bad) == [(LINUX, "bad")] and on(two, linux), 600)
        time.sleep(30)
        cell("E2E-CN3 one that starts no session", "its host comes back to the commit before, refuses it, marks it bad and tells the owner once; "
             "no other host takes it", {"bound": bound(bad), "canary": canary(bad), "told": told("canary-bad"), **states()},
             marked and bound(bad) == [LINUX] and told("canary-bad") == [LINUX] and on(two, *hosts)
             and linux.store.read().refused == bad and canary(bad) == [(LINUX, "bad")] and not linux.state()["flag"])

        three = w.commit("three", lambda skill: ((skill / "BAD").unlink(), (skill / "SICK").write_text("sick with the world\n")))
        moved = until(lambda: on(three, win, linux), 900)
        time.sleep(20)
        stayed = mac.copy()
        cell("E2E-CN4 the next one, and a pinned host", "the next merge is tried anew and passes; the pinned host stays on its commit",
             {"bound": bound(three), "canary": canary(three), "pinned": stayed, **states()},
             moved and len(bound(three)) == 1 and canary(three) == [(bound(three)[0], "passed")] and stayed == two[:8])

        pin(None, None)
        all_three = until(lambda: on(three, *hosts), 400)
        (w.work / "sick").touch()
        silent = until(lambda: not any((State(h.home).read("lease") or {}).get("holds") for h in hosts), 300)
        four = w.commit("four", lambda skill: (skill / "SICK").unlink())
        taken = until(lambda: (LINUX, "taken") in canary(four), 600)
        fixed = until(lambda: on(four, *hosts), 900)
        cell("E2E-CN5 every session is broken", "no session lives, so no host conducts; the first host takes the next merge by itself, says that it "
             "passed, and the others follow with no word of the owner",
             {"all_on_the_sick_one": all_three, "silent": silent, "bound": bound(four), "canary": canary(four), "installed": states()},
             all_three and silent and taken and fixed and canary(four)[:2] == [(LINUX, "taken"), (LINUX, "passed")] and bound(four) == [])
    finally:
        for host in hosts:
            host.stop.set()
        for host in hosts:
            for thread in host.threads:
                thread.join(150) if thread.ident else None
        left = sum(host.end() for host in hosts)
        logs = {f"{h.id}/{p.name}": p.read_text(errors="replace")[-800:] for h in hosts for p in (*(h.home / "logs").glob("*.log*"), *h.bin.glob("*.log"))}
        left += w.end()
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": w.platform,
                  "supervisors_left": left, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells, "logs": logs}
        (out / "results.json").write_text(w.hidden(result), encoding="utf-8", newline=chr(10))
        print(run_id, "clean" if left == 0 else "SOMETHING LEFT", flush=True)
    return 0 if len(cells) == 5 and all(c["result"] == "pass" for c in cells) and left == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
