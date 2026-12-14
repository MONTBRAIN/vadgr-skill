"""A host with real pairs in a temporary home, for the live runs: a local bare ledger and
control branch, a repository with commits of this skill, and a stand-in agent tool on
PATH whose sessions do nothing."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
if str(SKILL) not in sys.path:
    sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from ledger.records import Lease  # noqa: E402
from ledger.store import Ledger  # noqa: E402
from tests.set_one import full_constants  # noqa: E402
from supervisor import machine  # noqa: E402
from supervisor.loop import holder  # noqa: E402
from supervisor.pairs import PairStore, SkillClone  # noqa: E402
from supervisor.process import Clone, Config, write_config  # noqa: E402
from supervisor.state import State  # noqa: E402
from tests.control_support import VERSION_ONE  # noqa: E402

HOST = "vadgr-win-01"
STAND_IN = '''
import json, os, sys
book = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions.json")
rows = json.load(open(book)) if os.path.exists(book) else []
args = sys.argv[1:]
if args[:2] == ["agents", "--json"]:
    print(json.dumps([r for r in rows if r["live"] or "--all" in args]))
elif args[:1] == ["--bg"]:
    sid = f"{len(rows) + 0xa0b0c0d0:08x}"
    rows.append({"id": sid, "cwd": os.getcwd(), "kind": "background", "sessionId": "u" + sid, "state": "working",
                 "live": True, "prompt": args[-1]})
    json.dump(rows, open(book, "w"))
    print("backgrounded - " + sid)
elif args[:1] == ["stop"]:
    for r in rows:
        if r["id"] == args[1]:
            r["live"], r["state"] = False, "done"
    json.dump(rows, open(book, "w"))
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True}))
'''


def head() -> tuple[str, str]:
    """This build, or no run: a run that cannot name its build is not a result."""
    def here(*a: str) -> str:
        return subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, text=True, check=True).stdout.strip()
    return here("rev-parse", "HEAD"), here("status", "--porcelain", ".")


def stand_in(folder: Path, name: str, source: str) -> None:
    """A tool of that name whose code is `source`, in a folder that is on the PATH."""
    script = folder / f"{name}.py"
    script.write_text(source, encoding="utf-8", newline="\n")
    if os.name != "nt":
        (folder / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/{name}.py" "$@"\n')
        (folder / name).chmod(0o755)
        return
    # The launcher that pip gives each tool, since a .cmd file cuts an argument at its first line break.
    from pip._vendor import distlib
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w") as z:
        z.writestr("__main__.py", f'import runpy, sys\nsys.argv[0] = r"{script}"\nrunpy.run_path(sys.argv[0], run_name="__main__")\n')
    launcher = (Path(distlib.__file__).parent / "t64.exe").read_bytes()
    (folder / f"{name}.exe").write_bytes(launcher + f'#!"{sys.executable}"\n'.encode() + made.getvalue())


class World:
    def __init__(self, prefix: str, **constants):
        self.packed = subprocess.run(["git", "-C", str(SKILL), "-c", "core.autocrlf=false", "archive", "--format=zip",
                                      "HEAD", "."], capture_output=True, check=True).stdout
        self.work, self.platform = Path(tempfile.mkdtemp(prefix=prefix)), host_platform()
        self.remote, self.docs, self.source = (self.work / n for n in ("remote.git", "docs.git", "source"))
        self.storage = self.work / "store.git"       # the snapshot store, where every heartbeat goes
        self.home, self.owner, self.bin = (self.work / n for n in ("home", "owner", "bin"))
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        self.seen: list = []
        for folder in (self.home, self.bin, self.source):
            folder.mkdir(parents=True)
        (self.bin / "stand_in.py").write_text(STAND_IN, encoding="utf-8", newline="\n")
        if self.platform == "windows":
            (self.bin / "claude.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n')
        else:
            (self.bin / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/stand_in.py" "$@"\n')
            (self.bin / "claude").chmod(0o755)
        for bare in (self.remote, self.docs, self.storage):
            self.git(self.work, "init", "-q", "--bare", "-b", "main", str(bare))
        for repo, branch, url in ((self.owner, "control", self.remote), (self.source, "main", self.docs)):
            self.git(self.work, "init", "-q", "-b", branch, str(repo))
            for a in (("config", "user.name", "e2e"), ("config", "user.email", "e2e@vadgr.invalid"),
                      ("config", "commit.gpgsign", "false"), ("config", "core.autocrlf", "false"),
                      ("remote", "add", "origin", url.as_uri())):
                self.git(repo, *a)
        zipfile.ZipFile(io.BytesIO(self.packed)).extractall(self.source)
        self.one = self.commit("one", lambda skill: None)
        self.git(self.work, "clone", "-q", self.docs.as_uri(), str(self.home / "skill"))
        self.clone = SkillClone(self.home / "skill")
        self.store = PairStore(self.home, self.clone)
        self.owner_writes("hosts.json", json.dumps(VERSION_ONE))
        self.owner_writes("constants.json", json.dumps({**full_constants(), **constants}))
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": HOST}), encoding="utf-8")
        (self.home / "enabled").write_text("{}")
        write_config(self.home, Config(self.remote.as_uri(), "control", [Clone("skill", self.docs.as_uri(), None)],
                                       store_url=self.storage.as_uri()))
        self.ledger = Ledger(self.home / "ledger", HOST, self.remote.as_uri(), lock_path=self.home / "ledger.lock")
        self.ledger.create_or_join(Lease(HOST, 1, 0, 900))
        self.install(self.one)

    def git(self, cwd: Path, *a: str) -> str:
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr}")      # a failed read is no answer
        return r.stdout.strip()

    def commit(self, name: str, change) -> str:
        change(self.source)
        self.git(self.source, "add", "-A")
        self.git(self.source, "commit", "-q", "--allow-empty", "-m", name)
        self.git(self.source, "push", "-q", "origin", "HEAD:refs/heads/main")
        return self.git(self.source, "rev-parse", "HEAD")

    def install(self, commit: str) -> None:
        why = self.clone.fetch() or self.store.build(commit)
        if why is not None:
            raise RuntimeError(why)
        self.store.install(commit)

    def owner_writes(self, name: str, text: str) -> None:
        (self.owner / name).parent.mkdir(parents=True, exist_ok=True)
        (self.owner / name).write_text(text)
        self.git(self.owner, "add", "-A")
        self.git(self.owner, "commit", "-q", "-m", name)
        self.git(self.owner, "push", "-q", "origin", "control")

    def run(self, *a: str, timeout: float = 400) -> dict:
        r = subprocess.run([sys.executable, *a], cwd=self.work, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=self.env)
        return {"exit": r.returncode, "out": r.stdout.strip(), "err": r.stderr[-400:]}

    def alive(self) -> dict:
        return State(self.home).read("alive") or {}

    def holder(self):
        named = holder(self.home)
        if named is not None and named not in self.seen:
            self.seen.append(named)
        return named

    def lives(self) -> bool:
        named = self.holder()
        return named is not None and named.alive(self.platform)

    def sessions(self) -> list[dict]:
        try:
            return json.loads((self.bin / "sessions.json").read_text())
        except (OSError, ValueError):
            return []

    def recorded(self, kind: str) -> list[dict]:
        return [r.body for r in self.ledger.records(HOST) if r.kind == kind]

    def until(self, test, limit_s: float) -> bool:
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            self.holder()
            if test():
                return True
            time.sleep(0.3)
        return False

    def running(self, commit: str) -> bool:
        a, named = self.alive(), self.holder()
        return (a.get("copy") == commit and a.get("phase") == "running" and named is not None and named.alive(self.platform)
                and a.get("pid") == named.pid)

    def end(self) -> int:
        """Every supervisor seen is ended, and the folder removed. How many live on."""
        self.holder()
        for process in self.seen:
            if process.pid != os.getpid():
                machine.end(process, self.platform)
        left = [p for p in self.seen if p.pid != os.getpid() and p.alive(self.platform)]
        time.sleep(1)
        remove_tree(self.work)
        return len(left)

    def hidden(self, result: dict) -> str:
        text = json.dumps(result, indent=2)
        for path in (str(self.work), self.work.as_posix()):
            text = text.replace(json.dumps(path)[1:-1], "<work>")
        return text.replace(json.dumps(os.path.expanduser("~"))[1:-1], "<user>") + "\n"
