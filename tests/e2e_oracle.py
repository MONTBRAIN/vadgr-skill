"""Live e2e of the oracle and the brake: the real product repositories and the
documents, read-only. Every signal the oracle finds is checked against git and the owner's own
`gh`, the brake is recomputed here by hand from the defects, the conductor's chore records a
real reading once, and a record of the answers a reading used is replayed in a child Python that can
start no process and open no connection. Nothing is written on GitHub; the clones and the record are
in a folder the driver removes, and the evidence keeps only the record's hash and its row counts.

    python tests/e2e_oracle.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import Api  # noqa: E402
from gates.mode import plan_at_tip  # noqa: E402
from ledger.lease import newest  # noqa: E402
from ledger.records import Record  # noqa: E402
from oracle import signals as S  # noqa: E402
from oracle.brake import brake, shown  # noqa: E402
from oracle.defects import defects  # noqa: E402
from oracle.paths import source  # noqa: E402
from oracle.plans import iterations  # noqa: E402
from oracle.read import Inputs, compute  # noqa: E402
from supervisor.oracle_reading import HostAnswers, Oracle, fetched, read  # noqa: E402
from tests.oracle_record import Recording  # noqa: E402
from tests.pair_world import head  # noqa: E402

DOCS = "MONTBRAIN/vadgr-docs"
PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile"]
HISTORY = "2026-08-01T00:00:00Z"
FREEZE, SOAK = 2, 7 * 86400
FAILED = ("failure", "timed_out", "startup_failure")


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "oracle-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work = Path(tempfile.mkdtemp(prefix="vadgr-oracle-"))
    home = work / "h"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    removed = False

    def tool(cwd: Path, *a: str, ok: bool = False) -> subprocess.CompletedProcess:
        r = subprocess.run(a, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800, env=env,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0 and not ok:
            raise RuntimeError(f"{a}: {r.stderr}")      # a failed read is no answer
        return r

    def git(cwd: Path, *a: str, ok: bool = False) -> str:
        return tool(cwd, "git", *a, ok=ok).stdout.strip()

    def gh(*a: str) -> str:
        return tool(work, "gh", "api", *a).stdout.strip()

    def ancestor(clone: Path, older: str, newer: str) -> bool:
        return tool(clone, "git", "merge-base", "--is-ancestor", older, newer, ok=True).returncode == 0

    def collect(answers, order, log) -> tuple[list, dict]:
        """Every signal of the git and GitHub side, as read() finds them, with what each check needs."""
        found, context = [], {}
        for full in PRODUCTS:
            repo = fetched(home, answers, full)
            line = S.Line(repo, answers)
            times, pulls = S.Times(answers, repo, line), S.Pulls(answers, repo)
            minors = S.minors_of(repo, line, order, pulls)
            mine = S.reverts(repo, line, times, pulls) + S.patches(repo, line, times, S.logged_of(log, repo.name), S.planned_of(order, repo.name))
            mine += S.quiet(repo, line, times, minors, pulls)
            if line.has(".github/workflows/candidate.yml"):
                mine += S.failed(repo, line, S.runs(answers, full, workflow="candidate.yml"), answers)
            for s in mine:
                context[s.source] = (full, repo, answers.clone(repo.name), line, {m.version: m for m in minors})
            found += mine
        return found, context

    def check(s, context, order, log) -> dict:
        """One signal against gh and git directly."""
        full, repo, clone, line, minors = context[s.source]
        if s.kind == "revert":
            c = s.source[len("revert:"):]
            rs = sorted(s.commits - {c})
            brought = git(clone, "log", "--format=%B", f"{c}^1..{c}") if len(line.parents[c]) > 1 else git(clone, "log", "-1", "--format=%B", c)
            pr = json.loads(gh(f"repos/{full}/commits/{c}/pulls"))
            merged = sorted(p["merged_at"] for p in pr if p.get("merged_at") and p["base"]["ref"] == repo.base)
            named = all(r[:7] in brought or any(r[:7] in gh(f"repos/{full}/pulls/{p['number']}/commits") for p in pr) or
                        any(f"#{q['number']}" in (p.get("body") or "") for p in pr for q in json.loads(gh(f"repos/{full}/commits/{r}/pulls"))) for r in rs)
            before = all(ancestor(clone, r, f"{c}^1") for r in rs)
            timed = (merged[0] if merged else None) in (s.at, None)
            return {"signal": s.source, "named": named, "reverted_before": before, "time": s.at, "gh_merged_at": merged[:1], "ok": named and before and timed}
        if s.kind == "patch":
            tag = s.source[len("patch:"):]
            rows = [r for r in log.splitlines() if r.startswith("|") and f"`{s.minor}`" in r.split("|")[1] and repo.name in r.split("|")[2]]
            planned = any(s.minor in str(it.versions.get(repo.name, ())) for it in order)
            found_by = rows[0].split("|")[4].replace("`", "").strip().lower() if rows else None
            rule = (found_by is not None and not found_by.startswith("planned")) or not planned
            rel = gh(f"repos/{full}/releases/tags/{tag}", "--jq", ".published_at") if tool(work, "gh", "api", f"repos/{full}/releases/tags/{tag}", ok=True).returncode == 0 else None
            return {"signal": s.source, "patch_row": found_by, "planned": planned, "release_published_at": rel, "time": s.at,
                    "ok": rule and (s.at is None or rel is None or s.at <= rel)}
        if s.kind == "quiet-fix":
            (c,) = s.commits
            m = minors[s.minor]
            pull = json.loads(gh(f"repos/{full}/pulls/{m.number}"))
            first_parent = git(clone, "rev-list", "--first-parent", f"{m.merge}..{repo.head}").split()
            files = set(gh(f"repos/{full}/pulls/{m.number}/files", "--paginate", "--jq", ".[].filename").split("\n"))
            changed = set(git(clone, "diff", "--name-only", "--no-renames", f"{c}^1", c).split("\n"))
            after = c in first_parent
            before = ancestor(clone, c, f"{repo.tags}{m.tag}") if m.tag else True
            touched = sorted(f for f in files & changed if source(f))
            return {"signal": s.source, "pull": m.number, "merge": m.merge, "gh_merge_commit": pull.get("merge_commit_sha"),
                    "after_merge_on_line": after, "before_tag": before, "tag": m.tag, "source_touched": touched[:5],
                    "ok": pull.get("merge_commit_sha") == m.merge and pull.get("merged_at") is not None and after and before and bool(touched)}
        if s.kind == "failed-gate":
            (c,) = s.commits
            run_id_ = s.source[len("failed-gate:"):]
            run = json.loads(gh(f"repos/{full}/actions/runs/{run_id_}"))
            first = json.loads(gh(f"repos/{full}/actions/runs/{run_id_}/attempts/1"))
            return {"signal": s.source, "path": run.get("path"), "head_sha": run.get("head_sha"), "first_attempt": first.get("conclusion"),
                    "created_at": first.get("created_at"), "time": s.at,
                    "ok": run.get("path") == ".github/workflows/candidate.yml" and run.get("head_sha") == c
                    and first.get("conclusion") in FAILED and first.get("created_at") == s.at}
        return {"signal": s.source, "time": s.at, "ok": False}

    try:
        (home / "repos").mkdir(parents=True)
        for full in [DOCS, *PRODUCTS]:
            # The oracle reads refs only; a checkout of the documents has paths too long for Windows.
            tool(home / "repos", "gh", "repo", "clone", full, full.rpartition("/")[2], "--", "-q", "--no-checkout")
        settings = {"docs": DOCS, "products": PRODUCTS}
        api = Api(run_tool)
        answers = HostAnswers(home, api)       # one for the driver, as the chore holds one for its process
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        docs = home / "repos" / "vadgr-docs"

        # -- OR1: from the start ------------------------------------------------------------
        reading = read(home, settings, answers, [], now)
        order = iterations(plan_at_tip(home, DOCS))
        log = git(docs, "show", "refs/vadgr-work/plans:general/PATCHES.md")
        checks: list[dict] = []
        if reading.defects or reading.untimed:
            found, context = collect(answers, order, log)
            checks = [check(s, context, order, log) for s in found]
            checks.append({"signal": "the same defects", "ok": sorted(d.key for d in defects(
                [s if s.at else S.Signal(s.kind, s.repo, s.minor, now, s.commits, s.weight, s.source) for s in found]))
                == sorted(d.key for d in reading.defects)})
        merged_since = {}
        for full in PRODUCTS:
            base = gh(f"repos/{full}", "--jq", ".default_branch")
            rows = gh(f"repos/{full}/pulls?state=closed&base={base}&per_page=100", "--jq",
                      f'[.[] | select(.merged_at != null and .merged_at >= "{S.START}")] | length')
            merged_since[full] = int(rows)
        released_since = {}
        for full in PRODUCTS:
            rows = gh(f"repos/{full}/releases?per_page=100", "--jq", f'[.[] | select(.published_at != null and .published_at >= "{S.START}")] | length')
            released_since[full] = int(rows)
        quiet_world = all(n == 0 for n in merged_since.values()) and all(n == 0 for n in released_since.values())
        cell("E2E-OR1 a reading from the start",
             "a reading of the three products and the documents completes with no error; while gh lists no merge and no release "
             "since the start, the reading has no defect, and any signal it does find is checked the way OR2 checks one",
             {"start": S.START, "defects": [d.__dict__ for d in reading.defects], "untimed": list(reading.untimed),
              "checks": checks, "merged_since_by_gh": merged_since, "released_since_by_gh": released_since},
             all(c["ok"] for c in checks) and ((not quiet_world) or (reading.defects == () and reading.untimed == ())))

        # -- OR2: the history since HISTORY -----------------------------------------------
        S.START = HISTORY
        found, context = collect(answers, order, log)
        checks = [check(s, context, order, log) for s in found]
        timed = [s if s.at else S.Signal(s.kind, s.repo, s.minor, now, s.commits, s.weight, s.source) for s in found]
        history = defects(timed)
        by_hand = _brake_by_hand(history, now)
        computed = brake(history, now, FREEZE, SOAK)
        # The brake as it stood at each defect of the real history, so the state on is compared too.
        moments = [{"at": d.at, "brake": brake(history, d.at, FREEZE, SOAK).__dict__, "by_hand": _brake_by_hand(history, d.at)}
                   for d in history]
        cell("E2E-OR2 the real history since 2026-08-01",
             "each signal found in the real history is confirmed with git and gh: a revert's target reached the default branch "
             "first, at its pull request's merged_at; a patch tag counts by the patch log and the plan; a quiet fix comes "
             "after its minor merged on the first-parent line and before its tag, and changes a source file "
             "its pull request touched; a failed gate is that commit's candidate run that failed on its first attempt; and "
             "the brake from the defects matches a second, hand-written brake, today and at every defect",
             {"start": HISTORY, "signals": [{"kind": s.kind, "repo": s.repo, "minor": s.minor, "at": s.at, "source": s.source} for s in found],
              "checks": checks, "defects": [d.__dict__ for d in history], "brake": computed.__dict__, "brake_by_hand": by_hand,
              "moments": moments},
             all(c["ok"] for c in checks) and by_hand == computed.__dict__ and all(m["brake"] == m["by_hand"] for m in moments))

        # -- OR4: a record of the answers, replayed with nothing else -------------------------
        recording = Recording(answers)
        products = tuple(answers.repos[full.rpartition("/")[2]] for full in PRODUCTS)
        inputs = Inputs(products, git(docs, "show", "refs/vadgr-work/plans:PLANS.md"), log, now, None)
        direct = compute(recording, inputs)
        text = recording.record(inputs)
        doc = json.loads(text)
        kept = work / "or4"
        kept.mkdir()
        (kept / "record.json").write_bytes(text)
        (kept / "replay.py").write_text(_REPLAY, encoding="utf-8")
        child_env = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {}
        child = subprocess.run([sys.executable, "-I", "-B", str(kept / "replay.py"), str(SKILL), str(kept / "record.json"), S.START],
                               cwd=kept, env=child_env, capture_output=True, text=True, encoding="utf-8", timeout=1800,
                               stdin=subprocess.DEVNULL)
        replayed = json.loads(child.stdout) if child.returncode == 0 else {"error": child.stderr[-2000:]}
        mine = {"defects": [[d.key, d.weight, d.at] for d in direct.defects], "untimed": [list(u) for u in direct.untimed]}
        clones = [os.path.normcase(str(answers.clone(n))) for n in [r.name for r in products] + ["vadgr-docs"]]
        child_cwd = os.path.normcase(str(replayed.get("cwd", "")))
        outside = bool(child_cwd) and not any(child_cwd == c or child_cwd.startswith(c + os.sep) for c in clones)
        cell("E2E-OR4 a record of the answers, replayed with nothing else",
             "from the start of OR2, a reading through a record of the host's answers, with no regression, finds at least one "
             "defect; a child Python whose environment holds only SYSTEMROOT on Windows and nothing elsewhere, whose folder is "
             "outside the clones, and whose audit hook, installed first, refuses every process and connection, replays the "
             "record alone, loads no module of gates/, ledger/, commands/ or supervisor/, and gives the same defects, keys, "
             "weights, times and untimed tags",
             {"start": S.START, "record_sha256": hashlib.sha256(text).hexdigest(), "rows": {"git": len(doc["git"]), "get": len(doc["get"])},
              "defects": len(direct.defects), "child_exit": child.returncode, "child_env": sorted(child_env),
              "child_cwd_outside_clones": outside,
              "child": {k: v for k, v in replayed.items() if k not in ("reading", "cwd")},
              "equal": replayed.get("reading") == mine},
             child.returncode == 0 and len(direct.defects) >= 1 and replayed.get("reading") == mine and outside
             and replayed.get("hook_refuses") == {"subprocess.Popen": True, "socket.connect": True}
             and replayed.get("environment") == sorted(child_env) and replayed.get("host_modules") == [])
        S.START = "2026-12-05T00:00:00Z"

        # -- OR3: the chore -----------------------------------------------------------------
        written, raised, records, flights = [], [], [], []

        def record(kind, body):
            written.append(kind)
            records.append(Record(f"r{len(records)}", "e2e", kind, now, {**body, "lease": [1, len(records)]}))

        def run(work_):
            flights.append(pool.submit(work_))
            return flights[-1]

        def settled() -> str | None:
            """A step that starts a reading on the worker thread, then the step that records it."""
            said = chore.step()
            if flights and not flights[-1].done():
                flights[-1].exception()          # waits; a failure is the step's to report
                said = chore.step()
            return said

        clock = [0.0]
        with ThreadPoolExecutor(max_workers=1) as pool:
            chore = Oracle(record=record, records=lambda: list(records),
                           reading=lambda first_seen: read(home, settings, answers, list(records), now, first_seen),
                           constants=lambda: {"oracle_events_freeze": FREEZE, "evidence_soak_attended_s": SOAK}, holds=lambda: True,
                           raise_it=lambda condition, why: raised.append(condition), monotonic=lambda: clock[0], now=lambda: now,
                           run=run)
            first = settled()
            after_first = list(written)
            clock[0] += 3600
            second = settled()
        line = shown(newest(records))
        expected_line = shown(brake(list(reading.defects), now, FREEZE, SOAK))
        cell("E2E-OR3 the chore records a real reading once",
             "the conductor's chore runs two real readings on a worker thread, writes one defect record per defect and one brake "
             "record on the first, writes nothing more on the second, and status prints the brake that reading gives",
             {"readings": len(flights), "first": first, "written_first": after_first, "second": second,
              "written_after_second": list(written), "raised": raised, "status_line": line, "expected_line": expected_line},
             len(flights) == 2 and first is None and second is None and after_first.count("brake") == 1 and written == after_first
             and line == expected_line)
    finally:
        remove_tree(work)
        removed = not work.exists()
    results = {"run": run_id, "skill_head": commit, "dirty": dirty, "cells": cells, "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if cells and all(c["result"] == "pass" for c in cells) and removed else 1


# The child of OR4. Its audit hook comes before every import, so nothing it loads can start a process
# or open a connection; it proves the hook refuses both, then replays the record it is given.
_REPLAY = '''import sys

REFUSED = {"subprocess.Popen", "_winapi.CreateProcess", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
           "os.forkpty", "os.startfile", "socket.connect"}


class Refused(Exception):
    """An event the hook refuses; no caller of the standard library catches it as its own error."""


def hook(event, args):
    if event in REFUSED:
        raise Refused(event)


sys.addaudithook(hook)
sys.path.insert(0, sys.argv[1])
import json
import os
import socket
import subprocess

refuses = {}
try:
    subprocess.Popen([sys.executable, "-c", "pass"])
    refuses["subprocess.Popen"] = False
except Refused:
    refuses["subprocess.Popen"] = True
try:
    socket.create_connection(("127.0.0.1", 9), timeout=1)
    refuses["socket.connect"] = False
except Refused:
    refuses["socket.connect"] = True
except OSError:
    refuses["socket.connect"] = False

from oracle import signals as S
from oracle.read import compute
from tests.oracle_record import Replay

S.START = sys.argv[3]
with open(sys.argv[2], "rb") as fh:
    answers, inputs = Replay(fh.read())
reading = compute(answers, inputs)
host = sorted({name.split(".")[0] for name in sys.modules} & {"gates", "ledger", "commands", "supervisor"})
print(json.dumps({"hook_refuses": refuses, "environment": sorted(os.environ), "cwd": os.getcwd(), "host_modules": host,
                  "reading": {"defects": [[d.key, d.weight, d.at] for d in reading.defects],
                              "untimed": [list(u) for u in reading.untimed]}}))
'''


def _brake_by_hand(found, now: str) -> dict:
    """The brake again, stated without walking it: at a time T it is on when some defect at or
    before T tripped it (two weights within seven days up to it), every gap from that defect to the
    last one at or before T is at most seven days, and T is at most seven days after that last one."""
    def t(s):
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    soak = timedelta(seconds=SOAK)
    up_to = sorted((replace(d, at=at, times=()) for d in found for at in d.times if at <= now), key=lambda d: (d.at, d.key))
    off = {"state": "off", "tripped_at": None, "lifts_after": None, "minors": ()}
    if not up_to or t(now) - t(up_to[-1].at) > soak:
        return off

    def window(i: int) -> list:
        near = [e for e in up_to[:i + 1] if t(up_to[i].at) - t(e.at) <= soak]
        return list({(e.repo, e.key): e for e in near}.values())          # a defect counts once, at any of its signals

    def trips(i: int) -> bool:
        return sum(e.weight for e in window(i)) >= FREEZE

    def unbroken(i: int) -> bool:
        return all(t(b.at) - t(a.at) <= soak for a, b in zip(up_to[i:], up_to[i + 1:]))

    start = next((i for i in range(len(up_to)) if trips(i) and unbroken(i)), None)
    if start is None:
        return off
    minors = {(e.repo, m) for i in range(start, len(up_to)) if trips(i) for e in window(i) for m in e.minors if m}
    return {"state": "on", "tripped_at": up_to[start].at, "lifts_after": (t(up_to[-1].at) + soak).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "minors": tuple(f"{r} {v}" for r, v in sorted(minors, key=lambda rv: (rv[0], tuple(int(x) for x in rv[1].split(".")))))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    sys.exit(main(parser.parse_args().evidence))
