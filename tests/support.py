"""Shared fixtures for the ledger tests: a bare repository that stands in
for GitHub, and real git everywhere else."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))


# Maintenance after a commit runs inside that commit, so no git outlives the call and holds a lock.
_GLOBAL = ("[user]\n\tname = test\n\temail = test@vadgr.invalid\n"
           "[maintenance]\n\tautoDetach = false\n[gc]\n\tautoDetach = false\n")
# One file per content, written whole, so checkouts that run at once never read each other's half.
_IDENTITY = Path(tempfile.gettempdir()) / (
    f"vadgr-test-git-{hashlib.sha256(_GLOBAL.encode('utf-8')).hexdigest()[:8]}.gitconfig")


def _identity() -> Path:
    if not _IDENTITY.exists():
        part = _IDENTITY.with_name(f"{_IDENTITY.name}.{os.getpid()}.part")
        part.write_bytes(_GLOBAL.encode("utf-8"))
        os.replace(part, _IDENTITY)
    return _IDENTITY


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """A git outside the library, with an identity of its own at the lowest rank,
    a global config file: a test that commits in a clone stands for another
    writer, and a repository's own identity still wins. A test that names its
    own global file keeps it."""
    identity = _identity()
    env = {**os.environ}
    env.setdefault("GIT_CONFIG_GLOBAL", str(identity))
    return subprocess.run(
        ["git", *args], cwd=cwd, check=check, capture_output=True, text=True, env=env
    )


def discard(path: Path) -> None:
    """Git's object files are read-only, which Windows refuses to delete."""
    def writable(function, failed, _):
        os.chmod(failed, stat.S_IWRITE)
        function(failed)

    try:
        shutil.rmtree(path, onerror=writable)
    except OSError:
        pass


class FakeClock:
    """A monotonic clock and a sleep that only move when told to."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class RemoteCase(unittest.TestCase):
    """Each test starts with an empty bare remote and no clones."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vadgr-ledger-"))
        self.remote = self.tmp / "remote.git"
        git(self.tmp, "init", "--bare", "-q", str(self.remote))
        self.remote_url = self.remote.as_uri()

    def tearDown(self) -> None:
        discard(self.tmp)

    def ledger(self, host_id: str, **kwargs):
        from ledger.store import Ledger

        return Ledger(self.tmp / host_id, host_id, self.remote_url, **kwargs)

    def joined(self, host_id: str, holder: str = "vadgr-win-01", **kwargs):
        from ledger.records import Lease

        led = self.ledger(host_id, **kwargs)
        led.create_or_join(Lease(holder=holder, fencing_number=1, sequence=0, duration_s=900))
        return led

    def remote_records(self, host_id: str) -> list:
        from ledger.store import Ledger

        probe = Ledger(self.tmp / ("probe-" + host_id), "probe-" + host_id, self.remote_url)
        probe.create_or_join(None)
        return probe.records(host_id)


# The set one constants a valid constants file carries beside the timing defaults: an example of
# the owner's shapes, not his values.
SET_ONE = {
    "python": "3.12",
    "expression_allow": ["github.repository", "github.run_id"],
    "action_allow": {"actions/checkout": "0" * 40},
    "set_two_environments": [],
    "script_tools": [],
    "script_modules": [],
    "script_expressions": [],
    "script_env": [],
    "repositories": {"vadgr-skill": "MONTBRAIN/vadgr-skill", "vadgr-docs": "MONTBRAIN/vadgr-docs"},
    "set_one_workflows": {"vadgr-skill": [".github/workflows/secret-scan.yml"]},
    "set_one_code": {"vadgr-skill": ["verify/", "oracle/"]},
    "policy_documents": {"vadgr-docs": ["general/ENGINEERING.md", "AGENTS.md"]},
    "workflow_migration": {},
    "gate_repository": "vadgr-skill",
    "decision_register": {"repo": "vadgr-docs", "path": "PLANS.md", "heading": "# Part 2: the decision register"},
    "plan": {"repo": "vadgr-docs", "plans": "PLANS.md", "progress": "PROGRESS.md"},
}


def full_constants(**changes) -> dict:
    """A valid constants file: the timing defaults, the set one example, then the changes."""
    from ledger.control import DEFAULT_CONSTANTS
    return {**DEFAULT_CONSTANTS, **SET_ONE, **changes}
