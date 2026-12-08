"""The qualified head: the product tree without its evidence and its runbooks."""

from __future__ import annotations

import tarfile
import tempfile
from pathlib import Path

from ledger import gitcmd
from verify import cells
from verify.cells import OUTSIDE

_TIMEOUT_S = 300


def _git(tree: Path, *args: str) -> list[str]:
    return [part for part in gitcmd.run(tree, *args, timeout=_TIMEOUT_S).stdout.split("\0") if part]


def qualified(tree: Path, head: str) -> str:
    return cells.qualified(_git(tree, "ls-tree", "-r", "-z", head))


def holds(tree: Path, head: str, commit: str) -> bool:
    """Whether head holds commit; a commit that is not here is not held."""
    return gitcmd.run(tree, "merge-base", "--is-ancestor", commit, head, timeout=_TIMEOUT_S, check=False).returncode == 0


def changed(tree: Path, old: str, new: str) -> list[str]:
    return [path for path in _git(tree, "diff", "--name-only", "-z", "--no-renames", old, new) if not path.startswith(OUTSIDE)]


def blobs(tree: Path, head: str, folder: str) -> dict[str, str]:
    """The git blob id of each file that that commit has in that folder, by its path. No file is read."""
    found = {}
    for row in _git(tree, "ls-tree", "-r", "-z", head, "--", folder):
        meta, _, path = row.partition("\t")
        _, kind, blob = meta.split()
        if kind == "blob":
            found[path] = blob
    return found


def export(tree: Path, head: str, folder: Path) -> None:
    """The product alone: no repository, no runbook and no evidence."""
    with tempfile.TemporaryDirectory(prefix="vadgr-export-") as temp:
        packed = Path(temp) / "tree.tar"
        gitcmd.run(tree, "-c", "core.autocrlf=false", "archive", "--format=tar", "-o", str(packed), head, timeout=_TIMEOUT_S)
        with tarfile.open(packed) as tar:
            tar.extractall(folder, [m for m in tar.getmembers() if not f"{m.name}/".startswith(OUTSIDE)], filter="data")
