"""Live e2e against GitHub, from the Windows host and the WSL host:
the clone, the probe ref, the heartbeat ref, the ledger and the registration.

It uses a temporary ledger branch and refs of a test host id, and deletes all of
them. It makes no fork: a fork under the owner's login would outlive the run.

    python tests/e2e_setup_steps.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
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

from commands import clones, probes, protections, register, toolchain  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402

DISTRO = "Ubuntu-24.04"
DOCS = "MONTBRAIN/vadgr-docs"
PUBLIC = "MONTBRAIN/vadgr-computer-use"
URL = f"https://github.com/{DOCS}.git"


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=1200, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def worker(where: str, home: Path, branch: str, host: str) -> dict:
    """Runs on either host and prints what it observed."""
    settings = {"docs": DOCS, "store": DOCS, "products": [PUBLIC], "owner": "", "recorded": {}}
    work = clones.Work(home, host, "nobody", settings, "https://github.com", protections.Api(probes.run_tool),
                       probes.run_tool, time.sleep)
    path = home / "repos" / "vadgr-computer-use"
    out: dict = {}
    t0 = time.monotonic()
    out["first_clone"] = clones.ensure_clone(path, work.url(PUBLIC), None)
    out["clone_seconds"] = round(time.monotonic() - t0, 1)
    out["second_clone"] = clones.ensure_clone(path, work.url(PUBLIC), None)
    out["wrong_remote"] = bool(clones.ensure_clone(path, work.url(DOCS), None))
    out["fsync"] = call(["git", "config", "--local", "core.fsync"], cwd=path).stdout.strip()
    out["fsck"] = call(["git", "fsck", "--connectivity-only"], cwd=path).returncode
    out["absent_repository"] = bool(clones.ensure_clone(home / "repos" / "none",
                                                        work.url("MONTBRAIN/vadgr-docs-does-not-exist"), None))
    out["left_by_absent"] = (home / "repos" / "none").exists()
    out["probe"] = clones.probe_store(work)
    beats = [register.heartbeat(URL, host, "waiting", "e2e"), register.heartbeat(URL, host, "waiting", "e2e again")]
    out["heartbeats"] = beats
    led = Ledger(home / "ledger", host, URL, branch=branch)
    out["joined"] = led.create_or_join(Lease(host, 1, 0, 900))
    steps = [{"step": 1, "name": "identity", "state": "pass", "reasons": []}]
    out["register"] = register.register(led, "waiting", "e2e", steps)
    out["again"] = register.register(led, "waiting", "e2e", steps)
    platform = "windows" if where == "windows" else "wsl"
    out["missing_tools"] = [m.why for step in (4, 5, 6)
                            for m in toolchain.missing(probes.run_tool, platform, step, home)]
    return out


class Run:
    def __init__(self, evidence: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id, self.branch = f"setup-steps-{stamp}", f"e2e-ledger-{stamp}"
        self.hosts = {"windows": f"e2e-win-{stamp.lower()}", "wsl": f"e2e-wsl-{stamp.lower()}"}
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.wsl_home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def on(self, where: str) -> dict:
        tail = ["--worker", where, "--branch", self.branch, "--host", self.hosts[where], "--home"]
        if where == "windows":
            cmd = [sys.executable, str(HERE), *tail, str(self.work / "home")]
        else:
            here = call(wsl("wslpath", "-a", str(HERE)), check=True).stdout.strip()
            cmd = wsl("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=credential.helper",
                      "GIT_CONFIG_VALUE_0=!gh auth git-credential", "bash", "-lc", 'exec python3 -B "$@"', "sh",
                      here, *tail, self.wsl_home)
        r = call(cmd)
        if r.returncode != 0:
            return {"error": r.stderr.replace("\0", "")[-600:]}
        return json.loads(r.stdout.splitlines()[-1])

    def remote(self, pattern: str) -> list[str]:
        r = call(["git", "ls-remote", URL, pattern], cwd=HERE.parent)
        assert r.returncode == 0, r.stderr
        return [l.split("\t")[1] for l in r.stdout.splitlines()]

    def execute(self) -> int:
        try:
            self.run_cells()
        finally:
            self.cleanup()
            self.write()
        return 0 if len(self.cells) == 7 and all(c["result"] == "pass" for c in self.cells) and self.cleaned else 1

    def run_cells(self) -> None:
        got = {w: self.on(w) for w in ("windows", "wsl")}
        both = lambda test: all("error" not in v and test(v) for v in got.values())  # noqa: E731
        pick = lambda *keys: {w: {k: v.get(k) for k in (*keys, "error") if k in v} for w, v in got.items()}  # noqa: E731
        self.cell("E2E-U1 clone", "a real clone is complete, forced to disk, and a second run accepts it",
                  pick("first_clone", "second_clone", "fsync", "fsck", "clone_seconds"),
                  both(lambda v: v["first_clone"] is None and v["second_clone"] is None and v["fsync"] == "all"
                       and v["fsck"] == 0))
        self.cell("E2E-U2 refused clones", "another remote is refused; a repository that is not there leaves nothing",
                  pick("wrong_remote", "absent_repository", "left_by_absent"),
                  both(lambda v: v["wrong_remote"] and v["absent_repository"] and not v["left_by_absent"]))
        self.cell("E2E-U3 probe ref", "the probe ref is pushed, read back and deleted on GitHub",
                  {**pick("probe"), "left": [r for h in self.hosts.values() for r in self.remote(f"refs/vadgr/wip/probe-{h}")]},
                  both(lambda v: v["probe"] is None)
                  and not any(self.remote(f"refs/vadgr/wip/probe-{h}") for h in self.hosts.values()))
        beats, counts = {}, {}
        for where, h in self.hosts.items():
            repo = Path(tempfile.mkdtemp(dir=self.work))
            call(["git", "init", "-q"], cwd=repo)
            call(["git", "fetch", "-q", URL, f"refs/vadgr/heartbeat/{h}:refs/beat"], cwd=repo)
            beats[where] = call(["git", "cat-file", "blob", "refs/beat:heartbeat.json"], cwd=repo).stdout
            counts[where] = call(["git", "rev-list", "--count", "refs/beat"], cwd=repo).stdout.strip()
        self.cell("E2E-U4 heartbeat ref", "GitHub serves each host's second beat, with no history",
                  {"beats": beats, "commits": counts, **pick("heartbeats")},
                  all(c == "1" for c in counts.values()) and all("e2e again" in b for b in beats.values()))
        probe = Ledger(self.work / "probe", "probe", URL, branch=self.branch)
        probe.create_or_join(None)
        kinds = {w: [r.kind for r in probe.records(h)] for w, h in self.hosts.items()}
        self.cell("E2E-U5 registration", "each host's two records are on GitHub, once, after two runs",
                  {**pick("joined", "register", "again"), "records": kinds},
                  all(k == ["setup-steps", "setup"] for k in kinds.values())
                  and sorted(v["joined"] for v in got.values()) == ["created", "joined"])
        self.cell("E2E-U6 tools", "the table reads the real tools of both hosts and nothing is installed",
                  pick("missing_tools"), both(lambda v: isinstance(v["missing_tools"], list)))
        runs = json.loads(call(["gh", "run", "list", "--repo", DOCS, "--branch", self.branch, "--json", "databaseId"],
                               check=True).stdout)
        self.cell("E2E-U7 no workflow runs", "the refs and the branch start no workflow", {"runs": runs}, runs == [])

    def cleanup(self) -> None:
        names = [f"refs/heads/{self.branch}"]
        for h in self.hosts.values():
            names += [f"refs/vadgr/heartbeat/{h}", f"refs/vadgr/wip/probe-{h}"]
        for name in names:
            if self.remote(name):
                call(["git", "push", "-q", URL, f":{name}"], cwd=HERE.parent)
        self.cleaned = not any(self.remote(name) for name in names)
        call(wsl("rm", "-rf", self.wsl_home))
        clones.remove_tree(self.work)

    def write(self) -> None:
        def version(cmd):
            return (call(cmd).stdout.replace("\0", "").splitlines() or [""])[0]
        result = {"run_id": self.run_id, "started": self.started, "finished": datetime.now(timezone.utc).isoformat(),
                  "remote": URL, "branch": self.branch, "refs_deleted": self.cleaned,
                  "hosts": {"windows": {"python": sys.version.split()[0], "git": version(["git", "--version"])},
                            "wsl": {"distro": DISTRO, "git": version(wsl("git", "--version")),
                                    "python": version(wsl("python3", "--version"))}},
                  "skill_commit": version(["git", "-C", str(SKILL), "rev-parse", "HEAD"]),
                  "uncommitted_changes": version(["git", "-C", str(SKILL), "status", "--porcelain", "."]),
                  "cells": self.cells}
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8",
                                                    newline=chr(10))
        print(self.run_id, "deleted" if self.cleaned else "NOT DELETED", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--worker")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--branch")
    parser.add_argument("--host")
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.worker, args.home, args.branch, args.host)), flush=True)
        sys.exit(0)
    sys.exit(Run(args.evidence).execute())
