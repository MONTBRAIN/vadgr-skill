"""Shared fixtures for the ledger tests: a bare repository that stands in
for GitHub, and real git everywhere else."""

from __future__ import annotations

import hashlib
import json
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
        # A cleanup and not only tearDown: subclasses override tearDown without calling it.
        self.addCleanup(discard, self.tmp)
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


from tests.set_one import SET_ONE, full_constants  # noqa: E402,F401


def unreadable(ledger, kind: str, body: dict) -> None:
    """Push a record of a schema that this version cannot read, as a newer host would."""
    from ledger.records import Record
    ledger.write_line(Record.from_line(json.dumps({"schema": 9, "id": f"{kind}-9", "host": ledger.host_id, "kind": kind,
                                                   "at": "2026-12-01T00:00:00Z", "body": body})))
    ledger.commit([ledger.own_file().relative_to(ledger.clone).as_posix()], f"{kind} of a newer host")
    ledger.push()


def retirement(ledger, host: str, request: str = "") -> None:
    """What a conductor wrote of that host, in this clone, with no lease of it: for a request, or for its death."""
    from ledger.records import Record
    ledger.write_line(Record.new(ledger.host_id, "retirement", {"host": host, "reason": "x", "by": "owner", "request": request} if request
                                        else {"host": host, "reason": "x", "by": "conductor"}))
    ledger.commit([ledger.own_file().relative_to(ledger.clone).as_posix()], "retirement")
