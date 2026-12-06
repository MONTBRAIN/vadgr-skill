"""The rebuild of one worktree after a power cut: the newest certain commit, and
the snapshot's changes that no later commit touched."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ledger import gitcmd

_TIMEOUT_S = 300


@dataclass(frozen=True)
class Reapplied:
    applied: list[str]           # the snapshot's version is in the worktree
    kept_aside: list[str]        # a later commit touched it: the committed one won
    unchanged: list[str]         # both versions are the same


def _git(path: Path, *args: str, check: bool = True):
    return gitcmd.run(Path(path), *args, timeout=_TIMEOUT_S, check=check)


def newest_of(repo: Path, commits: list[str | None]) -> str | None:
    """The one commit that all the others are ancestors of. None when they are
    not on one line of history, or when one of them is unknown."""
    known = list(dict.fromkeys(c for c in commits if c is not None))
    for tip in known:
        if all(_git(repo, "merge-base", "--is-ancestor", c, tip, check=False).returncode == 0 for c in known):
            return tip
    return None


def _changed(path: Path, old: str, new: str) -> dict[str, str | None]:
    """Each path that differs, with its object in `new`, or None where it is gone."""
    raw = _git(path, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", old, new).stdout
    parts, out = raw.split("\0"), {}
    for meta, name in zip(parts[::2], parts[1::2]):
        _, _, _, blob, status = meta.lstrip(":").split()
        out[name] = None if status == "D" else blob
    return out


def _object(path: Path, commit: str, name: str) -> str | None:
    found = _git(path, "rev-parse", "--verify", "--quiet", f"{commit}:{name}", check=False)
    return found.stdout.strip() if found.returncode == 0 else None


def reapply(path: Path, base: str, snapshot: str, aside: Path) -> Reapplied:
    """In a fresh worktree at `base`. Whole files only: a merge of a torn file
    would look reasonable."""
    path, aside = Path(path), Path(aside)
    parent = _git(path, "rev-parse", "--verify", f"{snapshot}^").stdout.strip()
    if _git(path, "merge-base", "--is-ancestor", parent, base, check=False).returncode != 0:
        raise ValueError("the base does not come from the snapshot's parent")
    if _git(path, "rev-parse", "HEAD").stdout.strip() != base:
        raise ValueError("the worktree is not at the base")
    wanted, later = _changed(path, parent, snapshot), _changed(path, parent, base)
    applied, kept, unchanged = [], [], []
    for name, blob in wanted.items():
        if name not in later:
            applied.append(name)
        elif _object(path, base, name) == blob:
            unchanged.append(name)
        else:
            kept.append(name)
    allowed = set(applied)
    dirty = _git(path, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames").stdout.split("\0")
    if any(entry[3:] not in allowed for entry in dirty if entry):
        raise ValueError("the worktree is not clean")
    for name in applied:
        target = path / name
        if wanted[name] is None:
            target.unlink(missing_ok=True)
        else:
            # The worktree alone, and not its index.
            _git(path, "restore", f"--source={snapshot}", "--worktree", "--", f":(literal){name}")
    for name in kept:
        if wanted[name] is not None:
            _write(path, snapshot, name, aside / name)
    return Reapplied(applied, kept, unchanged)


def _write(path: Path, commit: str, name: str, target: Path) -> None:
    import subprocess
    target.parent.mkdir(parents=True, exist_ok=True)
    data = subprocess.run(["git", "cat-file", "blob", f"{commit}:{name}"], cwd=path, capture_output=True, check=True,
                          stdin=subprocess.DEVNULL, timeout=_TIMEOUT_S, env=dict(os.environ)).stdout
    target.write_bytes(data)
