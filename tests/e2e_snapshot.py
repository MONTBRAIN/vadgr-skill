"""Live e2e: while a process writes into a real worktree of a public product, it is
snapshotted to test refs, from the Windows host and
the WSL host, and restored elsewhere, file by file. Every test ref and the
temporary ledger branch are deleted.

The snapshot store does not exist yet, so this repository stands in for it.

    python tests/e2e_snapshot.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor.snapshot import Snapshots, Worktree, newest, stored_refs  # noqa: E402

DISTRO = "Ubuntu-24.04"
URL = "https://github.com/MONTBRAIN/vadgr-docs.git"
PRODUCT = "https://github.com/MONTBRAIN/vadgr-computer-use.git"


# A clone of the product took 399 s on a slow link on 2026-12-03, and a worker clones it
# twice: the limit is for a hang, never for a slow network.
_CALL_S = 1800

def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_CALL_S,
                          stdin=subprocess.DEVNULL, env=env, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def files_of(path: Path) -> dict[str, str]:
    listed = call(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=path, check=True).stdout
    out = {}
    for name in set(listed.split("\0")) - {""}:
        p = path / name
        if p.is_file():
            out[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def worker(home: Path, branch: str, host: str) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    tree = home / "wt"
    call(["git", "-c", "core.autocrlf=false", "clone", "-q", PRODUCT, str(tree)], check=True)
    call(["git", "config", "core.autocrlf", "false"], cwd=tree, check=True)
    call(["git", "checkout", "-q", "-b", "feat/e2e"], cwd=tree, check=True)
    wt = Worktree(tree, "vadgr-computer-use", "e2e", "feat/e2e", 1)
    ledger = Ledger(home / "ledger", host, URL, branch=branch)
    ledger.create_or_join(Lease(host, 1, 0, 900))
    held = [True]
    snaps = Snapshots(home, ledger, URL, host, scan=lambda *a: None, holds=lambda e: held[0], interval_s=1800)
    out: dict = {"clean": snaps.run(wt).kind}

    (tree / "README.md").write_text("changed\n", encoding="utf-8")
    (tree / "new folder").mkdir()
    (tree / "new folder" / "untracked é.txt").write_text("u", encoding="utf-8")
    (tree / "big.bin").write_bytes(os.urandom(5_000_000))
    (tree / "LICENSE").unlink()
    (tree / "staged.py").write_text("x = 1\n", encoding="utf-8")
    call(["git", "add", "staged.py"], cwd=tree, check=True)
    index, head = (tree / ".git" / "index").read_bytes(), call(["git", "rev-parse", "HEAD"], cwd=tree).stdout
    before = files_of(tree)
    t0 = time.monotonic()
    first = snaps.run(wt)
    out["first"] = [first.kind, first.why[:200]]
    out["seconds"] = round(time.monotonic() - t0, 1)
    out["untouched"] = files_of(tree) == before and (tree / ".git" / "index").read_bytes() == index \
        and call(["git", "rev-parse", "HEAD"], cwd=tree).stdout == head
    out["not_due"] = snaps.due([wt]) == []

    # Restored in another place, from the store alone.
    other = home / "restored"
    call(["git", "init", "-q", str(other)], check=True)
    call(["git", "config", "core.autocrlf", "false"], cwd=other, check=True)
    refs = stored_refs(URL, wt, host, tree)
    found = newest(ledger.records(host), refs, wt, host)
    out["newest_is_first"] = found is not None and found[0] == first.commit
    call(["git", "fetch", "-q", "--depth=1", URL, next(n for n, c in refs.items() if c == first.commit)], cwd=other,
         check=True)
    call(["git", "checkout", "-q", "FETCH_HEAD"], cwd=other, check=True)
    out["restored_equal"] = files_of(other) == before
    out["files"] = len(before)

    # While a process writes without pause, as a session does.
    stop = threading.Event()

    def write() -> None:
        n = 0
        while not stop.is_set():
            n += 1
            (tree / f"w{n % 7}.txt").write_text(str(n) * 2000, encoding="utf-8")

    t = threading.Thread(target=write)
    t.start()
    busy = [snaps.run(wt) for _ in range(3)]
    stop.set()
    t.join()
    out["while_writing"] = [[o.kind, o.why[:160]] for o in busy]
    out["slots"] = sorted(n[-1] for n in stored_refs(URL, wt, host, tree))
    held[0] = False
    out["lost_epoch"] = snaps.run(wt).kind
    return out


class Run:
    def __init__(self, evidence: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id, self.branch = f"snapshot-{stamp}", f"e2e-ledger-{stamp}"
        self.hosts = {"windows": f"e2e-win-{stamp.lower()}", "wsl": f"e2e-wsl-{stamp.lower()}"}
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()
        self.cleaned = False

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def on(self, where: str) -> dict:
        tail = ["--worker", "--branch", self.branch, "--host", self.hosts[where], "--home"]
        if where == "windows":
            r = call([sys.executable, "-B", str(HERE), *tail, str(self.work / "home")])
        else:
            home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
            here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
            r = call(wsl("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                         "GIT_CONFIG_VALUE_0=!gh auth git-credential", "python3", "-B", here, *tail, home))
            call(wsl("rm", "-rf", home))
        try:
            return json.loads(r.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": r.stderr[-1500:]}

    def refs(self) -> list[str]:
        patterns = [f"refs/heads/{self.branch}", *(f"refs/vadgr/wip/*/{h}/*" for h in self.hosts.values())]
        r = call(["git", "ls-remote", URL, *patterns], cwd=HERE.parent)
        assert r.returncode == 0, r.stderr
        return [line.split("\t")[1] for line in r.stdout.splitlines()]

    def execute(self) -> int:
        try:
            for n, where in enumerate(("windows", "wsl")):
                got = self.on(where)
                pick = lambda *keys: {k: got.get(k) for k in (*keys, "error") if k in got}  # noqa: E731
                self.cell(f"E2E-Z{3 * n + 1} stored and restored on {where}", "a snapshot reaches GitHub, its record names "
                          "it, and a restore elsewhere has every file, byte for byte",
                          pick("clean", "first", "seconds", "newest_is_first", "restored_equal", "files", "not_due"),
                          got.get("clean") == "nothing" and got.get("first", [""])[0] == "stored"
                          and got.get("newest_is_first") is True and got.get("restored_equal") is True
                          and got.get("not_due") is True)
                self.cell(f"E2E-Z{3 * n + 2} untouched on {where}", "the files, the index bytes and the head are as before",
                          pick("untouched"), got.get("untouched") is True)
                self.cell(f"E2E-Z{3 * n + 3} while a process writes on {where}", "three snapshots in a row are stored over "
                          "both slots, and a lost epoch stores nothing", pick("while_writing", "slots", "lost_epoch"),
                          [k for k, _ in got.get("while_writing", [])] == ["stored"] * 3
                          and got.get("slots") == ["0", "1"] and got.get("lost_epoch") == "epoch")
        finally:
            for name in self.refs():
                call(["git", "push", "-q", URL, f":{name}"], cwd=HERE.parent)
            left = self.refs()
            self.cleaned = left == []
            remove_tree(self.work)
            result = {"run_id": self.run_id, "started": self.started,
                      "finished": datetime.now(timezone.utc).isoformat(), "remote": URL, "refs_deleted": self.cleaned,
                      "git": {"windows": call(["git", "--version"]).stdout.strip(),
                              "wsl": call(wsl("git", "--version")).stdout.strip()},
                      "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                      "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                      "cells": self.cells}
            (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8",
                                                        newline=chr(10))
            print(self.run_id, "deleted" if self.cleaned else f"LEFT {left}", flush=True)
        return 0 if len(self.cells) == 6 and all(c["result"] == "pass" for c in self.cells) and self.cleaned else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--branch")
    parser.add_argument("--host")
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.home, args.branch, args.host)), flush=True)
        sys.exit(0)
    sys.exit(Run(args.evidence).execute())
