"""Live e2e: two real hosts over one ledger, one fork and one store:
native Windows is the assignee, and WSL is asked, takes the head, runs the cell there and
answers. The product is a small local one, whose cell each host really runs. Nothing is
written on GitHub. The second half of this file is what runs inside WSL.

    python tests/e2e_handoff.py --evidence <dir> --phase <n> --iteration <n>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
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
from ledger import lease as L  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import Supervisor  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Entry, Sessions  # noqa: E402

WIN, WSL, TOKEN, MINOR = "vadgr-win-01", "vadgr-wsl-01", "a" * 32, "0.9.9"
ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
PROBE = "import platform, sys\nprint(open('gate.txt').read().strip(), platform.system(), platform.release())\n"
BOOK = """# 0.9.9 - a probe: e2e runbook

## Part A: the probe runs

| # | Platform | Goal | Expected | Status |
|---|---|---|---|---|
| AW1 | Windows | run probe.py on Windows | the word and Windows | not run |
| AQ1 | WSL | run probe.py in WSL | the word and Linux | not run |

## Per-OS results

| Part | Linux | macOS | Windows native | WSL | notes |
|---|---|---|---|---|---|
| A: the probe runs | Not-Needed: this probe has no Linux cell | Not-Needed: this probe has no macOS cell | not run | not run | |
"""
HOSTS = {"schema": 1, "machine_account": "vadgr-bot", "phone_bridge_machine": "m2", "machines": [{"machine_id": "m1"}, {"machine_id": "m2"}],
         "hosts": [{"host_id": h, "machine_id": m, "hostname": n, "platform": p, "profile": "cli" if p == "wsl" else "native",
                    "architecture": "arm64" if p == "macos" else "x86_64", "role": "primary", "port_range": ports}
                   for h, m, n, p, ports in ((WIN, "m1", "M1", "windows", [20000, 20099]), (WSL, "m1", "M1", "wsl", [20100, 20199]),
                                             ("vadgr-linux-01", "m1", "M1-GUEST", "linux", [20200, 20299]),
                                             ("vadgr-macos-01", "m2", "M2", "macos", [20000, 20099]))]}


def git(cwd: Path, *a: str) -> str:
    r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, timeout=600, env=ENV, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
    return r.stdout.strip()


class Host:
    def __init__(self, work: Path, shared: str, host_id: str):
        """`shared` is the folder of the remotes as this host spells it, as a URL."""
        self.work, self.home, self.platform = work, work / "h", host_platform()
        self.home.mkdir(parents=True)
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": host_id}))
        fork, upstream, store, remote = (f"{shared}/{n}.git" for n in ("fork", "upstream", "store", "remote"))
        clone = self.home / "repos" / "vadgr"
        git(work, "clone", "-q", "-c", "core.longpaths=true", "-c", "core.autocrlf=false", fork, str(clone))
        git(clone, "remote", "add", "upstream", upstream)
        write_config(self.home, Config(remote, "control", [Clone("repos/vadgr", fork, upstream)], "ORG/vadgr-docs", store))
        self.ledger_url = remote
        self.ledger = Ledger(self.home / "ledger", host_id, remote, lock_path=self.home / "ledger.lock")
        self.ledger.create_or_join(Lease(WIN, 1, 0, 900))
        self.ledger.append("setup", {"state": "admitted", "reason": ""})
        self.ledger.push()
        self.supervisor = Supervisor(self.home, self.platform)
        if not self.supervisor.start():
            raise RuntimeError("the loop lock is held")
        Sessions(self.home, self.platform, self.supervisor.nonce, None)._add(
            Entry("main", TOKEN, machine.boot_id(self.platform), self.supervisor.nonce, "t", process=machine.Process.me(self.platform)))
        self.supervisor.state.write_text("main-token", TOKEN)

    def call(self, script: str, *a: str) -> dict:
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *a, "--nonce", self.supervisor.nonce, "--token", TOKEN, "--home",
                            str(self.home)], cwd=self.work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=900, env=ENV, stdin=subprocess.DEVNULL)
        try:
            return {"exit": r.returncode, **json.loads(r.stdout)}
        except ValueError:
            return {"exit": r.returncode, "result": "none", "why": (r.stdout + r.stderr)[-800:]}

    def probe(self, tree: Path, cell: str) -> tuple[str, str]:
        """Runs the cell in that tree and captures it. The results file, and what it printed."""
        r = subprocess.run([sys.executable, "-B", "probe.py"], cwd=tree, capture_output=True, timeout=60)
        folder = self.home / "evidence" / "item-1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{cell}.txt").write_bytes(r.stdout + r.stderr + f"exit {r.returncode}".encode())
        results = self.work / "results.json"
        results.write_text(json.dumps({
            cell: {"result": "pass" if r.returncode == 0 else "fail", "observed": r.stdout.decode().strip() or "nothing", "evidence": [f"{cell}.txt"]}}))
        return str(results), r.stdout.decode().strip()


    def status(self, *a: str) -> dict:
        """The public command, as the owner runs it: lines, or the object of --json."""
        r = subprocess.run([sys.executable, "-B", str(SKILL / "commands" / "status.py"), "--clone", str(self.home / "ledger"), *a],
                           cwd=self.work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, env=ENV,
                           stdin=subprocess.DEVNULL)
        return {"exit": r.returncode, "lines": r.stdout.splitlines()}


def qualified_of(tree: Path) -> str:
    from obligations.heads import qualified
    return qualified(tree, "HEAD")


# -- inside WSL ------------------------------------------------------------------------

def conduct(host: Host, do: str) -> dict:
    """This host takes the role of conductor, or answers what the assignee asked of it then."""
    if do == "claim":
        return {"claim": L.claim(host.ledger, host.ledger.remote_lease().fencing_number).value}
    row = next(r for r in host.call("obligations/handoff.py", "list")["open"] if r["what"] == "approval")
    answers = [host.call("obligations/cells.py", "approve", "--id", row["id"], "--part", part, "--platform", platform)["result"]
               for part, platform, _ in row["exclusions"]]
    return {"asked": row["exclusions"], "answers": answers, "after": host.call("obligations/handoff.py", "list")["open"]}


def other(shared: str, do: str) -> int:
    work = Path(tempfile.mkdtemp(prefix="vadgr-handoff-"))
    host, said = None, {}
    try:
        host = Host(work, shared, WSL)
        if do:
            print("ANSWER " + json.dumps(conduct(host, do)))
            return 0
        listed = host.call("obligations/handoff.py", "list")
        said = {"platform": host.platform, "list": listed}
        row = next(r for r in listed["open"] if r["what"] == "cells")
        opened = host.call("obligations/handoff.py", "open", "--id", row["id"])
        tree = Path(opened["path"])
        said["head"] = git(tree, "rev-parse", "HEAD")
        results, printed = host.probe(tree, "AQ1")
        said["printed"] = printed
        # No Linux host is here and the tailnet copy needs the owner's setup, so a second ledger
        # identity plays the Linux host that the assignee asked to build, and the bytes are put
        # where a fetch puts them. A record of this host's own would prove nothing.
        q, data, name = qualified_of(tree), b"a stand-in for the WSL archive", "vadgr-0.9.9-wsl.tar.gz"
        sha = hashlib.sha256(data).hexdigest()
        builder = Ledger(work / "linux-ledger", "vadgr-linux-01", host.ledger_url, lock_path=work / "linux-ledger.lock")
        builder.create_or_join(Lease(WIN, 1, 0, 900))
        builder.append("archive", {"item": "item-1", "epoch": 1, "head": row["head"], "qualified": q, "name": name,
                                   "place": f"artifacts/{q[:16]}/{name}", "sha256": sha, "size": len(data)})
        builder.push()
        (host.home / "archives" / sha).mkdir(parents=True)
        (host.home / "archives" / sha / name).write_bytes(data)
        said["record"] = host.call("obligations/cells.py", "record", "--id", row["id"], "--part", "A", "--results", results, "--artifact", sha)
        said["after"] = host.call("obligations/handoff.py", "list")
        said["status"] = host.status()
        said["again"] = host.call("obligations/handoff.py", "open", "--id", row["id"])
    finally:
        if host is not None:
            host.supervisor.close()
        remove_tree(work)
    print("ANSWER " + json.dumps(said))
    return 0


# -- the assignee -----------------------------------------------------------------------

PHASE = ITERATION = ""      # the real phase and iteration, given on the command line


def main(evidence: Path) -> int:
    from tests.pair_world import head
    commit, dirty = head()
    run_id = "handoff-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work, host, removed = Path(tempfile.mkdtemp(prefix="vadgr-handoff-")), None, False

    def linux(path: Path) -> str:
        return "/mnt/" + path.drive[0].lower() + path.as_posix()[2:]

    def in_wsl(do: str = "") -> dict:
        r = subprocess.run(["wsl.exe", "-d", "Ubuntu-24.04", "-e", "python3", "-B", linux(HERE), "--other", f"file://{linux(work)}", "--do", do],
                           capture_output=True, timeout=900, stdin=subprocess.DEVNULL)
        text = r.stdout.decode("utf-8", "replace")
        found = [line for line in text.splitlines() if line.startswith("ANSWER ")]
        return json.loads(found[0][7:]) if found else {"why": text[-500:] + r.stderr.decode("utf-8", "replace")[-800:]}

    try:
        seed = work / "seed"
        git(work, "init", "-q", "-b", "main", str(seed))
        for a in (("config", "user.name", "s"), ("config", "user.email", "s@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("config", "core.autocrlf", "false")):
            git(seed, *a)
        (seed / "probe.py").write_text(PROBE, newline="\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "chore: seed")
        for name in ("remote", "fork", "upstream", "store"):
            git(work, "init", "-q", "--bare", "-b", "main", str(work / f"{name}.git"))
        git(seed, "push", "-q", (work / "upstream.git").as_uri(), "main")
        control = work / "control"
        git(work, "init", "-q", "-b", "control", str(control))
        for a in (("config", "user.name", "o"), ("config", "user.email", "o@vadgr.invalid"), ("config", "commit.gpgsign", "false")):
            git(control, *a)
        (control / "hosts.json").write_text(json.dumps(HOSTS))
        git(control, "add", "-A")
        git(control, "commit", "-q", "-m", "hosts")
        git(control, "push", "-q", (work / "remote.git").as_uri(), "control")
        host = Host(work, work.as_uri(), WIN)
        L.conductor_record(host.ledger, "assignment", {"item": "item-1", "host": WIN, "epoch": 1, "repos": ["ORG/vadgr"],
                                                       "phase": int(PHASE), "iteration": int(ITERATION), "repo": "ORG/vadgr", "minor": MINOR})
        opened = host.call("supervisor/work.py", "open", "--repo", "vadgr", "--item", "item-1", "--epoch", "1", "--branch", "p")
        tree, key = Path(opened["path"]), opened["key"]

        def change(subject: str, files: dict) -> str:
            for name, text in files.items():
                (tree / name).parent.mkdir(parents=True, exist_ok=True)
                (tree / name).write_text(text, newline="\n")
            git(tree, "add", "-A")
            git(tree, "commit", "-q", "-m", subject)
            git(tree, "push", "-q", "origin", f"HEAD:refs/heads/{WIN}/p")
            return git(tree, "rev-parse", "HEAD")

        def gate(name: str) -> dict:
            got = host.call("obligations/cells.py", name, "--key", key)
            return {k: got.get(k) for k in ("result", "why")}

        host.call("gates/items.py", "plan", "--item", "item-1", "--epoch", "1")
        first = change("feat: the probe", {"gate.txt": "one\n", f"E2E/{MINOR}/e2e.md": BOOK})
        owed = host.call("obligations/owed.py", "--key", key)
        early = gate("every-platform")
        shown = {"screen": host.status(), "item": host.status("item-1"), "host": host.status("wsl-01"), "blocked": host.status("--blocked"),
                 "owes": host.status("--owes", "vadgr", f"{first}~1..{first}"), "json": host.status("--json"), "neither": host.status("item-9")}
        answer = in_wsl()
        cell("E2E-HO1 another host takes what it owes", "WSL sees only its own obligation, gets exactly that head, runs the cell there, "
             "records it, and it is no longer open", {"owed": owed.get("owed"), "wsl": answer},
             owed["result"] == "done" and answer.get("platform") == "wsl" and answer["head"] == first and "one Linux" in answer["printed"]
             and answer["record"]["result"] == "pass" and [r["what"] for r in answer["list"]["open"]] == ["cells"]
             and answer["after"]["open"] == [] and answer["again"]["result"] == "error")

        screen, after = shown["screen"]["lines"], answer["status"]["lines"]
        facts = json.loads(shown["json"]["lines"][0])
        cell("E2E-HO5 the work on the screen", "status on Windows shows the iteration, the item, each host and what WSL owes of it in 15 lines of "
             "40 columns, each view shows one thing, and after the answer WSL itself shows that it owes nothing", {**shown, "after": after},
             len(screen) <= 15 and all(len(l) <= 40 for v in (screen, after) for l in v) and f"iter {ITERATION}" in screen
             and any(l.startswith("win-01   [C] healthy") for l in screen) and any(l.startswith("wsl-01   not set up") for l in screen)
             and any(l.startswith("owes: wsl-01 ") for l in screen) and not any(l.startswith("owes: wsl-01") for l in after)
             and shown["item"]["lines"][0] == "item-1" and any("owes: wsl-01" in l for l in shown["host"]["lines"])
             and shown["blocked"]["lines"] == ["nothing is blocked"] and any(l.startswith(f"{first[:8]} wsl-01 wsl cells A") for l in shown["owes"]["lines"])
             and len(shown["json"]["lines"]) == 1 and facts["works"][0]["item"] == "item-1" and facts["ledger"] == "read"
             and shown["neither"]["exit"] == 1 and all(shown[k]["exit"] == 0 for k in shown if k != "neither"))

        collected = host.call("obligations/handoff.py", "collect", "--key", key)
        files = [Path(f).read_text() for f in collected.get("files", [])]
        own = gate("own-cells")
        results, printed = host.probe(tree, "AW1")
        recorded = host.call("obligations/cells.py", "record", "--key", key, "--part", "A", "--results", results)
        own_after, unapproved = gate("own-cells"), gate("every-platform")
        role = in_wsl("claim")
        asked = host.call("obligations/handoff.py", "request", "--key", key, "--what", "approval")["result"]
        not_mine = host.call("obligations/handoff.py", "list")["open"]
        approved = in_wsl("approve")
        back = L.claim(host.ledger, host.ledger.remote_lease().fencing_number).value
        every = gate("every-platform")
        cell("E2E-HO2 the assignee", "its own cells are owed until they pass; the evidence of WSL arrives with its hash; every platform "
             "passes only when both ran and the conductor approved what the matrix excludes",
             {"early": early, "files": files, "own": own, "printed": printed, "recorded": recorded["result"], "own_after": own_after,
              "unapproved": unapproved, "every": every},
             early["result"] == "refused" and len(files) == 1 and "one Linux" in files[0] and own["result"] == "refused"
             and "one Windows" in printed and recorded["result"] == "pass" and own_after["result"] == "pass"
             and "not approved" in unapproved["why"] and every["result"] == "pass")

        wanted = sorted([p, "this probe has no " + n + " cell"] for p, n in (("linux", "Linux"), ("macos", "macOS")))
        cell("E2E-HO6 the conductor is another host", "WSL takes the role; the request of the assignee goes to WSL and not to the assignee; WSL reads "
             "each reason, approves both, and nothing is left; the role goes back",
             {"role": role, "asked": asked, "open_at_the_assignee": not_mine, "wsl": approved, "back": back},
             role.get("claim") == back and asked == "done" and not_mine == [] and sorted([p, why] for _, p, why in approved.get("asked", [])) == wanted
             and approved["answers"] == ["done", "done"] and approved["after"] == [] and host.ledger.remote_lease().holder == WIN)

        change("docs: a result in the runbook", {f"E2E/{MINOR}/e2e.md": BOOK.replace("| the word and Linux | not run |", "| the word and Linux | pass |")})
        kept = gate("every-platform")
        second = change("fix: the probe", {"gate.txt": "two\n"})
        voided = gate("every-platform")
        host.call("obligations/owed.py", "--key", key)
        asked_again = host.status()["lines"]
        again = in_wsl()
        cell("E2E-HO3 a new head", "a result written into the runbook keeps what is proved; a change of the code voids it, and WSL is asked "
             "for the new head, idle on the screen until its archive is built, and runs that", {"kept": kept, "voided": voided, "screen": asked_again, "wsl_head": again.get("head") == second, "printed": again.get("printed")},
             kept["result"] == "pass" and voided["result"] == "refused"
             and any(l.startswith("wsl-01   idle") and "cells 0/1" in l for l in asked_again) and again.get("head") == second and "two Linux" in again.get("printed", ""))

        (work / "store.git" / "refs" / "vadgr").rename(work / "store.git" / "refs" / "gone")
        lost = host.call("obligations/handoff.py", "collect", "--key", key)
        cell("E2E-HO4 evidence that is not there", "evidence that the store lost is an error and no file",
             {"lost": {k: lost.get(k) for k in ("result", "why")}}, lost["result"] == "error")
    finally:
        if host is not None:
            host.supervisor.close()
        time.sleep(1)
        try:
            remove_tree(work)
            removed = True
        except OSError:
            pass
        result = {"run_id": run_id, "started": started, "finished": datetime.now(timezone.utc).isoformat(), "platform": host_platform(),
                  "other": "wsl", "folder_removed": removed, "skill_commit": commit, "uncommitted_changes": dirty, "cells": cells}
        text = json.dumps(result, indent=2)
        for path in (str(work), work.as_posix(), linux(work)):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        text = text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>")
        (out / "results.json").write_text(text + "\n", encoding="utf-8", newline=chr(10))
        print(run_id, "removed" if removed else "FOLDER LEFT", flush=True)
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--other")
    parser.add_argument("--do", default="", choices=("", "claim", "approve"), help="what it does there besides taking a cell")
    parser.add_argument("--phase", help="the phase of the iteration the item belongs to, in the real plan")
    parser.add_argument("--iteration", help="that iteration's number in the real plan")
    args = parser.parse_args()
    if not args.other and not (args.phase and args.iteration):
        parser.error("--phase and --iteration are needed with --evidence")
    PHASE, ITERATION = args.phase or "", args.iteration or ""
    sys.exit(other(args.other, args.do) if args.other else main(args.evidence))
