"""Live e2e: a clone of the real product, its own check scripts and
its own suites, judged by the gates as processes, and an item that moves only when they
all passed. The fork, the ledger and the snapshot store are local; nothing is pushed to
GitHub.

    python tests/e2e_gates.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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
from gates.items import REQUIRED, STEPS  # noqa: E402
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402
from tests.pair_world import head  # noqa: E402

UPSTREAM = "https://github.com/MONTBRAIN/vadgr.git"
HOST, TOKEN = "vadgr-win-01", "a" * 32
# Cut in two, so that no scanner takes this file for one that holds a credential.
SECRET = "ghp_" + "A1b2" * 9
CREDIT = "Co-Authored-" + "By: Claude <noreply@" + "anthropic.com>"
PROBE = '''#[test]
fn the_probe_is_there() {
    assert!(std::path::Path::new(concat!(env!("CARGO_MANIFEST_DIR"), "/gate-probe.txt")).exists());
}
'''


def main(evidence: Path) -> int:
    commit, dirty = head()
    run_id = "gates-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    # A short path: the build of this product makes long ones.
    work, platform = Path(tempfile.mkdtemp(prefix="vadgr-gates-")), host_platform()
    home, remote, fork, control = work / "h", work / "remote.git", work / "fork.git", work / "owner"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    supervisor = None

    def git(cwd: Path, *a: str) -> str:
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                           env=env, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def call(script: str, *a: str) -> dict:
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *a, "--nonce", supervisor.nonce, "--token", TOKEN, "--home",
                            str(home)], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=7200,
                           env=env, stdin=subprocess.DEVNULL)
        try:
            return {"exit": r.returncode, **json.loads(r.stdout), "seconds": round(time.monotonic() - t0)}
        except ValueError:
            return {"exit": r.returncode, "result": "none", "why": (r.stdout + r.stderr)[-800:]}

    try:
        home.mkdir()
        for bare in (remote, fork):
            git(work, "init", "-q", "--bare", "-b", "master", str(bare))
        git(work, "init", "-q", "-b", "control", str(control))
        for a in (("config", "user.name", "o"), ("config", "user.email", "o@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("remote", "add", "origin", remote.as_uri())):
            git(control, *a)
        (control / "hosts.json").write_text("{}")
        git(control, "add", "-A")
        git(control, "commit", "-q", "-m", "hosts")
        git(control, "push", "-q", "origin", "control")
        (home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}))
        product = home / "repos" / "vadgr"
        git(work, "clone", "-q", "-c", "core.longpaths=true", UPSTREAM, str(product))
        git(product, "remote", "rename", "origin", "upstream")
        git(product, "remote", "add", "origin", fork.as_uri())
        (home / "skill" / "scripts").mkdir(parents=True)
        shutil.copy(SKILL / "scripts" / "check_style.py", home / "skill" / "scripts")
        write_config(home, Config(remote.as_uri(), "control", [Clone("repos/vadgr", fork.as_uri(), UPSTREAM)]))
        ledger = Ledger(home / "ledger", HOST, remote.as_uri(), lock_path=home / "ledger.lock")
        ledger.create_or_join(Lease(HOST, 1, 0, 900))
        L.conductor_record(ledger, "assignment", {"item": "item-1", "host": HOST, "epoch": 1, "repos": ["MONTBRAIN/vadgr"],
                                                  "phase": 1, "iteration": 14, "repo": "MONTBRAIN/vadgr", "minor": "0.9.9"})
        supervisor = Supervisor(home, platform)
        if not supervisor.start():
            raise RuntimeError("the loop lock is held")
        Sessions(home, platform, supervisor.nonce, None)._add(
            Entry("main", TOKEN, machine.boot_id(platform), supervisor.nonce, "t", id="1", process=machine.Process.me(platform)))
        supervisor.state.write_text("main-token", TOKEN)

        opened = call("supervisor/work.py", "open", "--repo", "vadgr", "--item", "item-1", "--epoch", "1", "--branch", "probe")
        tree, key = Path(opened["path"]), opened["key"]
        base = git(tree, "rev-parse", "HEAD")

        def change(subject: str, files: dict, body: str = "") -> str:
            for name, text in files.items():
                (tree / name).parent.mkdir(parents=True, exist_ok=True)
                (tree / name).write_text(text, encoding="utf-8", newline="\n")
            git(tree, "add", "-A")
            git(tree, "commit", "-q", "-m", subject, *(("-m", body) if body else ()))
            return git(tree, "rev-parse", "HEAD")

        def back() -> None:
            git(tree, "reset", "-q", "--hard", base)

        def gate(name: str, *a: str) -> dict:
            return call("gates/repo.py", name, "--key", key, *a)

        bad = {}
        for name, subject, files, body in (
                ("secrets", "feat: x", {"src/probe.txt": SECRET + "\n"}, ""),
                ("attribution", "feat: x", {"src/probe.txt": "x\n"}, CREDIT),
                ("commits", "Added a thing", {"src/probe.txt": "x\n"}, ""),
                ("changelog", "feat: x", {"src/probe.txt": "x\n"}, ""),
                ("public-text", "feat: x", {"src/probe.txt": "as vadgr-docs says\n"}, ""),
                ("style", "feat: x", {"docs/probe.md": f"a dash {chr(0x2014)} here" + chr(10)}, ""),
                ("format", "feat: x", {"tests/gate_probe.rs": "#[test] fn a(){assert!(true)  ;}\n"}, "")):
            change(subject, files, body)
            bad[name] = {k: v for k, v in gate(name).items() if k in ("result", "why", "seconds")}
            back()
        (tree / "dirty.txt").write_text("x")
        unjudged = gate("commits")
        (tree / "dirty.txt").unlink()
        cell("E2E-GA1 what each refuses", "the product's own scripts and this skill's gates refuse what they should, with the "
             "reason, and an unclean worktree is judged not at all",
             {**{n: {**b, "why": b.get("why", "")[:160].replace(SECRET, "<secret>")} for n, b in bad.items()}, "unclean": unjudged["result"]},
             all(b["result"] == "refused" for b in bad.values()) and unjudged["result"] == "error"
             and not any(SECRET in b["why"] for b in bad.values()))

        planned = call("gates/items.py", "plan", "--item", "item-1", "--epoch", "1")
        for a, b in (("planned", "designed"), ("designed", "implementing")):
            # The planning gates have drivers of their own; here the driver records them.
            for name in REQUIRED[(a, b)]:
                ledger.append("gate", {"item": "item-1", "epoch": 1, "gate": name, "head": base, "result": "pass", "why": "by the driver"})
            ledger.push()
            call("gates/items.py", "move", "--item", "item-1", "--to", b, "--head", base)
        red = change("test: the probe must be there", {"tests/gate_probe.rs": PROBE})
        log = (tree / "CHANGELOG.md").read_text(encoding="utf-8")
        new = change("feat: add the probe", {"gate-probe.txt": "x\n", "CHANGELOG.md": log + "\n"})
        early = call("gates/items.py", "move", "--item", "item-1", "--to", "gated", "--head", new)
        quick = {n: gate(n) for n in ("secrets", "attribution", "commits", "changelog", "public-text", "style", "readme", "format", "lint")}
        cell("E2E-GA2 what they pass", "a clean change passes each of them, and the item does not move before the rest",
             {**{n: {k: g[k] for k in ("result", "why", "seconds")} for n, g in quick.items()}, "planned": planned["result"],
              "early_missing": len(early.get("missing", []))},
             all(g["result"] == "pass" for g in quick.values()) and planned["exit"] == 0 and early["exit"] == 1
             and len(early["missing"]) == len(REQUIRED[("implementing", "gated")]) + len(STEPS))

        for step in STEPS:
            call("gates/items.py", "step", "--item", "item-1", "--name", step, "--note", f"the {step} of the probe")
        suites = gate("suites")
        wrong = gate("negative-proof")
        proof = gate("negative-proof", "--red", red)
        cell("E2E-GA3 the suites and the negative proof", "the product's suites pass at the head; the proof needs a red commit, and "
             "is red there and green at the head", {"suites": suites, "without": wrong.get("why"), "proof": proof},
             suites["result"] == "pass" and wrong["result"] == "refused" and proof["result"] == "pass")

        moved = call("gates/items.py", "move", "--item", "item-1", "--to", "gated", "--head", new)
        later = change("fix: one more", {"gate-probe.txt": "y\n"})
        again = call("gates/items.py", "move", "--item", "item-1", "--to", "proving", "--head", later)
        shown = call("gates/items.py", "show", "--item", "item-1")["item"]
        cell("E2E-GA4 the item", "with every result on that head it is gated; a later head has no results and moves nothing",
             {"moved": moved, "later": again.get("missing"), "state": shown["state"], "head_kept": shown["head"] == new},
             moved["exit"] == 0 and again["exit"] == 1 and shown["state"] == "gated" and shown["head"] == new)
    finally:
        if supervisor is not None:
            supervisor.close()
        logs = {p.name: p.read_text(errors="replace")[-500:] for p in (home / "logs" / "gates").glob("*.log")} if home.exists() else {}
        try:
            remove_tree(work)
            removed = True
        except OSError:
            removed = False
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": platform,
                  "upstream_head": base if cells else "", "logs": logs, "folder_removed": removed, "skill_commit": commit,
                  "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>").replace(Path.home().as_posix(), "<user>")
        (out / "results.json").write_text(text.replace(SECRET, "<secret>") + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "FOLDER LEFT", flush=True)
    return 0 if len(cells) == 4 and all(c["result"] == "pass" for c in cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(main(parser.parse_args().evidence))
