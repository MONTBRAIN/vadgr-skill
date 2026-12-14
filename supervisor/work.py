"""The worktrees of a session: opened for an assignment, resumed after a power cut, and
closed. One JSON answer on standard output.

    work.py open --repo <name> --item <id> --epoch <n> --branch <name> [--pull item|design]
                                     also names the branch the pull request is opened from
    work.py resume --key <key>       resumed, as-it-is or blocked
    work.py close --key <key>
    work.py list
    each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import Authority  # noqa: E402
from effects.branches import archive_ref, design_branch, item_branch  # noqa: E402
from fleet.keep import inherited  # noqa: E402
from ledger import gitcmd  # noqa: E402
from supervisor import recovery, snapshot  # noqa: E402
from supervisor.config import Config, read_config  # noqa: E402
from supervisor.resume import newest_of, reapply  # noqa: E402
from supervisor.snapshot import Worktree  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402
from supervisor.scan import NOT_ON_A_REMOTE, Scanner  # noqa: E402
from supervisor.worktrees import Registry, holds, refreshed  # noqa: E402
from verify.control import settings  # noqa: E402
from verify.records import current  # noqa: E402

_TIMEOUT_S = 600
_PART = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_BASE, _SNAP, _SALVAGED = "refs/vadgr-work/base", "refs/vadgr-back/snapshot", "refs/vadgr-back/salvaged"


class Refused(Exception):
    pass


def _git(path: Path, *args: str, check: bool = True):
    return gitcmd.run(Path(path), *args, timeout=_TIMEOUT_S, check=check)


def _part(text: str) -> str:
    if not _PART.match(text) or ".." in text or text.endswith((".", ".lock")):
        raise Refused(f"{text!r} is not a name")
    return text


class Work:
    def __init__(self, home: Path, host: H.Host, config: Config):
        self.home, self.host, self.config = home, host, config
        self.registry, self.state = Registry(home), State(home)

    def _clone(self, repo: str) -> Path:
        if not any(c.path == f"repos/{repo}" for c in self.config.clones):
            raise Refused(f"{repo} is not a repository of this host")
        return self.home / "repos" / repo

    def _of(self, key: str) -> Worktree:
        found = [w for w in self.registry.read() if w.key == key]
        if not found:
            raise Refused(f"{key} is not a worktree of this host")
        return found[0]

    def _fetch(self, clone: Path) -> None:
        """The branches that hosts push, and no other: one other can hold a hundred times what they do."""
        _git(clone, "fetch", "-q", "--no-tags", "--refmap=", "origin",
             *(f"+refs/heads/{of}/*:refs/remotes/origin/{of}/*" for of in ("vadgr", self.host.host_id)))

    def _pushed(self, clone: Path, branch: str) -> str | None:
        """What the fork holds: absent is an answer, and no answer is an error."""
        self._fetch(clone)
        there = _git(clone, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").stdout.strip()
        return there.split("\t")[0] or None

    @staticmethod
    def _upstream(clone: Path) -> str:
        remote = "upstream" if "upstream" in _git(clone, "remote").stdout.split() else "origin"
        _git(clone, "fetch", "-q", "--no-tags", "--refmap=", remote, f"+HEAD:{_BASE}")
        return _git(clone, "rev-parse", _BASE).stdout.strip()

    def _salvaged(self, clone: Path, branch: str) -> str | None:
        """The branch as the newest damaged clone that can still be read has it. The recovery set that clone
        aside, and what was never pushed is nowhere else."""
        every = sorted(clone.parent.glob(f"{clone.name}.damaged-*"), reverse=True)
        if every:
            self._upstream(clone)       # first, so that only what is nowhere else is read from a damaged one
        for aside in every:
            if _git(clone, "fetch", "-q", "--no-tags", "--refmap=", str(aside), f"+refs/heads/{branch}:{_SALVAGED}", check=False).returncode == 0:
                return _git(clone, "rev-parse", _SALVAGED).stdout.strip()
        return None

    def _add(self, clone: Path, path: Path, branch: str, base: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(clone, "worktree", "prune")
        _git(clone, "branch", "-f", branch, base)
        _git(clone, "worktree", "add", "-q", str(path), branch)

    # -- the calls ---------------------------------------------------------------------

    def _pull_branch(self, view: LedgerView, repo: str, item: str, pull: str) -> str | None:
        """The branch the item's pull request is opened from, by its record; None while it has none.
        The design's is in the documents repository of the signed settings alone."""
        if pull == "design":
            found, _ = settings(view.control_text("authority/settings.json"))
            if found is None:
                raise Refused("authority/settings.json cannot be read, so the documents repository is not known")
            clone = next(c for c in self.config.clones if c.path == f"repos/{repo}")
            if not (clone.upstream or clone.origin).endswith(f"/{found['docs']}.git"):
                raise Refused(f"the design branch is in the documents repository, {found['docs']}, alone")
        try:
            record = current(view.all_records(), item)
        except ValueError:
            raise Refused(f"the record of {item} cannot be read") from None
        if record is None:
            return None
        if pull == "design":
            return design_branch(record.phase, record.iteration)
        return item_branch(record.phase, record.iteration, item)

    def open(self, repo: str, item: str, epoch: int, name: str, pull: str = "item") -> dict:
        _part(item)
        branch, clone = f"{self.host.host_id}/{_part(name)}", self._clone(_part(repo))
        view = LedgerView(self.host.ledger.clone, control_branch=self.config.control_branch)
        why = refreshed(view)
        if why is not None:
            raise Refused(why)
        if not holds(view, self.host.host_id, item, epoch):
            raise Refused(f"this host does not hold epoch {epoch} of {item}")
        pull_branch = self._pull_branch(view, repo, item, pull)
        path = self.home / "worktrees" / f"{repo}-{item}-{name}"
        worktree = Worktree(path, repo, item, branch, epoch)
        if not (path / ".git").exists():
            upstream = self._upstream(clone)
            local = _git(clone, "rev-parse", "-q", "--verify", f"refs/heads/{branch}", check=False).stdout.strip()
            base = local or self._pushed(clone, branch) or upstream
            for key, value in (("user.name", self.host.host_id), ("user.email", f"{self.host.host_id}@vadgr.invalid"),
                               ("commit.gpgsign", "false")):
                _git(clone, "config", key, value)
            self._add(clone, path, branch, base)
        self.registry.add(worktree)
        return {"state": "open", "path": str(path), "key": worktree.key, "branch": branch, "pull_branch": pull_branch}

    @staticmethod
    def _alone(path: Path | str) -> bool:
        return bool(_git(path, "rev-list", "--max-count=1", "HEAD", *NOT_ON_A_REMOTE).stdout.strip())

    def close(self, key: str) -> dict:
        w = self._of(key)
        if Path(w.path).exists():
            if _git(w.path, "status", "--porcelain").stdout.strip():
                raise Refused("it has uncommitted work")
            clone = self._clone(w.repo)
            if self._alone(w.path):
                self._fetch(clone)          # the runner pushes to an address, and git notes nothing of that in the clone
                if self._alone(w.path):
                    raise Refused("it has commits that are not pushed")
            _git(clone, "worktree", "remove", str(w.path))
        self.registry.remove(key)
        return {"state": "closed"}

    def _view(self) -> LedgerView:
        return LedgerView(self.host.ledger.clone, control_branch=self.config.control_branch)

    def list(self) -> list[dict]:
        view = self._view()
        told = refreshed(view) is None
        return [{"key": w.key, "path": str(w.path), "resume": recovery.listed(self.state, w.key),
                 "lost": not holds(view, self.host.host_id, w.item, w.epoch) if told else None} for w in self.registry.read()]

    def abandon(self, key: str) -> dict:
        """The work of an epoch that this host lost is kept, and the item is not its own."""
        w, view = self._of(key), self._view()
        why = Authority(view, self.host.host_id, self.config.home_repo).halted()      # it fetches
        if why is not None:
            raise Refused(why)
        if holds(view, self.host.host_id, w.item, w.epoch):
            raise Refused(f"this host holds epoch {w.epoch} of {w.item}")
        path, mine = Path(w.path), self.host.ledger.records(self.host.host_id)
        done = [r.body for r in mine if r.kind == "abandoned" and not r.opaque and r.body.get("key") == key]
        # Run again after a power cut or a folder that could not be removed: what was done
        # is not done twice, and an archive is never pushed over.
        kept = done[-1] if done else self._archived(w, path, mine)
        if not done:
            self.host.ledger.append("abandoned", kept)
            self.host.ledger.push()
        if path.exists():
            _git(self._clone(w.repo), "worktree", "remove", "--force", "--force", str(path))
        self.registry.remove(key)
        return {"state": "abandoned", **kept}

    def _archived(self, w, path: Path, mine: list) -> dict:
        """The archive of that work, whose commit is recorded before it is pushed."""
        ref, kept = archive_ref(w.repo, w.item, w.branch, w.epoch, self.host.host_id), {"key": w.key, "ref": "", "commit": ""}
        began = [r.body.get("commit") for r in mine if r.kind == "abandoning" and not r.opaque and r.body.get("key") == w.key]
        there = _git(path if path.exists() else self._clone(w.repo), "ls-remote", self.config.store_url, ref).stdout.split()[:1]
        if began and there == began[-1:]:
            return {**kept, "ref": ref, "commit": there[0]}
        try:
            taken = snapshot.take(w, self.host.host_id) if path.exists() else None
        except snapshot.SnapshotError as exc:
            raise Refused(str(exc)) from exc
        if taken is None:
            return kept
        secret = Scanner(self.home)(path, taken.parent, taken.commit)
        if secret is not None:
            raise Refused(secret)
        self.host.ledger.append("abandoning", {"key": w.key, "ref": ref, "commit": taken.commit})
        self.host.ledger.push()
        _git(path, "push", "-q", "--no-verify", self.config.store_url, f"{taken.commit}:{ref}")
        return {**kept, "ref": ref, "commit": taken.commit}

    def inherit(self, item: str) -> dict:
        view = self._view()
        why = refreshed(view)
        if why is not None:
            raise Refused(why)
        records = view.all_records()
        epochs = [r.body["epoch"] for r in records if r.kind == "assignment" and not r.opaque and r.body.get("item") == item
                  and type(r.body.get("epoch")) is int]
        return {"state": "inherits", "places": inherited(records, item, max(epochs, default=0))}

    def resume(self, key: str) -> dict:
        w = self._of(key)
        if not recovery.listed(self.state, key):
            return {"state": "as-it-is", "path": str(w.path)}
        clone = self._clone(w.repo)
        refs = snapshot.stored_refs(self.config.store_url, w, self.host.host_id, clone)
        found = snapshot.newest(self.host.ledger.records(self.host.host_id), refs, w, self.host.host_id)
        if found is not None:
            name = next(n for n, commit in refs.items() if commit == found[0])
            _git(clone, "fetch", "-q", "--no-tags", "--refmap=", self.config.store_url, f"+{name}:{_SNAP}")
        local = _git(clone, "rev-parse", "-q", "--verify", f"refs/heads/{w.branch}", check=False).stdout.strip() or None
        heads = [local or self._salvaged(clone, w.branch), self._pushed(clone, w.branch), found[1] if found else None]
        base = newest_of(clone, heads) if any(heads) else self._upstream(clone)
        if base is None:
            raise Refused("the heads do not lie on one line of history")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        aside = self.home / "worktrees-aside" / f"{Path(w.path).name}-{stamp}"
        aside.parent.mkdir(parents=True, exist_ok=True)
        if Path(w.path).exists():
            os.replace(w.path, aside)
        self._add(clone, Path(w.path), w.branch, base)
        got = reapply(Path(w.path), base, found[0], aside.with_name(aside.name + "-kept")) if found else None
        answer = {"key": key, "base": base, "snapshot": found[0] if found else None,
                  "applied": got.applied if got else [], "kept_aside": got.kept_aside if got else []}
        self.host.ledger.append("resume", answer)
        self.host.ledger.push()
        # Only now: until the comparison is recorded, no snapshot may be taken over.
        recovery.compared(self.state, key, [x.key for x in self.registry.read()])
        return {"state": "resumed", "path": str(w.path), "aside": str(aside), **answer}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/work.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("open", "resume", "close", "abandon", "inherit", "list")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        p.add_argument("--nonce", required=True)
        p.add_argument("--token", required=True)
    for name in ("repo", "item", "branch"):
        made["open"].add_argument(f"--{name}", required=True)
    made["open"].add_argument("--epoch", required=True, type=int)
    made["open"].add_argument("--pull", choices=("item", "design"), default="item")
    made["inherit"].add_argument("--item", required=True)
    for name in ("resume", "close", "abandon"):
        made[name].add_argument("--key", required=True)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    config = read_config(args.home)
    if config is None:
        print("the supervisor's configuration cannot be read")
        return H.UNREADABLE
    try:
        why = main_problem(args.home, host_platform(), args.nonce, args.token)
        if why is not None:
            raise Refused(why)
        work = Work(args.home, host, config)
        if args.what == "open":
            got = work.open(args.repo, args.item, args.epoch, args.branch, args.pull)
        elif args.what == "list":
            got = {"state": "list", "worktrees": work.list()}
        elif args.what == "inherit":
            got = work.inherit(args.item)
        else:
            got = getattr(work, args.what)(args.key)
    except (Refused, ValueError, gitcmd.GitError, OSError) as exc:
        got = {"state": "blocked" if args.what == "resume" else "refused", "why": str(exc)}
    print(json.dumps(got))
    return 1 if got["state"] in ("refused", "blocked") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
