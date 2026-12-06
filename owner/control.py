"""One commit on the control branch, made from its fetched tip in a temporary index, so
no file of the owner's checkout changes. Refused on a host."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from ledger import gitcmd

_TIMEOUT_S = 120
_REF = "refs/vadgr-owner/control"
DONE, REFUSED, UNREADABLE = 0, 1, 7


def host_homes() -> list[Path]:
    return [Path(r"C:\vadgr"), Path.home() / "vadgr"] if os.name == "nt" else [Path.home() / "vadgr"]


class Control:
    def __init__(self, clone: Path, branch: str):
        self._clone, self._branch = Path(clone), branch

    def _git(self, *args: str, **kw):
        return gitcmd.run(self._clone, *args, timeout=_TIMEOUT_S, **kw)

    def open(self) -> int:
        """Fetches. 0, or the exit code of the command."""
        if any((home / "host.json").exists() for home in host_homes()):
            print("this machine is a host, and the owner's commands never run on one", file=sys.stderr)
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
