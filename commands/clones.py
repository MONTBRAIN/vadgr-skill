"""Setup step 7: the forks, the clones and the snapshot store probe. A folder
that is not what it should be is left alone."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from commands.probes import Run
from ledger import gitcmd
from ledger import clone as ledger_clone

# The products and the documents have paths that Windows refuses without the second.
SETTINGS = {**ledger_clone.SETTINGS, "core.longpaths": "true"}
_GIT_TIMEOUT_S = 120
_CLONE_TIMEOUT_S = 3600
_FORK_TIMEOUT_S = 60
_FORK_WAIT_S = 120


@dataclass(frozen=True)
class Work:
    home: Path
    host_id: str
    machine_account: str
    settings: dict
    base_url: str
    api: Any
    run: Run
    sleep: Callable[[float], None]

    def url(self, repo: str) -> str:
        return f"{self.base_url}/{repo}.git"


def name_of(repo: str) -> str:
    return repo.rpartition("/")[2]


def remove_tree(path: Path) -> None:
    """Git's object files are read-only, which Windows refuses to delete."""
    def writable(function, failed, _):
        os.chmod(failed, stat.S_IWRITE)
        function(failed)

    shutil.rmtree(_whole(path), onerror=writable)


def _whole(path: Path) -> str:
    """Spelled so that Windows takes a path of any length."""
    text = os.path.abspath(path)
    return "\\\\?\\" + text if os.name == "nt" and not text.startswith("\\\\") else text


def discard(path: Path) -> None:
    """A folder of no more use. One that will not go stops nothing."""
    try:
        remove_tree(path)
    except OSError:
        pass


def _fork(work: Work, repo: str) -> tuple[bool, str | None]:
    """Whether the machine account's fork is there, and the reason it will not do."""
    answer = work.api.get(f"repos/{work.machine_account}/{name_of(repo)}")
    if answer.status == 404:
        return False, None
    body = answer.body if answer.status == 200 and isinstance(answer.body, dict) else None
    if body is None:
        return False, f"the fork of {repo} cannot be read"
    parent = body.get("parent")
    parent = parent.get("full_name") if isinstance(parent, dict) else None
    if body.get("fork") is not True or not isinstance(parent, str) or parent.lower() != repo.lower():
        return False, f"the machine account's {name_of(repo)} is not a fork of {repo}"
    return True, None


def fork_problem(work: Work, repo: str) -> str | None:
    there, why = _fork(work, repo)
    return why if there or why else f"the machine account has no fork of {repo}"


def ensure_fork(work: Work, repo: str) -> str | None:
    there, why = _fork(work, repo)
    if there or why:
        return why
    made = work.run(["gh", "repo", "fork", repo, "--clone=false", "--default-branch-only"], _FORK_TIMEOUT_S)
    if made.code != 0:
        return f"{repo} cannot be forked: {made.why}"
    waited, pause = 0.0, 2.0
    while waited <= _FORK_WAIT_S:
        there, why = _fork(work, repo)
        if there or why:
            return why
        work.sleep(pause)
        waited, pause = waited + pause, min(pause * 2, 16)
    return f"the fork of {repo} did not appear in {_FORK_WAIT_S} s"


def _config(path: Path, key: str) -> str:
    return gitcmd.run(path, "config", "--local", "--get", key, timeout=_GIT_TIMEOUT_S, check=False).stdout.strip()


def _force_to_disk(path: Path) -> None:
    # --replace-all: a clone given these settings on its command line holds a key
    # twice beside git's own (core.filemode and core.fileMode), and plain config refuses.
    for key, value in SETTINGS.items():
        gitcmd.run(path, "config", "--replace-all", key, value, timeout=_GIT_TIMEOUT_S)


def _canonical(url: str) -> str:
    """One spelling of a repository's address: GitHub reads no case, a last slash or .git."""
    url = url.strip().rstrip("/")
    return (url[:-4] if url.lower().endswith(".git") else url).casefold()


def _other(path: Path, origin: str, upstream: str | None) -> str | None:
    """Why the folder that is there is not that clone: each remote fetches and pushes where it must,
    as git resolves it, with every insteadOf and push address."""
    if not (path / ".git").exists():
        return f"{path} is there and is not a repository"
    for remote, url in (("origin", origin), ("upstream", upstream)):
        for how in ((), ("--push",)):
            got = gitcmd.run(path, "remote", "get-url", *how, remote, timeout=_GIT_TIMEOUT_S, check=False) if url is not None else None
            if got is not None and (got.returncode != 0 or _canonical(got.stdout) != _canonical(url)):
                return f"{path} has another {remote}{' to push to' if how else ''}: it must be {url}"
    return None


def clone_problem(path: Path, origin: str, upstream: str | None) -> str | None:
    try:
        if not path.exists():
            return f"{path} is not there"
        why = _other(path, origin, upstream)
        unset = [key for key, value in SETTINGS.items() if _config(path, key) != value] if why is None else []
        return f"{path} has another {', '.join(unset)} than setup gives it" if unset else why
    except (gitcmd.GitError, OSError) as exc:
        return f"{path.name} cannot be read: {exc}"


def ensure_clone(path: Path, origin: str, upstream: str | None) -> str | None:
    try:
        if path.exists():
            why = _other(path, origin, upstream)
            if why is None:
                _force_to_disk(path)
            return why
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        if partial.exists():
            remove_tree(partial)
        settings = [part for key, value in SETTINGS.items() for part in ("-c", f"{key}={value}")]
        # The default branch alone: an unmerged one can hold a hundred times as much, and a cut starts again from
        # nothing. Whoever needs another branch fetches it by its name.
        gitcmd.run(path.parent, "clone", "-q", "--single-branch", *settings, origin, str(partial), timeout=_CLONE_TIMEOUT_S)
        if upstream is not None:
            gitcmd.run(partial, "remote", "add", "upstream", upstream, timeout=_GIT_TIMEOUT_S)
        _force_to_disk(partial)
        os.replace(partial, path)
        return None
    except (gitcmd.GitError, OSError) as exc:
        return f"{path.name} cannot be cloned: {exc}"


def throwaway(host_id: str) -> Path:
    """An empty repository in a temporary folder, for a push that needs no clone."""
    path = Path(tempfile.mkdtemp(prefix="vadgr-push-"))
    try:
        gitcmd.run(path, "init", "-q", timeout=_GIT_TIMEOUT_S)
        for key, value in (("user.name", host_id), ("user.email", f"{host_id}@vadgr.invalid"),
                           ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            gitcmd.run(path, "config", key, value, timeout=_GIT_TIMEOUT_S)
    except BaseException:
        # The caller never holds the folder, so nobody else could remove it.
        discard(path)
        raise
    return path


def store_problem(work: Work) -> str | None:
    """By a read alone."""
    try:
        gitcmd.run(Path(tempfile.gettempdir()), "ls-remote", work.url(work.settings["store"]), "refs/vadgr/none",
                   timeout=_GIT_TIMEOUT_S)
        return None
    except (gitcmd.GitError, OSError) as exc:
        return f"the snapshot store cannot be read: {' '.join(str(exc).split())}"


def probe_store(work: Work) -> str | None:
    """Push a ref to the snapshot store, read it back, delete it, read that back."""
    url, ref = work.url(work.settings["store"]), f"refs/vadgr/wip/probe-{work.host_id}"
    repo = None

    def listed() -> str:
        return gitcmd.run(repo, "ls-remote", url, ref, timeout=_GIT_TIMEOUT_S).stdout.strip()

    try:
        repo = throwaway(work.host_id)
        gitcmd.run(repo, "commit", "-q", "--allow-empty", "-m", "probe", timeout=_GIT_TIMEOUT_S)
        head = gitcmd.run(repo, "rev-parse", "HEAD", timeout=_GIT_TIMEOUT_S).stdout.strip()
        pushed = gitcmd.run(repo, "push", "-q", url, f"+HEAD:{ref}", timeout=_GIT_TIMEOUT_S, check=False)
        if pushed.returncode != 0 or not listed().startswith(head):
            return "the snapshot store cannot be written"
        deleted = gitcmd.run(repo, "push", "-q", url, f":{ref}", timeout=_GIT_TIMEOUT_S, check=False)
        if deleted.returncode != 0 or listed():
            return "the probe ref in the snapshot store cannot be deleted"
        return None
    except (gitcmd.GitError, OSError) as exc:
        return f"the snapshot store cannot be probed: {exc}"
    finally:
        if repo is not None:
            discard(repo)
