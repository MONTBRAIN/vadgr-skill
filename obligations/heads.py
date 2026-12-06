"""The qualified head: the product tree without its evidence and its runbooks."""

from __future__ import annotations

import hashlib
import tarfile
import tempfile
from pathlib import Path

from ledger import gitcmd
from supervisor.scan import read_blobs

_TIMEOUT_S = 300
_OUTSIDE = ("E2E/", "e2e_evidence/")


def _git(tree: Path, *args: str) -> list[str]:
    return [part for part in gitcmd.run(tree, *args, timeout=_TIMEOUT_S).stdout.split("\0") if part]


def qualified(tree: Path, head: str) -> str:
    rows = [row for row in _git(tree, "ls-tree", "-r", "-z", head) if not row.partition("\t")[2].startswith(_OUTSIDE)]
    return hashlib.sha256("\0".join(rows).encode("utf-8", "surrogateescape")).hexdigest()


def holds(tree: Path, head: str, commit: str) -> bool:
    """Whether head holds commit; a commit that is not here is not held."""
    return gitcmd.run(tree, "merge-base", "--is-ancestor", commit, head, timeout=_TIMEOUT_S, check=False).returncode == 0


def changed(tree: Path, old: str, new: str) -> list[str]:
    return [path for path in _git(tree, "diff", "--name-only", "-z", "--no-renames", old, new) if not path.startswith(_OUTSIDE)]


def hashes(tree: Path, head: str, folder: str) -> set[str]:
    """The hash of each file that that commit has in that folder."""
    blobs = [row.partition("\t")[0].split()[2] for row in _git(tree, "ls-tree", "-r", "-z", head, "--", folder)]
    return {hashlib.sha256(data).hexdigest() for data in read_blobs(tree, blobs)} if blobs else set()


def export(tree: Path, head: str, folder: Path) -> None:
    """The product alone: no repository, no runbook and no evidence."""
    with tempfile.TemporaryDirectory(prefix="vadgr-export-") as temp:
        packed = Path(temp) / "tree.tar"
        gitcmd.run(tree, "-c", "core.autocrlf=false", "archive", "--format=tar", "-o", str(packed), head, timeout=_TIMEOUT_S)
        with tarfile.open(packed) as tar:
            tar.extractall(folder, [m for m in tar.getmembers() if not f"{m.name}/".startswith(_OUTSIDE)], filter="data")
