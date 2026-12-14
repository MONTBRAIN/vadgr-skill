"""Live e2e: what setup checks of a machine and of the documents repository. Run it on Windows with WSL.

It reads what lets this PC sleep, lock or wait for a login, from Windows and from WSL, and the environments of the real
documents repository, each against another read of the same fact. It runs setup of the WSL host while a process of Windows
holds the machine lock, in a `C:\\vadgr` that it makes and removes. And it takes the reference images of a workflow run from
a stand-in for `gh`, since no real run has made any. It changes no setting, and nothing on GitHub.

    python tests/e2e_setup_checks.py --evidence <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from commands.clones import remove_tree  # noqa: E402
from commands.identity import os_hostname  # noqa: E402
from commands.protections import ENVIRONMENTS, RECORDED  # noqa: E402
from ledger import lease as L  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.sessions import Sessions  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import host, host_map  # noqa: E402
from tests.e2e_setup import DOCS, PRODUCTS, SKILL, SKILL_REPO, STORE, Run, call, jq, to_wsl, wsl  # noqa: E402
from tests.pair_world import HOST, World, stand_in  # noqa: E402

CELLS, LOCKED = 6, Path("C:/vadgr")
PNG = b"\x89PNG\r\n\x1a\n"
NEEDS = """
import json, sys
sys.path.insert(0, sys.argv[1])
from commands import awake
from commands.machine_lock import host_platform
from commands.probes import run_tool
print(json.dumps({word: [[n.why, len(n.commands), n.by_hand] for n in awake.needs(run_tool, host_platform(), word == "by hand")]
                  for word in ("by itself", "by hand")}))
"""
ENVIRONMENT = """
import json, sys
sys.path.insert(0, sys.argv[1])
from commands.probes import run_tool
from commands.protections import Api, _environments
print(json.dumps(_environments(Api(run_tool), sys.argv[2], sys.argv[3])))
"""
HOLD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from commands.machine_lock import Holder, MachineLock
import os
assert MachineLock(Path(sys.argv[2]), Holder("vadgr-win-01", "e2e", "a build of Windows", "2026-12-13T00:00:00Z", os.getpid())).acquire(timeout_s=0)
print("held", flush=True)
time.sleep(600)
"""
GH = '''
import json, os, sys
here, args = os.path.dirname(os.path.abspath(__file__)), sys.argv[1:]
path = args[-1]
if args[:2] == ["api", "rate_limit"]:
    print(json.dumps({"resources": {"core": {"remaining": 5000, "reset": 9}}}))
elif path.endswith("/zip"):
    sys.stdout.buffer.write(open(os.path.join(here, "made.zip"), "rb").read())
else:
    state = json.load(open(os.path.join(here, "runs.json")))
    rows = {"workflow_runs": state["runs"]} if "/workflows/goldens.yml/runs?" in path else {"artifacts": state["artifacts"]} if "/artifacts?" in path else None
    print(f"HTTP/2.0 {200 if rows else 404} x\\nX-A: b\\n\\n" + json.dumps(rows or {}))
    sys.exit(0 if rows else 1)
'''


def registry(path: str, name: str) -> str | None:
    """One value, by the tool of the system and not by the script under test."""
    r = call(["reg", "query", path, "/v", name])
    found = re.search(rf"^\s+{re.escape(name)}\s+REG_\w+[ \t]*(.*)$", r.stdout, re.MULTILINE)
    return found.group(1).strip() if r.returncode == 0 and found else None


def on_mains(setting: str) -> int:
    """The value that Windows has for the machine on its charger, with no word of any language."""
    out = call(["powercfg", "/qh", "SCHEME_CURRENT", "SUB_SLEEP", setting]).stdout
    return int(re.findall(r"0x([0-9a-fA-F]{8})", out)[-2], 16)


class Checks(Run):
    def __init__(self, evidence: Path):
        super().__init__(evidence)
        self.evidence.rmdir()
        self.run_id = self.run_id.replace("setup-", "setup-checks-")
        self.evidence = evidence / self.run_id
        self.evidence.mkdir(parents=True)

    def execute(self) -> int:
        super().execute()
        return 0 if len(self.cells) == CELLS and all(c["result"] == "pass" for c in self.cells) else 1

    def asked(self, command: list[str]):
        r = call(command)
        self.texts.append(r.stdout + r.stderr)
        return json.loads(r.stdout)

    def run_cells(self) -> None:
        login, name = jq("user", ".login"), os_hostname("windows")
        self.this_pc()
        self.environments()
        self.lock(login, name)
        self.images()
        account = [login, name, os.environ["USERNAME"], registry(r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon", "DefaultUserName") or login]
        self.cell("SK6 privacy", "no login, machine name or account name in any output", {"values_shown": sum(a.lower() in t.lower() for a in account for t in self.texts)},
                  not any(a.lower() in t.lower() for a in account for t in self.texts))

    def this_pc(self) -> None:
        winlogon = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
        system, power = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System", r"HKLM\SOFTWARE\Policies\Microsoft\Power\PowerSettings"
        # Only the names of the values: one of them can be a password.
        names = call(["powershell.exe", "-NoProfile", "-Command", f"(Get-Item -LiteralPath 'Registry::{winlogon.replace('HKLM', 'HKEY_LOCAL_MACHINE')}').Property"]).stdout.split()
        user = registry(winlogon, "DefaultUserName") or ""
        logon = registry(winlogon, "AutoAdminLogon") == "1" and user.lower() == os.environ["USERNAME"].lower() \
            and (registry(winlogon, "DefaultDomainName") or ".").lower() in (".", os.environ["COMPUTERNAME"].lower()) and "AutoLogonCount" not in names
        own = {"sleeps": any(on_mains(s) != 0 for s in ("STANDBYIDLE", "HIBERNATEIDLE"))
               or any(registry(rf"{power}\{g}", "ACSettingIndex") not in (None, "0x0") for g in ("29f6c1db-86da-48c5-9fdb-f2b67b1f44da", "9d7815a6-7ee4-497e-8888-515a05f02364")),
               "locks": any(registry(key, "SCRNSAVE.EXE") for key in (r"HKCU\Control Panel\Desktop", r"HKCU\Software\Policies\Microsoft\Windows\Control Panel\Desktop"))
               or registry(system, "InactivityTimeoutSecs") not in (None, "0x0"),
               "waits_for_a_login": not logon or any((registry(key, name) or "").strip(" \0") for key in (winlogon, system) for name in ("LegalNoticeCaption", "LegalNoticeText")),
               "password_in_clear": "DefaultPassword" in names}
        here = self.asked([sys.executable, "-B", "-c", NEEDS, str(SKILL)])
        there = self.asked(wsl("python3", "-B", "-c", NEEDS, to_wsl(SKILL)))
        kinds = {word: sorted({why.partition(":")[0] for why, _, _ in rows}) for word, rows in here.items()}
        always = {k for k, on in (("sleep", own["sleeps"]), ("lock", own["locks"]), ("login", own["password_in_clear"])) if on}
        self.cell("SK1 what lets this PC stop, on Windows", "a need of each kind exactly where another read of the same settings finds one, and the login is no need once the owner said so",
                  {"read_another_way": own, "needs": here}, kinds["by hand"] == sorted(always)
                  and kinds["by itself"] == sorted(always | ({"login"} if own["waits_for_a_login"] else set())))
        self.cell("SK2 the same from WSL", "the same needs, each one by hand with no command, and each says where to put it right",
                  {"needs": there}, there == {word: [[f"{why}; run setup of the Windows host of this machine", 0, True] for why, _, _ in rows] for word, rows in here.items()})

    def environments(self) -> None:
        branch, facts = jq(f"repos/{DOCS}", ".default_branch"), {}
        for name in ENVIRONMENTS:
            facts[name] = {"branches": jq(f"repos/{DOCS}/environments/{name}/deployment-branch-policies", "[.branch_policies[].name]"),
                           "secrets": int(jq(f"repos/{DOCS}/environments/{name}/secrets", ".total_count"))}
        reasons = self.asked([sys.executable, "-B", "-c", ENVIRONMENT, str(SKILL), DOCS, branch])
        bad = [name for name, f in facts.items() if f["branches"] != json.dumps([branch]) or f["secrets"] == 0]
        self.cell("SK3 the four environments", "a reason for each environment that another read finds open or without a secret, and for no other",
                  {"read_another_way": facts, "reasons": reasons},
                  len(facts) == 4 and all(any(f" {name} " in f" {r} " for r in reasons) == (name in bad) for name in facts))

    def lock(self, login: str, name: str) -> None:
        wsl_name = call(wsl("cat", "/etc/hostname"), check=True).stdout.strip()
        self.control({"hosts.json": host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099), hostname=name),
                                              host("vadgr-wsl-01", "m1", "wsl", (20100, 20199), hostname=wsl_name)]),
                      "authority/settings.json": {"schema": 1, "owner": login, "docs": DOCS, "store": STORE, "skill": SKILL_REPO,
                                                  # No plan: a setup that went past the lock would stop at step 2, before it makes anything.
                                                  "products": PRODUCTS, "recorded": {k: "2026-11-30" for k in RECORDED}}})
        if LOCKED.exists():
            raise SystemExit("this machine has a C:\\vadgr: the lock was not tried")
        first, holder = self.setup("wsl"), None
        try:
            LOCKED.mkdir()
            holder = subprocess.Popen([sys.executable, "-B", "-c", HOLD, str(SKILL), str(LOCKED)], stdout=subprocess.PIPE, text=True)
            held = holder.stdout.readline().strip() == "held"
            second = self.setup("wsl")
        finally:
            if holder is not None:
                holder.kill()
                holder.wait()
            if LOCKED.exists():
                remove_tree(LOCKED)
        made = call(wsl("test", "-e", self.wsl_home)).returncode == 0
        self.cell("SK4 setup of a WSL host takes the lock of Windows", "with no C:\\vadgr it says to run setup of the Windows host first, and while a process of Windows holds "
                  "the lock it names that process; each time exit 1, no step and no home",
                  {"no_folder": first, "held": held, "second": second, "home": made, "folder_left": LOCKED.exists()},
                  held and first["exit"] == second["exit"] == 1 and len(first["steps"]) == len(second["steps"]) == 1 and "setup of the Windows host" in " ".join(first["steps"])
                  and "a build of Windows of vadgr-win-01" in " ".join(second["steps"]) and not made and not LOCKED.exists())

    def images(self) -> None:
        w = World("vadgr-goldens-", supervisor_cycle_s=1, lease_renewal_interval_s=3)
        upstream, fork, state, left = w.work / "ORG" / "vadgr-mobile.git", w.work / "bot" / "vadgr-mobile.git", State(w.home), -1

        def ran(script: str, *a: str) -> dict:
            got = w.run(str(SKILL / script), *a, "--nonce", state.read_text("nonce") or "", "--token", state.read_text("main-token") or "", "--home", str(w.home))
            try:
                return {"exit": got["exit"], **json.loads(got["out"])}
            except ValueError:
                return got

        try:
            stand_in(w.bin, "gh", GH)
            w.owner_writes("hosts.json", json.dumps(host_map([host(HOST, "m1", "windows", (20000, 20099))])))
            for bare in (upstream, fork):
                bare.parent.mkdir()
                w.git(w.work, "init", "-q", "--bare", "-b", "main", str(bare))
            seed = w.work / "seed"
            w.git(w.work, "init", "-q", "-b", "main", str(seed))
            for a in (("config", "user.name", "s"), ("config", "user.email", "s@vadgr.invalid"), ("config", "commit.gpgsign", "false")):
                w.git(seed, *a)
            (seed / "test" / "golden" / "goldens").mkdir(parents=True)
            for image in ("home", "gone"):
                (seed / "test" / "golden" / "goldens" / f"{image}.png").write_bytes(PNG + b"old")
            w.git(seed, "add", "-A")
            w.git(seed, "commit", "-q", "-m", "seed")
            w.git(seed, "push", "-q", upstream.as_uri(), "main")
            product = w.home / "repos" / "vadgr-mobile"
            w.git(w.work, "clone", "-q", fork.as_uri(), str(product))
            w.git(product, "remote", "add", "upstream", upstream.as_uri())
            write_config(w.home, Config(w.remote.as_uri(), "control", [Clone("skill", w.docs.as_uri(), None), Clone("repos/vadgr-mobile", fork.as_uri(), upstream.as_uri())],
                                        "", w.storage.as_uri()))
            L.conductor_record(w.ledger, "assignment", {"item": "item-1", "host": HOST, "epoch": 1, "repos": ["ORG/vadgr-mobile"], "phase": 0, "iteration": 14,
                                                        "repo": "ORG/vadgr-mobile", "minor": "0.9.9"})
            w.run(str(SKILL / "commands" / "resume.py"), "--home", str(w.home))
            up = w.until(lambda: bool(state.read_text("main-token")) and Sessions(w.home, w.platform, state.read_text("nonce"), None).live_main() is not None, 300)
            if not up:
                raise SystemExit("no session started: " + w.hidden(w.alive()))
            sessions = Sessions(w.home, w.platform, state.read_text("nonce"), None)
            sessions._put(replace(sessions.live_main(), process=machine.Process.me(w.platform)))
            ran("gates/items.py", "plan", "--item", "item-1", "--epoch", "1")
            opened = ran("supervisor/work.py", "open", "--repo", "vadgr-mobile", "--item", "item-1", "--epoch", "1", "--branch", "screens")
            tree, key = Path(opened.get("path", w.work / "none")), opened.get("key", "")
            w.git(tree, "commit", "-q", "--allow-empty", "-m", "feat: screens")
            head = w.git(tree, "rev-parse", "HEAD")
            packed = io.BytesIO()
            with zipfile.ZipFile(packed, "w") as z:
                for entry, data in (("goldens/home.png", PNG + b"new"), ("goldens/more.png", PNG + b"more"), ("screens_test.dart", b"code"), ("goldens/../../../../out.png", PNG)):
                    z.writestr(entry, data)
            (w.bin / "made.zip").write_bytes(packed.getvalue())
            real = "sha256:" + hashlib.sha256(packed.getvalue()).hexdigest()

            def take(digest: str, of: str) -> dict:
                (w.bin / "runs.json").write_text(json.dumps({
                    "runs": [{"id": 7, "head_sha": of, "status": "completed", "conclusion": "success"}],
                    "artifacts": [{"id": 70, "name": "goldens", "expired": False, "digest": digest, "size_in_bytes": len(packed.getvalue())}]}))
                return ran("gates/goldens.py", "take", "--key", key)

            other, torn = take(real, "0" * 40), take("sha256:" + "0" * 64, head)
            clean = w.git(tree, "status", "--porcelain")
            good = take(real, head)
            folder = tree / "test" / "golden" / "goldens"
            found = {p.relative_to(tree).as_posix(): p.read_bytes().removeprefix(PNG).decode() for p in tree.rglob("*.png")}
            self.cell("SK5 the images of the goldens workflow", "a run of another head and a zip with another hash are refused and change nothing; then the images of the zip are in the "
                      "worktree, the code in the zip is not, no entry leaves the folder, and the one that the zip does not hold is named",
                      {"up": up, "other_head": other, "other_hash": torn, "after_refusals": clean, "taken": good, "images": found, "left_in_home": len(list(w.home.glob("goldens-*")))},
                      up and "no successful run" in other.get("why", "") and "digest" in torn.get("why", "") and clean == "" and good.get("result") == "taken"
                      and found == {f"test/golden/goldens/{n}.png": t for n, t in (("home", "new"), ("more", "more"), ("gone", "old"))}
                      and good["not_in_the_artifact"] == ["goldens/gone.png"] and not list(tree.rglob("*.dart")) and folder.is_dir()
                      and not list(w.work.rglob("out.png")) and not list(w.home.glob("goldens-*")))
        finally:
            left = w.end()
        if left:
            raise SystemExit(f"{left} processes of the supervisor are left")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", required=True, type=Path)
    sys.exit(Checks(parser.parse_args().evidence).execute())
