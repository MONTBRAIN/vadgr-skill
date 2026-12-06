"""The pairs: a copy of the supervisor and the skill commit that it was built from, which
move together. A commit runs only when the owner merged it."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import zipfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from commands.clones import remove_tree
from ledger import gitcmd
from supervisor.state import State

BOOK, SKILL_FOLDER = "pairs", "vadgr-skill"
_TIMEOUT_S, _KEPT = 120, 10
_REF = "refs/vadgr-skill/default"
_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")


def is_commit(text: object) -> bool:
    return isinstance(text, str) and _COMMIT.match(text) is not None


class SkillClone:
    """The clone that the skill runs from."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _git(self, *args: str, check: bool = True):
        return gitcmd.run(self.path, *args, timeout=_TIMEOUT_S, check=check)

    def fetch(self) -> str | None:
        try:
            # Its HEAD, which is the default branch as the remote has it now.
            self._git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin", f"+HEAD:{_REF}")
            return None
        except (gitcmd.GitError, OSError) as exc:
            return f"the skill repository cannot be fetched: {exc}"

    def _read(self, *args: str) -> str | None:
        try:
            return self._git(*args).stdout.strip()
        except (gitcmd.GitError, OSError):
            return None

    def tip(self) -> str | None:
        return self._read("rev-parse", "--verify", "-q", _REF)

    def head(self) -> str | None:
        return self._read("rev-parse", "--verify", "-q", "HEAD")

    def on_default(self, commit: str) -> bool:
        """On the first-parent history, where every commit is an owner's merge."""
        return is_commit(commit) and commit in (self._read("rev-list", "--first-parent", _REF) or "").split()

    def checkout(self, commit: str) -> str | None:
        try:
            self._git("checkout", "-q", "-f", "--detach", commit)
            return None
        except (gitcmd.GitError, OSError) as exc:
            return f"the skill clone cannot be put at {commit[:8]}: {exc}"

    def archive(self, commit: str, target: Path) -> None:
        self._git("-c", "core.autocrlf=false", "archive", "--format=zip", "-o", str(target), commit, SKILL_FOLDER)


@dataclass(frozen=True)
class Pairs:
    installed: str | None        # the pair that a start uses
    order: list[str]             # those that completed a tick, the last one last
    refused: str | None          # the pin that this host came back from


def _digest(folder: Path) -> str:
    found = hashlib.sha256()
    files = [p for p in folder.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    for path in sorted(files, key=lambda p: p.relative_to(folder).as_posix()):
        data = path.read_bytes()
        found.update(f"{path.relative_to(folder).as_posix()}\0{len(data)}\0".encode() + data)
    return found.hexdigest()


def commit_of(root: Path, home: Path) -> str | None:
    """The commit of a running copy, or None when it runs from elsewhere."""
    root = Path(root).resolve()
    return root.name if is_commit(root.name) and root.parent == (Path(home) / "supervisor" / "bin").resolve() else None


class PairStore:
    def __init__(self, home: Path, clone: SkillClone):
        self._state, self._clone = State(home), clone
        self._bin = Path(home) / "supervisor" / "bin"

    # -- the copies ------------------------------------------------------------

    def folder(self, commit: str) -> Path:
        return self._bin / commit

    def sound(self, commit: str) -> bool:
        if not is_commit(commit) or not self.folder(commit).is_dir():
            return False
        try:
            return (self._state.read(f"bin/{commit}.json") or {}).get("sha256") == _digest(self.folder(commit))
        except OSError:
            return False

    def build(self, commit: str) -> str | None:
        if not is_commit(commit):
            return f"{commit!r} is not a commit"
        if self.sound(commit):
            return None
        partial = self._bin / f"{commit}.partial"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                packed = Path(tmp) / "copy.zip"
                self._clone.archive(commit, packed)
                for old in (partial, self.folder(commit)):
                    if old.exists():
                        remove_tree(old)
                with zipfile.ZipFile(packed) as archive:
                    for info in archive.infolist():
                        name = info.filename.removeprefix(f"{SKILL_FOLDER}/")
                        if info.is_dir() or not info.filename.startswith(f"{SKILL_FOLDER}/") or name.startswith("tests/"):
                            continue
                        path = partial / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with open(path, "wb") as fh:
                            fh.write(archive.read(info))
                            fh.flush()
                            os.fsync(fh.fileno())
            self._state.write(f"bin/{commit}.json", {"schema": 1, "sha256": _digest(partial)})
            os.replace(partial, self.folder(commit))
            return None
        except (gitcmd.GitError, OSError, zipfile.BadZipFile) as exc:
            return f"the copy of {commit[:8]} cannot be built: {exc}"

    def prune(self) -> None:
        pairs = self._known()
        keep = {pairs.installed, self.previous()}
        for path in list(self._bin.iterdir()) if self._bin.is_dir() else []:
            if path.name.removesuffix(".json") in keep:
                continue
            remove_tree(path) if path.is_dir() else path.unlink(missing_ok=True)

    # -- the book ----------------------------------------------------------------

    def read(self) -> Pairs | None:
        """None when it is there and cannot be read: of a later version, it is not
        this code's to change."""
        if not self._state.path(BOOK).exists():
            return Pairs(None, [], None)
        obj = self._state.read(BOOK) or {}
        order = obj.get("order")
        if obj.get("schema") != 1 or not isinstance(order, list) or not all(isinstance(c, str) for c in order):
            return None
        if not all(isinstance(obj.get(k), (str, type(None))) for k in ("installed", "refused")):
            return None
        return Pairs(obj.get("installed"), order, obj.get("refused"))

    def _known(self) -> Pairs:
        pairs = self.read()
        if pairs is None:
            raise ValueError("the record of the pairs cannot be read")
        return pairs

    def write(self, pairs: Pairs) -> None:
        self._state.write(BOOK, {"schema": 1, **asdict(pairs)})

    def install(self, commit: str) -> None:
        self.write(replace(self._known(), installed=commit))

    def completed(self, commit: str) -> None:
        pairs = self._known()
        self.write(replace(pairs, order=[*(c for c in pairs.order if c != commit), commit][-_KEPT:]))

    def previous(self) -> str | None:
        pairs = self._known()
        return next((c for c in reversed(pairs.order) if c != pairs.installed and self.sound(c)), None)


def wanted(pin: str | None, pairs: Pairs, clone: SkillClone) -> tuple[str | None, str | None]:
    """The commit this host must run, and what is wrong with its pin."""
    stay = pairs.installed or clone.tip()
    if pin is None or pin == pairs.refused or pin == stay:
        return stay, None
    if not clone.on_default(pin):
        return stay, f"the pin {pin[:12]} is not a commit that the owner merged"
    return pin, None
