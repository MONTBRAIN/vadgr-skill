"""The work-in-progress snapshot: a commit that holds every uncommitted change of
one worktree, taken without touching it, and pushed to the snapshot store once
its record is on the ledger remote."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ledger import gitcmd
from ledger.records import Record
from ledger.store import Ledger, PushOutcome
from supervisor.scan import NOT_ON_A_REMOTE
from supervisor.state import State

STATE_FILE = "snapshots"
_TIMEOUT_S = 600
# What git allows in one part of a ref name, and nothing more than is needed.
_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$")


class SnapshotError(Exception):
    """The worktree cannot be read, which is never the same as nothing to keep."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    repo: str
    item: str
    branch: str
    epoch: int

    @property
    def key(self) -> str:
        return f"{self.repo}/{self.item}/{self.branch}/{self.epoch}"


@dataclass(frozen=True)
class Taken:
    commit: str
    parent: str
    tree: str
    left_out: list[str] = field(default_factory=list)   # nested repositories


@dataclass(frozen=True)
class Outcome:
    kind: str          # stored, nothing, epoch, secret, ledger, store or error
    why: str = ""
    commit: str = ""


def ref(worktree: Worktree, host_id: str, slot: int) -> str:
    for part in (worktree.repo, worktree.item, worktree.branch, host_id):
        if not _PART.match(part) or ".." in part or part.endswith((".", ".lock")) or ".lock/" in part:
            raise ValueError(f"{part!r} makes no ref name")
    return f"refs/vadgr/wip/{worktree.key}/{host_id}/{slot}"


def take(worktree: Worktree, host_id: str) -> Taken | None:
    """None when there is nothing to keep: no change, and no commit that its
    remote does not have."""
    path = Path(worktree.path)

    def git(*args: str, check: bool = True, **env: str) -> str:
        identity = {"GIT_AUTHOR_NAME": host_id, "GIT_AUTHOR_EMAIL": f"{host_id}@vadgr.invalid",
                    "GIT_COMMITTER_NAME": host_id, "GIT_COMMITTER_EMAIL": f"{host_id}@vadgr.invalid",
                    "GIT_OPTIONAL_LOCKS": "0"}
        # No hook of the repository runs for a snapshot.
        return gitcmd.run(path, "-c", f"core.hooksPath={os.devnull}", *args, timeout=_TIMEOUT_S, check=check,
                          env={**identity, **env}).stdout.strip()

    try:
        if not (path / ".git").exists():
            raise SnapshotError(f"{path.name} is not a worktree")
        head = git("rev-parse", "--verify", "HEAD^{commit}")
        with tempfile.TemporaryDirectory(prefix="vadgr-index-") as folder:
            index = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            git("read-tree", head, **index)
            for attempt in range(3):
                try:
                    git("add", "-A", "--", ".", **index)
                    break
                except gitcmd.GitError as exc:
                    # A file got shorter while git read it: a session writes in the worktree.
                    if attempt == 2 or "short read" not in str(exc):
                        raise
            tree = git("write-tree", **index)
            links = [line.partition("\t")[2] for line in git("ls-files", "--stage", **index).splitlines()
                     if line.startswith("160000 ")]
        committed = {line.partition("\t")[2] for line in git("ls-tree", "-r", head).splitlines()
                     if line.startswith("160000 ")}
        if tree == git("rev-parse", f"{head}^{{tree}}") and not git(
                "rev-list", "--max-count=1", head, *NOT_ON_A_REMOTE):
            return None
        commit = git("commit-tree", tree, "-p", head, "-m", f"snapshot of {worktree.key}")
        return Taken(commit, head, tree, sorted(set(links) - committed))
    except (gitcmd.GitError, OSError) as exc:
        raise SnapshotError(str(exc)) from exc


class Snapshots:
    def __init__(
        self,
        home: Path,
        ledger: Ledger,
        store_url: str,
        host_id: str,
        *,
        scan: Callable[[Path, str, str], str | None],
        holds: Callable[[Worktree], bool],
        interval_s: int,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._state, self._ledger, self._store = State(home), ledger, store_url
        self._host, self._scan, self._holds = host_id, scan, holds
        self.interval_s, self._now = interval_s, now

    # -- when ------------------------------------------------------------------

    def _kept(self) -> dict:
        keys = (self._state.read(STATE_FILE) or {}).get("keys")
        return keys if isinstance(keys, dict) else {}

    def due(self, worktrees: list[Worktree]) -> list[Worktree]:
        now, kept, out = self._now().timestamp(), self._kept(), []
        for w in worktrees:
            last = kept.get(w.key)
            # A refused store push counts as an attempt: due again only after the interval.
            if not self._within((last.get("tried") or last.get("at")) if isinstance(last, dict) else None, now):
                out.append(w)
        return out

    def _next_slot(self, worktree: Worktree) -> int:
        """The slot that the last stored snapshot did not use."""
        last = self._kept().get(worktree.key)
        if isinstance(last, dict) and last.get("slot") in (0, 1):
            return 1 - last["slot"]
        # With no such file, the store itself says which one is the newest.
        found, refs = self._newest(worktree)
        if found is None:
            return 0
        used = [name for name, commit in refs.items() if commit == found[0]]
        return 1 - int(used[0].rpartition("/")[2])

    def _newest(self, worktree: Worktree) -> tuple[tuple[str, str] | None, dict[str, str]]:
        """What a resume would take now, and the refs of the store."""
        refs = stored_refs(self._store, worktree, self._host, Path(worktree.path))
        return newest(self._ledger.records(self._host), refs, worktree, self._host), refs

    # -- what -------------------------------------------------------------------

    def run(self, worktree: Worktree) -> Outcome:
        try:
            return self._run(worktree)
        except (SnapshotError, gitcmd.GitError, OSError, ValueError) as exc:
            return Outcome("error", str(exc))

    def _run(self, worktree: Worktree) -> Outcome:
        if not self._holds(worktree):
            self._no_failure(worktree)
            return Outcome("epoch", f"this host does not hold epoch {worktree.epoch}")
        taken = take(worktree, self._host)
        if taken is None:
            self._no_failure(worktree)
            return Outcome("nothing")
        last, what = self._entry(worktree), {"parent": taken.parent, "tree": taken.tree}
        if what.items() <= last.items():            # an item can wait for days
            try:
                found, _ = self._newest(worktree)
            except gitcmd.GitError as exc:
                self._tried(worktree, f"store {exc}")
                return Outcome("store", str(exc))
            if found is not None and found[0] == last["commit"]:        # and a resume would find it
                self._keep(worktree, {"at": self._now().timestamp(), "slot": last["slot"], "commit": last["commit"], **what})
                return Outcome("nothing")
        secret = self._scan(Path(worktree.path), taken.parent, taken.commit)
        if secret is not None:
            return Outcome("secret", secret)
        try:
            slot = self._next_slot(worktree)
        except gitcmd.GitError as exc:
            return Outcome("store", str(exc))
        name = ref(worktree, self._host, slot)
        # The record first: the store never holds work that no record names.
        self._ledger.append("snapshot", {"key": worktree.key, "slot": slot, "commit": taken.commit,
                                         "parent": taken.parent, "left_out": taken.left_out})
        try:
            failed = self._store_after_record(worktree, taken.commit, name)
        except Exception as exc:
            self._tried(worktree, str(exc))           # a time-out of either push is an attempt too
            raise
        if failed is not None:
            # The last stored snapshot and its slot stay as they were; only the
            # time of the attempt is kept, so the next one waits for the interval.
            self._tried(worktree, f"{failed.kind} {failed.why}")
            return failed
        self._keep(worktree, {"at": self._now().timestamp(), "slot": slot, "commit": taken.commit, **what})
        return Outcome("stored", commit=taken.commit)

    def _store_after_record(self, worktree: Worktree, commit: str, name: str) -> Outcome | None:
        """The outcome that ends an attempt whose record is appended, or None when stored."""
        pushed = self._ledger.push()
        if pushed is not PushOutcome.PUSHED:
            return Outcome("ledger", f"the ledger push is {pushed.value}")
        # Again, because that push can take its whole retry window.
        if not self._holds(worktree):
            return Outcome("epoch", f"this host no longer holds epoch {worktree.epoch}")
        stored = gitcmd.run(Path(worktree.path), "push", "-q", "--no-verify", self._store, f"+{commit}:{name}",
                            timeout=_TIMEOUT_S, check=False)
        return None if stored.returncode == 0 else Outcome("store", stored.stderr.strip())

    def _entry(self, worktree: Worktree) -> dict:
        last = self._kept().get(worktree.key)
        return last if isinstance(last, dict) else {}

    def _keep(self, worktree: Worktree, entry: dict) -> None:
        if entry != self._entry(worktree):
            self._state.write(STATE_FILE, {"keys": {**self._kept(), worktree.key: entry}})

    def _tried(self, worktree: Worktree, why: str) -> None:
        now, last = self._now().timestamp(), self._entry(worktree)
        self._keep(worktree, {**last, "tried": now, "failing": last.get("failing", now), "why": why})

    def _no_failure(self, worktree: Worktree) -> None:
        self._keep(worktree, {k: v for k, v in self._entry(worktree).items() if k not in ("failing", "why")})

    def failing(self, worktrees: list[Worktree]) -> list[tuple[str, str]]:
        """What has not been stored for an interval or longer since an attempt of it failed, and why the last one did."""
        now, out = self._now().timestamp(), []
        for w in worktrees:
            last = self._entry(w)
            if "failing" in last and not self._within(last["failing"], now):
                out.append((w.key, str(last.get("why"))))
        return out

    def _within(self, at: object, now: float) -> bool:
        """A time in the future, as after a clock step, is not."""
        return type(at) in (int, float) and 0 <= now - at < self.interval_s


def stored_refs(store_url: str, worktree: Worktree, host_id: str, cwd: Path) -> dict[str, str]:
    names = [ref(worktree, host_id, slot) for slot in (0, 1)]
    out = gitcmd.run(cwd, "ls-remote", store_url, *names, timeout=_TIMEOUT_S).stdout
    return {line.split("\t")[1]: line.split("\t")[0] for line in out.splitlines() if "\t" in line}


def newest(records: list[Record], refs: dict[str, str], worktree: Worktree, host_id: str) -> tuple[str, str] | None:
    """The newest snapshot of this host, worktree and epoch that a ref of the
    store really holds. Any host can write a ref, so a ref alone proves nothing."""
    held = {refs.get(ref(worktree, host_id, slot)) for slot in (0, 1)} - {None}
    for r in reversed(records):
        if r.kind != "snapshot" or r.opaque or r.host != host_id or r.body.get("key") != worktree.key:
            continue
        commit, parent = r.body.get("commit"), r.body.get("parent")
        if isinstance(commit, str) and isinstance(parent, str) and commit in held:
            return commit, parent
    return None
