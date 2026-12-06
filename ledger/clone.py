"""Clone settings: force every git write to disk and keep every host setting out
of the clone."""

from __future__ import annotations

from pathlib import Path

SETTINGS = {"core.fsync": "all", "core.fsyncMethod": "fsync",
            # the ledger's bytes are the same on every platform, and nothing of the host steers a write
            "core.autocrlf": "false", "commit.gpgsign": "false", "push.gpgSign": "false",
            # one plain index: a split or many-files index of the host stops `git commit -- path`
            "core.splitIndex": "false", "feature.manyFiles": "false",
            # every file is a plain one, whatever mode the file system reports
            "core.fileMode": "false",
            # git packs the clone in the foreground, inside a library call, never beside it
            "gc.autoDetach": "false", "maintenance.autoDetach": "false"}
LEASE_PATH = "lease.json"


def pinned(clone: Path) -> dict:
    """Git is told where the clone is and never searches for one, so a half-made
    clone is no door to an outer repository, whatever its parent is named."""
    clone = Path(clone).resolve()
    return {"GIT_DIR": str(clone / ".git"), "GIT_WORK_TREE": str(clone)}


def settings(clone: Path) -> dict:
    """What every library call of git sees, given on the call itself: no setting
    is written to the clone's config, and no config file or environment of the
    host outranks it."""
    # a hooks folder inside the clone that holds no hook: no hook of the host runs here
    return {**SETTINGS, "core.hooksPath": str(Path(clone).resolve() / ".git" / "no-hooks")}


def identity(host_id: str) -> dict:
    """Author and committer, as variables: they outrank both a user.name given on
    the call and the host's own GIT_AUTHOR_NAME and the like."""
    email = f"{host_id}@vadgr.invalid"
    return {"GIT_AUTHOR_NAME": host_id, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": host_id, "GIT_COMMITTER_EMAIL": email}
