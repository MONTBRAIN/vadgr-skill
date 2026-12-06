"""Live e2e: the public setup command on the Windows host and the
WSL host, against a local control branch that names them and the real GitHub
repositories. The owner's setup is not done, so setup must refuse; the driver reads
each fact itself, another way, and compares. Nothing is changed on GitHub.

    python tests/e2e_setup.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.protections import RECORDED  # noqa: E402
from ledger.control import validate_hosts  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402

DISTRO = "Ubuntu-24.04"
DOCS, STORE, SKILL_REPO = "MONTBRAIN/vadgr-docs", "MONTBRAIN/vadgr-fleet-store", "MONTBRAIN/vadgr-skill"
PRODUCTS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile"]


def call(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=600, **kwargs)


def wsl(*args: str) -> list[str]:
    return ["wsl.exe", "-d", DISTRO, "-e", *args]


def to_wsl(path: Path) -> str:
    return call(wsl("wslpath", "-a", str(path)), check=True).stdout.strip()


def jq(path: str, expression: str) -> str:
    """One fact, read by GitHub CLI's own filter and not by the code under test."""
    r = call(["gh", "api", path, "--jq", expression])
    return r.stdout.strip() if r.returncode == 0 else "unreadable"


class Run:
    def __init__(self, evidence: Path):
        self.run_id = "setup-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-"))
        self.remote = self.work / "remote.git"
        call(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        self.cells: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()
        self.texts: list[str] = []
        self.wsl_home = call(wsl("sh", "-c", "cd && pwd"), check=True).stdout.strip() + f"/.vadgr-e2e/{self.run_id}"

    def cell(self, cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        self.cells.append({"id": cell_id, "expected": expected, "observed": observed,
                           "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'}", flush=True)

    def control(self, files: dict[str, dict]) -> None:
        clone = self.work / "owner"
        if not clone.exists():
            call(["git", "init", "-q", "-b", "control", str(clone)], check=True)
            for key, value in (("user.name", "e2e"), ("user.email", "e2e@vadgr.invalid"), ("commit.gpgsign", "false")):
                call(["git", "config", key, value], cwd=clone, check=True)
            call(["git", "remote", "add", "origin", self.remote.as_uri()], cwd=clone, check=True)
        for name, obj in files.items():
            (clone / name).parent.mkdir(exist_ok=True)
            (clone / name).write_text(json.dumps(obj), encoding="utf-8")
        call(["git", "add", "-A"], cwd=clone, check=True)
        call(["git", "commit", "-q", "-m", "records"], cwd=clone, check=True)
        call(["git", "push", "-q", "origin", "control"], cwd=clone, check=True)

    def setup(self, where: str, *extra: str) -> dict:
        script, clone = SKILL / "commands" / "setup.py", self.work / f"clone-{where}"
        fresh = not clone.exists()
        if fresh:
            call(["git", "init", "-q", str(clone)], check=True)
        if where == "windows":
            if fresh:
                call(["git", "remote", "add", "origin", self.remote.as_uri()], cwd=clone, check=True)
            cmd = [sys.executable, str(script), "--home", str(self.work / "home"), "--clone", str(clone), *extra]
        else:
            if fresh:
                call(["git", "remote", "add", "origin", "file://" + to_wsl(self.remote)], cwd=clone, check=True)
            safe = ["env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=safe.directory", "GIT_CONFIG_VALUE_0=*"]
            cmd = wsl(*safe, "bash", "-lc", 'exec python3 -B "$@"', "sh", to_wsl(script), "--home", self.wsl_home,
                      "--clone", to_wsl(clone), *extra)
        r = call(cmd)
        self.texts.append(r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        return {"exit": r.returncode, "steps": [l for l in lines if not l.startswith("  - ")],
                "reasons": [l[4:] for l in lines if l.startswith("  - ")], "stderr": r.stderr.replace("\0", "")[-300:]}

    def read(self, where: str, name: str) -> str:
        if where == "windows":
            path = self.work / "home" / name
            return path.read_text(encoding="utf-8") if path.exists() else ""
        return call(wsl("cat", f"{self.wsl_home}/{name}")).stdout

    def expected(self) -> list[tuple[str, bool]]:
        """Words that identify one reason, and whether it must be there now,
        each read independently."""
        facts: list[tuple[str, bool]] = []
        for repo in PRODUCTS + [DOCS]:
            branch = jq(f"repos/{repo}", ".default_branch")
            rules = f"repos/{repo}/rules/branches/{branch}"
            flags = [jq(rules, f'[.[]|select(.type=="pull_request")|.parameters.{f}]|any') for f in
                     ("require_code_owner_review", "dismiss_stale_reviews_on_push", "require_last_push_approval")]
            has_pr = jq(rules, '[.[]|select(.type=="pull_request")]|length')
            facts.append((f"{repo}: the default branch has no pull request rule", has_pr == "0"))
            for name, flag in zip(("require_code_owner_review", "dismiss_stale_reviews_on_push",
                                   "require_last_push_approval"), flags):
                facts.append((f"{repo}: the default branch does not set {name}", has_pr != "0" and flag != "true"))
            facts.append((f"{repo}: the default branch does not restrict update",
                          jq(rules, '[.[]|select(.type=="update")]|length') == "0"))
            owners = jq(f"repos/{repo}/codeowners/errors", ".errors|length")
            facts.append((f"{repo}: the code owners file cannot be checked", owners == "unreadable"))
        for repo in PRODUCTS:
            facts.append((f"{repo}: forking is not allowed", jq(f"repos/{repo}", ".allow_forking") == "false"))
            facts.append((f"{repo}: the machine account must have read",
                          jq(f"repos/{repo}", ".permissions.push") == "true"))
        facts.append((f"{DOCS}: the machine account must have write", jq(f"repos/{DOCS}", ".permissions.admin") == "true"))
        facts.append((f"{STORE}: the repository cannot be read", jq(f"repos/{STORE}", ".name") == "unreadable"))
        for t in ("non_fast_forward", "deletion"):
            facts.append((f"{DOCS}: the ledger branch does not refuse {t}",
                          jq(f"repos/{DOCS}/rules/branches/ledger", f'[.[]|select(.type=="{t}")]|length') == "0"))
        for t in ("creation", "update", "deletion"):
            facts.append((f"{DOCS}: the control branch does not restrict {t}",
                          jq(f"repos/{DOCS}/rules/branches/control", f'[.[]|select(.type=="{t}")]|length') == "0"))
            facts.append((f"{DOCS}: an owner/ branch does not restrict {t}",
                          jq(f"repos/{DOCS}/rules/branches/owner%2Fprobe", f'[.[]|select(.type=="{t}")]|length') == "0"))
        facts.append((f"{DOCS}: no push rule restricts .github/workflows/",
                      jq(f"repos/{DOCS}/rulesets?targets=push", "length") == "0"))
        login = jq("user", ".login")
        for repo in PRODUCTS + [DOCS]:
            extra = jq(f"repos/{repo}/collaborators?affiliation=all",
                       f'[.[]|select(.login!="{login}" and .role_name!="read")]|length')
            facts.append((f"{repo}: {extra} account(s) other than the owner", extra not in ("0", "unreadable")))
        return facts

    def fingerprint(self) -> dict:
        return {repo: [jq(f"repos/{repo}", "[.pushed_at,.updated_at,.allow_forking]|tostring"),
                       jq(f"repos/{repo}/rulesets", "[.[]|[.id,.updated_at]]|tostring")] for repo in PRODUCTS + [DOCS]}

    def execute(self) -> int:
        try:
            self.run_cells()
        finally:
            call(wsl("rm", "-rf", self.wsl_home))
            shutil.rmtree(self.work, ignore_errors=True)
            self.write()
        return 0 if len(self.cells) == 8 and all(c["result"] == "pass" for c in self.cells) else 1

    def run_cells(self) -> None:
        before = self.fingerprint()
        none = self.setup("windows")
        self.cell("E2E-T1 no control branch", "exit 7, and nothing is written in the home folder",
                  {"exit": none["exit"], "said": none["steps"], "home_exists": (self.work / "home").exists()},
                  none["exit"] == 7 and not (self.work / "home").exists())

        win_name = os.environ["COMPUTERNAME"]
        wsl_name = call(wsl("cat", "/etc/hostname"), check=True).stdout.strip()
        login = jq("user", ".login")

        def records(win: str) -> dict:
            obj = host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099), hostname=win),
                            host("vadgr-wsl-01", "m1", "wsl", (20100, 20199), hostname=wsl_name)])
            assert validate_hosts(obj) == [], validate_hosts(obj)
            return {"hosts.json": obj,
                    "authority/ceiling.json": {"schema": 1, "ceiling": "L2", "frozen": False},
                    "authority/settings.json": {"schema": 1, "owner": login, "docs": DOCS, "store": STORE, "skill": SKILL_REPO,
                                                "products": PRODUCTS, "recorded": {k: "2026-11-30" for k in RECORDED}}}

        self.control(records("VADGR-NOT-THIS-ONE"))
        other = self.setup("windows")
        self.cell("E2E-T2 a machine the map does not name", "step 1 refuses with exit 5, step 2 does not run, and no "
                  "identity is written", {"exit": other["exit"], "steps": other["steps"], "reasons": other["reasons"],
                                          "host_json": self.read("windows", "host.json")},
                  other["exit"] == 5 and other["steps"] == ["1 identity refused"]
                  and self.read("windows", "host.json") == "")

        self.control(records(win_name))
        got = self.setup("windows")
        identity = self.read("windows", "host.json")
        self.cell("E2E-T3 refusal on Windows", "step 1 passes and writes the identity, step 2 refuses, exit 1, and the "
                  "log holds the same reasons",
                  {"exit": got["exit"], "steps": got["steps"], "count": len(got["reasons"]),
                   "host_json": json.loads(identity)},
                  got["exit"] == 1 and got["steps"] == ["1 identity pass", "2 credentials and protections refused"]
                  and json.loads(self.read("windows", "logs/setup.json"))["steps"][1]["reasons"] == got["reasons"])

        facts = self.expected()
        wrong = [w for w, must in facts if must != any(r.startswith(w) for r in got["reasons"])]
        self.cell("E2E-T4 each reason against an independent read", "every fact GitHub CLI's own filter finds missing "
                  "is a reason, and no fact it finds present is one",
                  {"facts": len(facts), "missing_now": sum(m for _, m in facts), "disagree": wrong,
                   "reasons": got["reasons"]}, not wrong and sum(m for _, m in facts) > 10)

        machine = [r for r in got["reasons"] if not r.startswith("MONTBRAIN/")]
        scopes = [l for l in call(["gh", "api", "-i", "rate_limit"]).stdout.splitlines()
                  if l.lower().startswith("x-oauth-scopes")]
        extra = {s.strip() for s in scopes[0].partition(":")[2].split(",")} != {"repo", "workflow"}
        connector = "claude.ai" in call([shutil.which("claude"), "mcp", "list"]).stdout
        self.cell("E2E-T5 this machine", "the owner's login, its scopes and the agent's connector are reasons",
                  {"reasons": machine, "scopes_differ": extra, "connector": connector},
                  any("not the machine account's" in r for r in machine)
                  and any("scopes" in r for r in machine) == extra
                  and any("connector" in r for r in machine) == connector)

        again = self.setup("windows")
        self.cell("E2E-T6 the second run", "the identity file is unchanged and the reasons are the same",
                  {"same_identity": self.read("windows", "host.json") == identity,
                   "same_reasons": again["reasons"] == got["reasons"]},
                  self.read("windows", "host.json") == identity and again["reasons"] == got["reasons"])

        without = self.setup("wsl")
        there = self.setup("wsl", "--host-id", "vadgr-wsl-01")
        github = lambda r: [x for x in r["reasons"] if x.startswith("MONTBRAIN/")]  # noqa: E731
        self.cell("E2E-T7 the WSL host", "without --host-id exit 5; with it step 1 passes, step 2 refuses, and GitHub "
                  "gives the same reasons as on Windows",
                  {"without": {"exit": without["exit"], "reasons": without["reasons"]},
                   "with": {"exit": there["exit"], "steps": there["steps"], "stderr": there["stderr"],
                            "machine_reasons": [x for x in there["reasons"] if not x.startswith("MONTBRAIN/")]},
                   "same_github_reasons": github(there) == github(got)},
                  without["exit"] == 5 and there["exit"] == 1 and there["steps"][0] == "1 identity pass"
                  and github(there) == github(got))

        account = json.loads(call([shutil.which("claude"), "auth", "status", "--json"]).stdout)
        private = [str(account[k]) for k in ("email", "orgName", "orgId") if account.get(k)] + [login, win_name, wsl_name]
        leaked = sum(p.lower() in t.lower() for p in private for t in self.texts)
        after = self.fingerprint()
        self.cell("E2E-T8 privacy and no change", "no login, email, organisation or machine name in any output, and "
                  "GitHub is as it was", {"values_shown": leaked, "github_unchanged": before == after},
                  leaked == 0 and before == after)

    def write(self) -> None:
        def version(cmd):
            return (call(cmd).stdout.replace("\0", "").splitlines() or [""])[0]
        result = {"run_id": self.run_id, "started": self.started,
                  "finished": datetime.now(timezone.utc).isoformat(),
                  "hosts": {"windows": {"python": sys.version.split()[0], "git": version(["git", "--version"]),
                                        "gh": version(["gh", "--version"])},
                            "wsl": {"distro": DISTRO, "git": version(wsl("git", "--version")),
                                    "python": version(wsl("python3", "--version")), "gh": version(wsl("gh", "--version"))}},
                  "skill_commit": version(["git", "-C", str(SKILL), "rev-parse", "HEAD"]),
                  "uncommitted_changes": version(["git", "-C", str(SKILL), "status", "--porcelain", "."]),
                  "cells": self.cells}
        (self.evidence / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline=chr(10))
        print(self.run_id, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(Run(parser.parse_args().evidence).execute())
