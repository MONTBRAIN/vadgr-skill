"""The ledger clone and its write procedure."""

from __future__ import annotations

import enum
import os
import random
import time
from pathlib import Path
from typing import Callable

from . import clone as clone_settings
from . import gitcmd
from .lock import LedgerLock
from .records import CONDUCTOR_KINDS, Lease, Record, is_host_id, parse_lines

LEASE_FILE = clone_settings.LEASE_PATH
REMOTE = "origin"
# Windows stops a path at 259. The deepest paths under a clone are git's own:
# gc's temporary pack, .git/objects/pack/.tmp-<pid>-pack-<40>.pack, is 75
# characters plus the pid's digits, 85 at ten; the remote ref's lock is 31 plus
# the branch name. A ledger file adds at most 61 (/hosts/<40>/records.jsonl).
_WINDOWS_PATH = 259
_GIT_DEPTH = 85


class PushOutcome(enum.Enum):
    PUSHED = "pushed"
    LEASE_LOST = "lease-lost"
    PENDING = "pending"
    UNEXPECTED_CONFLICT = "unexpected-conflict"


class LedgerAbsent(Exception):
    """The remote has no ledger branch and no genesis lease was given."""


class LedgerUnreachable(Exception):
    """The remote did not answer, or refused the read."""


class LedgerConflict(Exception):
    """A merge conflicted outside the lease file: a bug or a forged write."""


class LedgerMergeFailed(gitcmd.GitError):
    """A merge that failed with no conflicted file: not a conflict, and not a result."""


class Ledger:
    def __init__(
        self,
        clone: Path,
        host_id: str,
        remote_url: str,
        *,
        branch: str = "ledger",
        retry_window_s: float = 120,
        call_timeout_s: float = 120,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        lock_path: Path | None = None,
    ):
        if not is_host_id(host_id):
            raise ValueError(f"{host_id!r} is no host id: its records folder must be one every platform can make")
        self.clone = Path(clone).resolve()                      # the checked path is the written one
        deepest = _WINDOWS_PATH - max(_GIT_DEPTH, 31 + len(branch))
        if os.name == "nt" and len(str(self.clone)) > deepest:
            raise ValueError(f"the clone path is longer than {deepest} characters, too deep for Windows paths")
        self.host_id = host_id
        self.remote_url = remote_url
        self.branch = branch
        self.retry_window_s = retry_window_s
        self.call_timeout_s = call_timeout_s
        self._sleep = sleep
        self._monotonic = monotonic
        self._rng = rng
        lock_path = Path(lock_path) if lock_path else self.clone.parent / (self.clone.name + ".lock")
        if lock_path.resolve().is_relative_to(self.clone):
            raise ValueError("the ledger lock must be outside the clone, which the heal clears of locks")
        self.lock = LedgerLock(lock_path, on_enter=self._heal)

    # -- git plumbing -------------------------------------------------------

    def _git(self, *args: str, check: bool = True, env: dict | None = None):
        return gitcmd.run(self.clone, *args, timeout=self.call_timeout_s, check=check,
                          env={**clone_settings.pinned(self.clone), **clone_settings.identity(self.host_id), **(env or {})},
                          config=clone_settings.settings(self.clone))

    def _heal(self) -> None:
        """A kill or a power cut can leave an index lock, a merge in progress, or a
        file written without its commit. None of them is a record: the last commit
        is. Runs each time the ledger lock is first taken."""
        git_dir = self.clone / ".git"
        if not git_dir.is_dir():
            return
        for left in git_dir.rglob("*.lock"):
            left.unlink(missing_ok=True)                      # we hold the lock; a view that loses one fetches again
        if self._git("rev-parse", "--git-dir", check=False).returncode != 0:
            return                                            # half made: create_or_join makes it again
        self._settle()
        try:
            if self._has_ref("HEAD"):
                if not self._shape("HEAD")[0]:                    # checked before anything is checked out
                    raise LedgerConflict("the clone holds more than the ledger's own files; make it again from the remote")
                self._git("reset", "-q", "--hard", "HEAD")
            else:
                self._git("read-tree", "--empty")             # a creation killed before its commit
            self._git("clean", "-q", "-f", "-d", "-x")        # ignored or not, never committed is no record
        except gitcmd.GitTimeout:
            raise
        except gitcmd.GitError as exc:
            raise LedgerConflict("the clone's commit cannot be checked out; make it again from the remote") from exc

    def _settle(self) -> None:
        """Point a new clone at the ledger branch, so a record appended even before
        the first join is on it."""
        branch = f"refs/heads/{self.branch}"
        if not self._has_ref(branch) and self._git("symbolic-ref", "HEAD", check=False).stdout.strip() != branch:
            self._git("symbolic-ref", "HEAD", branch)

    @property
    def _remote_ref(self) -> str:
        return f"refs/remotes/{REMOTE}/{self.branch}"

    def _has_ref(self, ref: str) -> bool:
        return self._git("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0

    def _remote_has_branch(self) -> bool:
        try:
            result = self._git("ls-remote", "--heads", REMOTE, self.branch, check=False)
        except gitcmd.GitTimeout as exc:
            raise LedgerUnreachable(str(exc)) from exc
        if result.returncode != 0:
            raise LedgerUnreachable(result.stderr.strip())
        return bool(result.stdout.strip())

    def own_file(self) -> Path:
        return self.clone / "hosts" / self.host_id / "records.jsonl"

    def write_line(self, record: Record) -> None:
        path = self.own_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if path.exists() and path.stat().st_size:
            with path.open("rb") as fh:
                fh.seek(-1, 2)
                if fh.read(1) != b"\n":
                    prefix = "\n"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(prefix + record.to_line() + "\n")

    def write_lease(self, lease: Lease) -> None:
        (self.clone / LEASE_FILE).write_text(lease.to_json(), encoding="utf-8", newline="\n")

    def commit(self, paths: list[str], message: str) -> None:
        self._git("add", "-f", "--", *paths)                   # no ignore rule of the host refuses it
        self._git("commit", "-q", "--no-verify", "-m", message, "--", *paths)

    # -- creation and joining -----------------------------------------------

    def _prepare_clone(self) -> None:
        self.clone.mkdir(parents=True, exist_ok=True)
        if self._git("rev-parse", "--git-dir", check=False).returncode != 0:     # absent, or a kill left it half made
            (self.clone / ".git" / "HEAD").unlink(missing_ok=True)            # an empty HEAD would keep it broken
            self._git("init", "-q")
            self._settle()
        if self._git("remote", "get-url", REMOTE, check=False).returncode != 0:    # a kill after the init
            self._git("remote", "add", REMOTE, self.remote_url)

    def _join(self) -> str:
        """Join the fetched remote branch. A local branch on an unrelated history,
        such as a root that lost the creation race, is rebuilt on it, so every
        record it holds is replayed."""
        if not self._sound(self._remote_ref):
            raise LedgerConflict(f"the remote {self.branch} branch holds no lease, or more than regular files")
        local = f"refs/heads/{self.branch}"
        if not self._has_ref(local):
            self._git("checkout", "-q", "-B", self.branch, self._remote_ref)
            return "joined"
        if self._git("symbolic-ref", "--short", "HEAD").stdout.strip() != self.branch:
            self._git("checkout", "-q", self.branch)
        if not self._related():
            self._rebuild()
        return "joined"

    def _related(self) -> bool:
        return self._git("merge-base", "HEAD", self._remote_ref, check=False).returncode == 0

    def create_or_join(self, genesis: Lease | None) -> str:
        with self.lock:
            self._prepare_clone()
            local = f"refs/heads/{self.branch}"
            if self._remote_has_branch():
                self.fetch()
                return self._join()
            if genesis is None:
                raise LedgerAbsent(f"no {self.branch} branch on the remote")
            if self._git("cat-file", "-e", f"{local}:{LEASE_FILE}", check=False).returncode != 0:
                self.write_lease(genesis)                     # on records written while the remote was away
                self.commit([LEASE_FILE], f"ledger: create, lease {genesis.fencing_number} held by {genesis.holder}")
            pushed = self._git("push", "-q", REMOTE, f"{local}:{local}", check=False)
            if pushed.returncode == 0:
                return "created"
            if not self._remote_has_branch():
                raise LedgerUnreachable(pushed.stderr.strip())
            self.fetch()
            return self._join()

    # -- reading --------------------------------------------------------------

    def fetch(self) -> None:
        try:
            result = self._git("fetch", "-q", REMOTE, f"+refs/heads/{self.branch}:{self._remote_ref}", check=False)
        except gitcmd.GitTimeout as exc:
            raise LedgerUnreachable(str(exc)) from exc
        if result.returncode != 0:
            raise LedgerUnreachable(result.stderr.strip())

    def lease(self) -> Lease:
        """As committed: a file a kill left half written is never read."""
        return Lease.from_json(self._git("show", f"HEAD:{LEASE_FILE}").stdout)

    def remote_lease(self) -> Lease:
        return Lease.from_json(self._git("show", f"{self._remote_ref}:{LEASE_FILE}").stdout)

    def records(self, host_id: str | None = None) -> list[Record]:
        """Every committed record, of one host or of all of them."""
        if not self._has_ref("HEAD"):
            return []
        if host_id:
            paths = [f"hosts/{host_id}/records.jsonl"]
        else:
            listed = self._git("ls-tree", "-r", "--name-only", "HEAD", "--", "hosts").stdout.splitlines()
            paths = sorted(p for p in listed if p.endswith("/records.jsonl"))
        out: list[Record] = []
        for path in paths:
            shown = self._git("show", f"HEAD:{path}", check=False)
            if shown.returncode == 0:
                out.extend(parse_lines(shown.stdout))
        return out

    def pending(self) -> int:
        if not self._has_ref(self._remote_ref):
            return int(self._git("rev-list", "--count", "HEAD").stdout.strip())
        return int(self._git("rev-list", "--count", f"{self._remote_ref}..HEAD").stdout.strip())

    # -- writing --------------------------------------------------------------

    def append(self, kind: str, body: dict) -> Record:
        if kind in CONDUCTOR_KINDS:
            raise ValueError(f"{kind} is a conductor record; write it with lease.conductor_record")
        with self.lock:
            record = Record.new(self.host_id, kind, body)
            self.write_line(record)
            self.commit([self.own_file().relative_to(self.clone).as_posix()], f"{kind} {record.id}")
            return record

    def salvage(self, aside: Path | None) -> str | None:
        """Put back this host's committed records that a set-aside copy has and this clone lacks.

        Only before this clone writes anything: the records of the copy must start the same way as
        this host's records here, in the same order, or nothing is written. A record that would land
        after a newer one would roll the state back. The conductor records are not put back: their
        authority went with the lease. The reason comes back when a copy is not put back."""
        if aside is None:
            return None
        own, unread = self.own_file().relative_to(self.clone).as_posix(), \
            f"the records of {aside.name} are not put back: the copy cannot be read"

        def git(*args: str):
            # Of the copy alone: git looks for a repository above a folder that it does not open.
            return gitcmd.run(aside, "--git-dir", str(aside / ".git"), *args, timeout=self.call_timeout_s, check=False)
        try:
            if git("rev-parse", "-q", "--verify", "HEAD^{commit}").returncode != 0:
                # A branch with no commit has no record. One that names a commit nobody can read, or whose
                # log says that it had commits, is told.
                branch = git("symbolic-ref", "-q", "HEAD").stdout.strip()
                had = branch and (git("for-each-ref", "--format=%(refname)", branch).stdout.strip()
                                  or (aside / ".git" / branch).exists() or (aside / ".git" / "logs" / "HEAD").exists())
                return unread if not branch or had else None
            listed = git("ls-tree", "HEAD", "--", own)
            if listed.returncode != 0:
                return unread
            if not listed.stdout.strip():
                return None                                  # this host had written nothing there
            shown = git("show", f"HEAD:{own}")
        except (gitcmd.GitError, OSError):
            return unread
        if shown.returncode != 0:
            return unread
        copy = [r for r in parse_lines(shown.stdout) if r.id is not None and r.kind not in CONDUCTOR_KINDS]
        try:
            with self.lock:
                here = [r.id for r in self.records(self.host_id) if r.id is not None and r.kind not in CONDUCTOR_KINDS]
                if here != [r.id for r in copy[:len(here)]]:
                    return f"the records of {aside.name} are not put back: this clone has records the copy does not"
                missing = copy[len(here):]
                if not missing:
                    return None
                for record in missing:
                    self.write_line(record)
                self.commit([own], f"salvage {len(missing)} from {aside.name}")
        except (gitcmd.GitError, OSError) as exc:
            return f"the records of {aside.name} are not put back: {exc}"
        return None

    def merge_remote(self) -> PushOutcome | None:
        """Merge the fetched remote tip into the local branch. Returns None on
        a clean merge, or the outcome the conflict decides."""
        if not self._sound(self._remote_ref):
            return PushOutcome.UNEXPECTED_CONFLICT          # nothing is built on a tip without a lease, or with a link
        if not self._related():
            self._rebuild()                 # another history: no authority of ours is on it
            return PushOutcome.LEASE_LOST
        head = self._git("rev-parse", "HEAD").stdout.strip()
        tip = self._git("rev-parse", self._remote_ref).stdout.strip()
        if self._is_ancestor(tip, head):
            return None                                       # the remote is in already
        if self._is_ancestor(head, tip):
            new = tip                                         # a fast-forward
        else:
            # Merged path by path, not line by line: one side's change wins the whole
            # file, and a change on both sides is a conflict. Each host writes
            # only its own file and the lease must never combine, so nothing here needs
            # a content merge, and no strategy, driver, attribute or rename setting of
            # a host can steer one.
            base = self._git("merge-base", head, tip).stdout.strip()
            index = self.clone / ".git" / "vadgr-merge.index"
            apart = {"GIT_INDEX_FILE": str(index)}
            try:
                index.unlink(missing_ok=True)
                read = self._git("read-tree", "-m", "-i", base, head, tip, env=apart, check=False)
                if read.returncode != 0:                      # a conflict is no error: only a failure is
                    raise LedgerMergeFailed(("read-tree", base, head, tip), read, read.stderr.strip() or "no merge")
                conflicted = {line.split("\t", 1)[1] for line in self._git("ls-files", "-u", env=apart).stdout.splitlines()}
                if conflicted == {LEASE_FILE}:
                    self._rebuild()
                    return PushOutcome.LEASE_LOST
                if conflicted:
                    return PushOutcome.UNEXPECTED_CONFLICT
                tree = self._git("write-tree", env=apart).stdout.strip()
            finally:
                index.unlink(missing_ok=True)
            new = self._git("commit-tree", tree, "-p", head, "-p", tip, "-m", f"ledger: merge {self._remote_ref}").stdout.strip()
        self._git("update-ref", f"refs/heads/{self.branch}", new, head)
        self._git("reset", "-q", "--hard", new)               # a kill before it: the heal resets to the moved branch
        return None

    def _sound(self, rev: str) -> bool:
        in_shape, has_lease = self._shape(rev)
        return in_shape and has_lease

    def _shape(self, rev: str) -> tuple[bool, bool]:
        """Whether every entry of a tree is one of the ledger's own files, each a
        regular file, and whether the lease is among them. The ledger holds the
        lease and one records file per host and nothing else, so no symbolic link,
        no spelling of .git and no name some file system refuses ever moves a
        branch."""
        has_lease = False
        for entry in self._git("ls-tree", "-r", "-t", "-z", rev).stdout.split("\0"):   # -t: empty trees too
            if not entry:
                continue
            meta, path = entry.split("\t", 1)
            parts = path.split("/")
            if meta.split(" ", 1)[0] == "040000":
                if parts == ["hosts"] or (len(parts) == 2 and parts[0] == "hosts" and is_host_id(parts[1])):
                    continue
                return False, has_lease
            if meta.split(" ", 1)[0] != "100644":
                return False, has_lease
            if path == LEASE_FILE:
                has_lease = True
                continue
            if len(parts) != 3 or parts[0] != "hosts" or parts[2] != "records.jsonl" or not is_host_id(parts[1]):
                return False, has_lease
        return True, has_lease

    def _is_ancestor(self, older: str, newer: str) -> bool:
        return self._git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def _rebuild(self) -> None:
        """Rebuild on the remote tip and replay every local record except the
        conductor records, whose authority went with the lease. The new chain is
        built beside the branch and the branch moves to it in one step, so a cut
        before the move leaves the old chain, and every record, whole."""
        own = self.own_file().relative_to(self.clone).as_posix()
        shown = self._git("show", f"{self._remote_ref}:{own}", check=False)
        text = shown.stdout if shown.returncode == 0 else ""
        remote_ids = {r.id for r in parse_lines(text)}
        kept = [
            r for r in self.records(self.host_id)
            if r.id is not None and r.id not in remote_ids and r.kind not in CONDUCTOR_KINDS
        ]
        old = self._git("rev-parse", "HEAD").stdout.strip()
        tip = self._git("rev-parse", self._remote_ref).stdout.strip()
        git_dir = self.clone / ".git"
        index, content = git_dir / "vadgr-rebuild.index", git_dir / "vadgr-rebuild.blob"
        apart = {"GIT_INDEX_FILE": str(index)}       # read-tree and write_bytes overwrite what a killed rebuild left
        try:
            self._git("read-tree", tip, env=apart)
            for record in kept:
                if text and not text.endswith("\n"):
                    text += "\n"
                text += record.to_line() + "\n"
                content.write_bytes(text.encode("utf-8"))
                blob = self._git("hash-object", "-w", "--no-filters", str(content)).stdout.strip()
                self._git("update-index", "--add", "--cacheinfo", f"100644,{blob},{own}", env=apart)
                tree = self._git("write-tree", env=apart).stdout.strip()
                tip = self._git("commit-tree", tree, "-p", tip, "-m", f"{record.kind} {record.id}").stdout.strip()
            self._git("update-ref", f"refs/heads/{self.branch}", tip, old)
            self._git("reset", "-q", "--hard", tip)
        finally:
            index.unlink(missing_ok=True)
            content.unlink(missing_ok=True)

    def push(self, strict: bool = False) -> PushOutcome:
        """`strict` answers a lost lease. Without it the push goes round again after the rebuild,
        which kept every record of this host but the conductor's and took the lease of the remote,
        so only the lease needs to know that it happened."""
        with self.lock:
            start = self._monotonic()
            base = 1.0
            first = True
            while True:
                if not first:
                    if self._monotonic() - start >= self.retry_window_s:
                        return PushOutcome.PENDING
                    self._sleep(base * (0.5 + self._rng()))
                    base = min(base * 2, 8.0)
                    try:
                        self._heal()            # a git ended by a timeout, in any step, can have left a lock
                    except gitcmd.GitTimeout:
                        continue                # a failed round: nothing acts on an unhealed clone
                first = False
                if self._has_ref(self._remote_ref) and self.pending() == 0:
                    return PushOutcome.PUSHED
                try:
                    pushed = self._git("push", "-q", REMOTE, f"HEAD:refs/heads/{self.branch}", check=False)
                except gitcmd.GitTimeout:
                    pushed = None
                if pushed is not None and pushed.returncode == 0:
                    self._git("update-ref", self._remote_ref, "HEAD", check=False)    # the next fetch moves it
                    return PushOutcome.PUSHED
                try:
                    self.fetch()
                    decided = self.merge_remote()
                except (LedgerUnreachable, LedgerMergeFailed, gitcmd.GitTimeout):
                    decided = None              # a failed round: wait and try again
                if decided is PushOutcome.LEASE_LOST and not strict:
                    continue
                if decided is not None:
                    return decided
