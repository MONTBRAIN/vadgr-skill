"""Live e2e on the Windows host and the WSL host: a clone of a public
product is torn, recovered from GitHub, and a worktree is rebuilt from a snapshot
and later commits, file by file. Nothing is pushed.

    python tests/e2e_recovery.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from supervisor.machine import boot_id  # noqa: E402
from supervisor.recovery import Recovery, sound, stale_locks  # noqa: E402
from supervisor.resume import newest_of, reapply  # noqa: E402
from supervisor.snapshot import Worktree, take  # noqa: E402
from supervisor.state import State  # noqa: E402

DISTRO = "Ubuntu-24.04"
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


def git(cwd: Path, *args: str) -> str:
    return call(["git", *args], cwd=cwd, check=True).stdout.strip()


def clone(path: Path) -> str | None:
    r = call(["git", "-c", "core.autocrlf=false", "clone", "-q", PRODUCT, str(path)])
    if r.returncode != 0:
        return r.stderr.strip()
    for key, value in (("core.autocrlf", "false"), ("user.name", "e2e"), ("user.email", "e2e@vadgr.invalid"),
                       ("commit.gpgsign", "false")):
        git(path, "config", key, value)
    return None


def files(path: Path) -> dict[str, str]:
    return {p.relative_to(path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(path.rglob("*")) if p.is_file() and ".git" not in p.relative_to(path).parts}


def worker(home: Path) -> dict:
    platform = host_platform()
    repo = home / "repos" / "product"
    repo.parent.mkdir(parents=True, exist_ok=True)
    assert clone(repo) is None
    (repo / "loose.txt").write_text("loose")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "loose")
    out: dict = {"sound_before": sound(repo, lambda: None)}

    State(home).write_text("boot", "another boot")
    blob = git(repo, "rev-parse", "HEAD:loose.txt")
    torn = repo / ".git" / "objects" / blob[:2] / blob[2:]
    os.chmod(torn, stat.S_IWRITE | stat.S_IREAD)
    torn.write_bytes(b"")
    (repo / ".git" / "index.lock").write_text("")
    (repo / "uncommitted.txt").write_text("work")
    out["sound_torn"] = sound(repo, lambda: None)
    out["locks"] = [p.name for p in stale_locks(repo)]
    kept = files(repo)

    touched: list[int] = []
    recovery = Recovery(home, platform, worktree_keys=lambda: ["product/item/b/1"], clones=[repo],
                        git_running=lambda: False, reclone=clone, touch=lambda: touched.append(1))
    out["needed"] = recovery.needed()
    out["reasons"] = recovery.run()
    out["sound_after"] = sound(repo, lambda: None)
    aside = [p for p in repo.parent.iterdir() if ".damaged-" in p.name]
    out["set_aside_whole"] = len(aside) == 1 and files(aside[0]) == kept
    out["needed_after"] = recovery.needed()
    out["boot_recorded"] = State(home).read_text("boot") == boot_id(platform)
    out["listed"] = recovery.listed("product/item/b/1")
    recovery.compared("product/item/b/1")
    out["listed_after_compare"] = recovery.listed("product/item/b/1")
    out["signs_of_life"] = len(touched)

    # A worktree rebuilt from a snapshot and a commit that came after it.
    git(repo, "checkout", "-q", "-b", "feat/e2e")
    (repo / "README.md").write_bytes(b"the snapshot's README\n")
    (repo / "LICENSE").unlink()
    (repo / "NOTICE").write_bytes(b"the snapshot's NOTICE\n")
    (repo / "new file.txt").write_bytes(b"new\n")
    taken = take(Worktree(repo, "product", "item", "feat/e2e", 1), "e2e-host")
    git(repo, "reset", "-q", "--hard")
    git(repo, "clean", "-qfd")
    (repo / "NOTICE").write_bytes(b"committed later\n")
    git(repo, "commit", "-qam", "later")
    later = git(repo, "rev-parse", "HEAD")
    base = newest_of(repo, [later, git(repo, "rev-parse", "origin/HEAD"), taken.parent])
    out["base_is_the_later_commit"] = base == later
    tree = home / "rebuilt"
    git(repo, "worktree", "add", "-q", "--detach", str(tree), base)
    want = files(tree)
    got = reapply(tree, base, taken.commit, home / "aside")
    out["applied"], out["kept_aside"] = sorted(got.applied), got.kept_aside
    del want["LICENSE"]
    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
    want["README.md"], want["new file.txt"] = sha("the snapshot's README\n"), sha("new\n")
    out["rebuilt_equal"] = files(tree) == want
    out["files"] = len(want)
    out["aside_holds"] = (home / "aside" / "NOTICE").read_bytes() == b"the snapshot's NOTICE\n"
    return out


class Run:
    def __init__(self, evidence: Path):
        self.run_id = "recovery-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def on(self, where: str) -> dict:
        if where == "windows":
            r = call([sys.executable, "-B", str(HERE), "--worker", str(self.work / "h")])
        else:
            home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
            here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
            r = call(wsl("python3", "-B", here, "--worker", home))
            call(wsl("rm", "-rf", home))
        try:
            return json.loads(r.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": r.stderr[-1800:]}

    def execute(self) -> int:
        try:
            for n, where in enumerate(("windows", "wsl")):
                got = self.on(where)
                pick = lambda *keys: {k: got.get(k) for k in (*keys, "error") if k in got}  # noqa: E731
                self.cell(f"E2E-RA{2 * n + 1} torn and recovered on {where}", "the torn clone is found, set aside whole "
                          "and cloned again from GitHub; the boot id is recorded and the worktree stays listed until "
                          "it is compared",
                          pick("sound_before", "sound_torn", "locks", "needed", "reasons", "sound_after",
                               "set_aside_whole", "needed_after", "boot_recorded", "listed", "listed_after_compare",
                               "signs_of_life"),
                          got.get("sound_before") is True and got.get("sound_torn") is False
                          and got.get("locks") == ["index.lock"] and got.get("needed") is True
                          and got.get("reasons") == [] and got.get("sound_after") is True
                          and got.get("set_aside_whole") is True and got.get("needed_after") is False
                          and got.get("boot_recorded") is True and got.get("listed") is True
                          and got.get("listed_after_compare") is False and got.get("signs_of_life", 0) >= 4)
                self.cell(f"E2E-RA{2 * n + 2} rebuilt on {where}", "the worktree is the later commit plus the snapshot's "
                          "changes no later commit touched, byte for byte; the other version is aside",
                          pick("base_is_the_later_commit", "applied", "kept_aside", "rebuilt_equal", "files",
                               "aside_holds"),
                          got.get("base_is_the_later_commit") is True
                          and got.get("applied") == ["LICENSE", "README.md", "new file.txt"]
                          and got.get("kept_aside") == ["NOTICE"] and got.get("rebuilt_equal") is True
                          and got.get("aside_holds") is True)
        finally:
            remove_tree(self.work)
            result = {"run_id": self.run_id, "started": self.started,
                      "finished": datetime.now(timezone.utc).isoformat(),
                      "git": {"windows": call(["git", "--version"]).stdout.strip(),
                              "wsl": call(wsl("git", "--version")).stdout.strip()},
                      "skill_commit": call(["git", "-C", str(SKILL), "rev-parse", "HEAD"]).stdout.strip(),
                      "uncommitted_changes": call(["git", "-C", str(SKILL), "status", "--porcelain", "."]).stdout.strip(),
                      "cells": self.cells}
            (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8",
                                                        newline=chr(10))
            print(self.run_id, flush=True)
        return 0 if len(self.cells) == 4 and all(c["result"] == "pass" for c in self.cells) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--worker", type=Path)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.worker)), flush=True)
        sys.exit(0)
    sys.exit(Run(args.evidence).execute())
