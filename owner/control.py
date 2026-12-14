"""One commit on the control branch, made from its fetched tip in a temporary index, so
no file of the owner's checkout changes. Refused in the account of a host."""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

from commands.probes import run_tool
from ledger import gitcmd
from supervisor.alive import STAMP

_TIMEOUT_S = 120
_REF = "refs/vadgr-owner/control"
DONE, REFUSED, UNREADABLE = 0, 1, 7


def host_homes() -> list[Path]:
    return [Path(r"C:\vadgr"), Path.home() / "vadgr"] if os.name == "nt" else [Path.home() / "vadgr"]


_PERSON = re.compile(r"\AS-1-5-21(-[0-9]+)+\Z")
_ASK_SIDS = ("[IO.File]::GetAccessControl('%s').GetOwner([Security.Principal.SecurityIdentifier]).Value;"
             "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value")


def _sids(path: Path) -> list[str]:
    """Who owns that file, and who asks."""
    name = str(path).replace("'", "''")
    return run_tool(["powershell", "-NoProfile", "-NonInteractive", "-Command", _ASK_SIDS % name], _TIMEOUT_S).out.split()


def of_another(path: Path) -> bool:
    """Whether another person's account wrote that file. What cannot be read, or is of no person, is not."""
    try:
        if os.name != "nt":
            return path.stat().st_uid not in (0, os.getuid())          # root is no person
        sids = _sids(path)
    except OSError:
        return False
    return len(sids) == 2 and sids[0] != sids[1] and all(_PERSON.match(sid) for sid in sids)


def _whose(home: Path) -> Path:
    stamp = home / "supervisor" / STAMP
    return stamp if stamp.exists() else home / "host.json"


class Control:
    def __init__(self, clone: Path, branch: str):
        self._clone, self._branch = Path(clone), branch

    def _git(self, *args: str, **kw):
        return gitcmd.run(self._clone, *args, timeout=_TIMEOUT_S, **kw)

    def open(self) -> int:
        """Fetches. 0, or the exit code of the command."""
        # The owner's PC can carry a host of another account. An agent must not reach these from its own.
        # Setup can run elevated, so the file that says whose host it is is one that its supervisor writes, once it has run.
        if any((home / "host.json").exists() and not of_another(_whose(home)) for home in host_homes()):
            print("this is the account of a host, and the owner's commands never run in one", file=sys.stderr)
            return REFUSED
        try:
            self._git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
                      f"+refs/heads/{self._branch}:{_REF}")
            return DONE
        except gitcmd.GitError as exc:
            print(f"the control branch cannot be read: {exc}", file=sys.stderr)
            return UNREADABLE

    def read(self, name: str) -> str | None:
        shown = self._git("show", f"{_REF}:{name}", check=False)
        return shown.stdout if shown.returncode == 0 else None

    def write(self, name: str, text: str | None, why: str) -> int:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
                self._git("read-tree", _REF, env=index)
                if text is None:
                    self._git("update-index", "--force-remove", name, env=index)
                else:
                    path = Path(tmp) / "text"
                    path.write_text(text, encoding="utf-8", newline="\n")
                    blob = self._git("hash-object", "-w", "--no-filters", str(path)).stdout.strip()
                    self._git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=index)
                tree = self._git("write-tree", env=index).stdout.strip()
            commit = self._git("commit-tree", tree, "-p", _REF, "-m", why).stdout.strip()
            self._git("push", "-q", "origin", f"{commit}:refs/heads/{self._branch}")
            return DONE
        except gitcmd.GitError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return REFUSED
