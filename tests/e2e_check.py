"""Live e2e: `setup --check` on the Windows host and the WSL host with a home that setup never made,
and `network --host`, against a local control branch that names this machine, the real GitHub
repositories, the real tools and the real tailnet. Each fact is read again another way. Nothing is
installed, joined or made, and nothing is changed on GitHub. Step 2 asks Fable one word on each host.

    python tests/e2e_check.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from commands import toolchain  # noqa: E402
from commands.identity import os_hostname  # noqa: E402
from commands.protections import RECORDED  # noqa: E402
from ledger.control import validate_hosts  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.e2e_setup import DOCS, PRODUCTS, SKILL, SKILL_REPO, STORE, Run, call, jq, wsl  # noqa: E402

CELLS = 7


class Check(Run):
    def __init__(self, evidence: Path):
        super().__init__(evidence)
        self.evidence.rmdir()
        self.run_id = self.run_id.replace("setup-", "check-")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)

    def execute(self) -> int:
        super().execute()
        return 0 if len(self.cells) == CELLS and all(c["result"] == "pass" for c in self.cells) else 1

    def machine(self) -> dict:
        """What a setup would change on this machine, as the systems themselves tell it."""
        settings = Path.home() / ".claude" / "settings.json"
        tasks = call(["schtasks", "/Query", "/FO", "CSV", "/NH"]).stdout.splitlines()
        there = json.loads(call(["tailscale", "status", "--json"]).stdout)
        programs = r"C:\Program Files", r"C:\Program Files (x86)", str(Path(os.environ["LOCALAPPDATA"]) / "Programs")
        return {"tasks": sorted({line.split(",")[0] for line in tasks}), "tailnet": [there["BackendState"], there["Self"]["ID"]],
                "programs": sorted(str(p) for root in programs for p in Path(root).iterdir()),
                "settings": hashlib.sha256(settings.read_bytes()).hexdigest() if settings.exists() else "",
                "home": (self.work / "home").exists(),
                "wsl_home": call(wsl("test", "-e", self.wsl_home)).returncode == 0,
                "wsl_settings": call(wsl("sh", "-c", "sha256sum ~/.claude/settings.json 2>&1 | cut -c1-64")).stdout,
                "wsl_packages": call(wsl("sh", "-c", "dpkg -l | sha256sum")).stdout}

    @staticmethod
    def step(got: dict, number: int) -> str:
        return next((s.rpartition(" ")[2] for s in got["steps"] if s.startswith(f"{number} ")), "")

    def network(self, name: str, *extra: str) -> dict:
        script, clone = SKILL / "commands" / "network.py", self.work / "clone-windows"
        r = call([sys.executable, str(script), "--clone", str(clone), "--host", name, *extra])
        self.texts.append(r.stdout + r.stderr)
        return {"exit": r.returncode, "lines": r.stdout.splitlines()}

    def run_cells(self) -> None:
        github, machine = self.fingerprint(), self.machine()
        win_name, login = os_hostname("windows"), jq("user", ".login")
        wsl_name = call(wsl("cat", "/etc/hostname"), check=True).stdout.strip()
        there = json.loads(call(["tailscale", "status", "--json"]).stdout)["Self"]["HostName"]
        obj = host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099), hostname=win_name),
                        host("vadgr-wsl-01", "m1", "wsl", (20100, 20199), hostname=wsl_name),
                        host("vadgr-macos-01", "m2", "macos", (20000, 20099), hostname="vadgr-absent-e2e")])
        assert validate_hosts(obj) == [], validate_hosts(obj)
        self.control({"hosts.json": obj, "authority/ceiling.json": {"schema": 1, "ceiling": "L2", "frozen": False},
                      "authority/settings.json": {"schema": 1, "owner": login, "docs": DOCS, "store": STORE, "skill": SKILL_REPO,
                                                  "products": PRODUCTS, "recorded": {k: "2026-11-30" for k in RECORDED},
                                                  "plan": {"name": "team", "renews": "2099-01-01"}}})

        got = self.setup("windows", "--check")
        self.cell("CK1 every step is read on Windows", "ten steps, and exit 1, where setup stops at step 2",
                  {"exit": got["exit"], "steps": got["steps"], "count": len(got["reasons"])},
                  got["exit"] == 1 and [int(s.partition(" ")[0]) for s in got["steps"]] == list(range(1, 11)))

        facts = self.expected()
        wrong = [w for w, must in facts if must != any(r.startswith(w) for r in got["reasons"])]
        self.cell("CK2 each reason of GitHub against an independent read", "as setup itself says them",
                  {"facts": len(facts), "missing_now": sum(m for _, m in facts), "disagree": wrong},
                  not wrong and sum(m for _, m in facts) > 10)

        said = "\n".join(got["reasons"])
        wanted = ["host.json is not there", "no pair of the supervisor and the skill is installed", "the launcher is not there",
                  "the skill is not linked", "the revival unit is not there", "the ledger of this host has no setup record",
                  "this host is not admitted", "the clone of the ledger is not there", "the supervisor's config is not the one"]
        absent = []
        for tool in toolchain.TOOLS:
            if "windows" in tool.platforms:
                command = [part.replace("{home}", (self.work / "home").as_posix()) for part in tool.check["windows"]]
                if shutil.which(command[0]) is None:
                    absent.append(tool.name)
        self.cell("CK3 what setup has still to make is named", "each thing that is not there, and each tool that is on no path",
                  {"missing_words": [w for w in wanted if w not in said], "tools_on_no_path": absent,
                   "tailnet_step": self.step(got, 3), "own_name_matches": there.lower() == win_name.lower()},
                  all(w in said for w in wanted) and all(f"{name} is not installed" in said for name in absent)
                  and (self.step(got, 3) == "pass") == (there.lower() == win_name.lower()))

        inside = self.setup("wsl", "--check")
        of_github = lambda r: [x for x in r["reasons"] if x.startswith("MONTBRAIN/")]  # noqa: E731
        self.cell("CK4 every step is read in WSL", "ten steps, exit 1, and GitHub gives the same reasons",
                  {"exit": inside["exit"], "steps": inside["steps"], "same_github_reasons": of_github(inside) == of_github(got),
                   "stderr": inside["stderr"]},
                  inside["exit"] == 1 and len(inside["steps"]) == 10 and of_github(inside) == of_github(got))

        clone = self.work / "clone-windows"
        Ledger(self.work / "ledger", "vadgr-win-01", self.remote.as_uri()).create_or_join(Lease("vadgr-win-01", 1, 0, 900))
        here, away, nobody = self.network("win-01"), self.network("vadgr-macos-01"), self.network("linux-01")
        assert clone.exists()
        logged = call(["gh", "api", "user", "--jq", ".login"]).stdout.strip().lower() == obj["machine_account"].lower()
        self.cell("CK5 one host", "this one with its reasons whole, one that is on no tailnet, and a name that is no host",
                  {"here": here, "away": away, "nobody": nobody},
                  here["exit"] == 0 and here["lines"][:1] == ["vadgr-win-01, windows on m1"] and "conductor #1" in here["lines"]
                  and ("github pass" in here["lines"]) == logged
                  and (logged or "github fail: the login is not the machine account" in " ".join(here["lines"]))
                  and away["exit"] == 0 and "not on tailnet" in away["lines"] and nobody["exit"] == 1
                  and all(len(line) <= 40 for r in (here, away, nobody) for line in r["lines"]))

        after = self.machine()
        self.cell("CK6 this machine is as it was", "no home, task, program, package, tailnet login or setting of the agent tool is new",
                  {"changed": [k for k in machine if machine[k] != after[k]], "home": after["home"], "wsl_home": after["wsl_home"]},
                  machine == after and not after["home"] and not after["wsl_home"])

        account = json.loads(call([shutil.which("claude"), "auth", "status", "--json"]).stdout)
        private = [str(account[k]) for k in ("email", "orgName", "orgId") if account.get(k)] + [login, win_name, wsl_name]
        leaked = sum(p.lower() in t.lower() for p in private for t in self.texts)
        self.cell("CK7 privacy and no change", "no login, email, organisation or machine name in any output, and GitHub is as it was",
                  {"values_shown": leaked, "github_unchanged": github == self.fingerprint()},
                  leaked == 0 and github == self.fingerprint())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(Check(parser.parse_args().evidence).execute())
