"""The one place that runs git, so every call has the same timeout and the
same environment."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

# What `git rev-parse --local-env-vars` lists (git 2.53) that points git at another
# repository, index or object store than the clone's own. GIT_CONFIG_COUNT and
# GIT_CONFIG_PARAMETERS stay: a host can give its credentials through them.
_REPOSITORY_VARIABLES = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
    # Not a repository, but it changes what a diff says.
    "GIT_EXTERNAL_DIFF",
})
_END_WAIT_S = 5


class GitError(Exception):
    def __init__(self, args: tuple, result: subprocess.CompletedProcess | None, reason: str):
        self.git_args = args
        self.result = result
        super().__init__(f"git {' '.join(args)}: {reason}")


class GitTimeout(GitError):
    pass


def _environment(extra: dict | None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _REPOSITORY_VARIABLES}
    # A credential prompt would hang an unattended host for ever.
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["LC_ALL"] = "C"
    # A replace ref would make every read of an object show another one than a push sends.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env.update(extra or {})
    return env


def environment() -> dict:
    """What every git of the skill runs with, for one that is not started by `run`."""
    return _environment(None)


def _end_tree(proc: subprocess.Popen) -> None:
    """End git and every helper it started, which can hold its pipes open."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):     # a Mac says the second of a group that has ended
            pass
    proc.kill()


def run(cwd: Path, *args: str, timeout: float, check: bool = True, env: dict | None = None,
        config: dict | None = None) -> subprocess.CompletedProcess:
    """`config` goes on the call as `-c key=value`, which outranks every config
    file and every setting a host gives through the environment."""
    # No console window, and a group of its own so a timeout ends every helper too.
    group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == "nt"
             else {"start_new_session": True})
    pinned = [part for key, value in (config or {}).items() for part in ("-c", f"{key}={value}")]
    proc = subprocess.Popen(
        ["git", *pinned, *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_environment(env),
        **group,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _end_tree(proc)
        try:
            proc.communicate(timeout=_END_WAIT_S)
        except subprocess.TimeoutExpired:
            pass        # a helper that could not be ended still holds a pipe; the call is over anyway
        raise GitTimeout(args, None, f"no answer in {timeout} s") from exc
    result = subprocess.CompletedProcess(["git", *args], proc.returncode, out, err)
    if check and result.returncode != 0:
        raise GitError(args, result, result.stderr.strip() or f"exit {result.returncode}")
    return result
