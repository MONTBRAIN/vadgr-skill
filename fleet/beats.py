"""What every host's heartbeat says, read from the remote."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from ledger import gitcmd

_TIMEOUT_S = 120
_LONGEST_S = 7 * 24 * 3600
_REF = re.compile(r"\Arefs/vadgr/heartbeat/([a-z0-9][a-z0-9-]*)\Z")


class Unread(Exception):
    """No answer, which is never an empty fleet."""


@dataclass(frozen=True)
class Beat:
    oid: str
    phase: str
    reason: str
    outside: bool
    ticks: int
    doing_id: str
    left_s: float | None
    copy: str
    nonce: str = ""


def _beat(oid: str, text: str) -> Beat:
    """One that cannot be read is of a host that counts."""
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        obj = None
    obj = obj if isinstance(obj, dict) else {}
    doing = obj.get("doing") if isinstance(obj.get("doing"), dict) else {}

    def of(value, kind, none):
        return value if type(value) is kind else none

    left = doing.get("left_s")
    # A duration that is no number, below zero or past the retirement window declares nothing.
    declared = type(left) in (int, float) and 0 <= left <= _LONGEST_S and isinstance(doing.get("id"), str)
    return Beat(oid, of(obj.get("phase"), str, ""), of(obj.get("reason"), str, ""), obj.get("outside") is True,
                of(obj.get("ticks"), int, 0), doing["id"] if declared else "", float(left) if declared else None,
                of(obj.get("copy"), str, ""), of(obj.get("nonce"), str, ""))


class Beats:
    def __init__(self, url: str, scratch: Path):
        self._url, self._scratch = url, Path(scratch)
        self._kept: dict[str, Beat] = {}

    def __call__(self) -> dict[str, Beat]:
        try:
            if not (self._scratch / "HEAD").exists():
                self._scratch.mkdir(parents=True, exist_ok=True)
                gitcmd.run(self._scratch, "init", "-q", "--bare", timeout=_TIMEOUT_S)
            listed = gitcmd.run(self._scratch, "ls-remote", self._url, "refs/vadgr/heartbeat/*", timeout=_TIMEOUT_S).stdout
            found: dict[str, Beat] = {}
            for line in listed.splitlines():
                oid, _, ref = line.partition("\t")
                name = _REF.match(ref)
                if name is None:
                    continue
                kept = self._kept.get(name.group(1))
                found[name.group(1)] = kept if kept is not None and kept.oid == oid else self._read(oid, ref)
        except (gitcmd.GitError, OSError) as exc:
            raise Unread(str(exc)) from exc
        self._kept = found
        return found

    def _read(self, oid: str, ref: str) -> Beat:
        gitcmd.run(self._scratch, "fetch", "-q", "--no-tags", "--refmap=", "--depth=1", self._url, f"+{ref}:refs/vadgr/seen", timeout=_TIMEOUT_S)
        # It may have moved since it was listed: what was fetched is what is read.
        got = gitcmd.run(self._scratch, "rev-parse", "refs/vadgr/seen", timeout=_TIMEOUT_S).stdout.strip()
        text = gitcmd.run(self._scratch, "show", "refs/vadgr/seen:heartbeat.json", timeout=_TIMEOUT_S, check=False).stdout
        return _beat(got or oid, text)
