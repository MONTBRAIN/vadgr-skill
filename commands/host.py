"""This host, as setup wrote it once, and its ledger."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from commands.gone import OFF_MAP, out_here
from commands.view import LedgerView
from ledger import gitcmd
from ledger.store import Ledger, LedgerConflict, PushOutcome
from supervisor.config import read_config

OK, IN_SESSION, NO_HOST, UNREADABLE = 0, 2, 5, 7
# What the hook's settings put in the environment of every session; the owner's own shell has none.
SESSION = "VADGR_SESSION"


def owners(prog: str) -> None:
    """The owner's command: a session that runs it is refused before it reads or writes anything. A
    session may run only resume, heavy, status and network."""
    if os.environ.get(SESSION):
        print(f"{prog} is the owner's command, and a session may not run it")
        raise SystemExit(IN_SESSION)


def control_branch(home: Path) -> str:
    """The control branch that setup recorded for this host."""
    config = read_config(home)
    return config.control_branch if config is not None else "control"


def default_home() -> Path:
    told = os.environ.get("VADGR_HOME")       # by the settings of the session's folder
    if told:
        return Path(told)
    return Path(r"C:\vadgr") if os.name == "nt" else Path.home() / "vadgr"


@dataclass(frozen=True)
class Host:
    home: Path
    host_id: str
    ledger: Ledger | None        # None when there is no readable clone

    def add(self, kind: str, body: dict) -> int:
        """One record, and the exit code of its push. The record stays local when
        the push fails, where this host's own supervisor reads it."""
        try:
            self.ledger.append(kind, body)
            pushed = self.ledger.push()
        except (gitcmd.GitError, LedgerConflict, OSError) as exc:
            # In ASCII, as every line a command prints: screen.py imports this module, so not by it.
            print(f"the ledger did not take the record: {str(exc).encode('ascii', 'replace').decode()}", file=sys.stderr)
            return UNREADABLE
        return OK if pushed is PushOutcome.PUSHED else UNREADABLE


def push_retry_s(clone: Path, control: str) -> float:
    return LedgerView(clone, control_branch=control).constants()["ledger_push_retry_s"]


def load(home: Path) -> Host | None:
    try:
        obj = json.loads((Path(home) / "host.json").read_text(encoding="utf-8"))
        host_id = obj["host_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(host_id, str) or not host_id:
        return None
    clone = Path(home) / "ledger"
    if not (clone / ".git").exists():
        return Host(Path(home), host_id, None)
    try:
        url = gitcmd.run(clone, "remote", "get-url", "origin", timeout=60).stdout.strip()
    except gitcmd.GitError:
        return Host(Path(home), host_id, None)
    ledger = Ledger(clone, host_id, url, retry_window_s=push_retry_s(clone, control_branch(home)), lock_path=Path(home) / "ledger.lock")
    return Host(Path(home), host_id, ledger)


def parser(prog: str, session: bool = False) -> argparse.ArgumentParser:
    """The parser of a command; with no `session`, the owner's command alone."""
    if not session:
        owners(prog)
    p = argparse.ArgumentParser(prog=prog)
    p.add_argument("--home", type=Path, default=default_home())
    return p


def opened(home: Path, mapped: bool = False) -> tuple[Host | None, int]:
    """The host with a usable ledger, or the exit code; with `mapped`, a host that the map names. A session's
    script leaves that to the tick, which writes the exit record."""
    host = load(home)
    if host is None:
        print("this machine carries no host")
        return None, NO_HOST
    if host.ledger is None:
        print("the ledger of this host cannot be read")
        return None, UNREADABLE
    if mapped and out_here(host.ledger, control_branch(home)) == OFF_MAP:
        print(OFF_MAP)
        return None, NO_HOST
    return host, OK
