"""A session takes the phone, drives it and releases it, from any machine. One
JSON answer.

    use.py take --cell <id> | release | adb <adb arguments>
        each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402
from phone.arbiter import Arbiter  # noqa: E402
from supervisor import tokens  # noqa: E402
from supervisor.config import read_config  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402

HELD, _ACCOUNT, _SSH_S = "phone-held", "vadgr-phone", 1900


class Refused(Exception):
    pass


def bridge_host(obj: dict) -> dict | None:
    """The one host whose home has the arbiter: the machine itself and never a guest on it."""
    rows = {h["platform"]: h for h in obj["hosts"] if h["machine_id"] == obj["phone_bridge_machine"]}
    return next((rows[p] for p in ("windows", "macos", "linux") if p in rows), None)


def ask(home: Path, view: LedgerView, host: str, what: str, session: str, nonce: str, cell: str = "", args: list[str] | None = None) -> dict:
    """Of the arbiter, which is here or on the bridge machine."""
    bridge = bridge_host(view.host_map() or {"hosts": [], "phone_bridge_machine": None})
    if bridge is None:
        raise Refused("the host map names no bridge")
    if bridge["host_id"] == host:
        arbiter, who = Arbiter(home), {"host": host, "session": session, "nonce": nonce}
        return arbiter.take(**who, cell=cell) if what == "take" else arbiter.release(**who) if what == "release" else arbiter.adb(**who, args=args or [])
    words = [what, "--host", host, "--session", session, "--nonce", nonce, *(["--cell", cell] if cell else []), *(["--", *args] if args else [])]
    call = run_tool(["ssh", "-o", "BatchMode=yes", f"{_ACCOUNT}@{bridge["hostname"]}", shlex.join(words)], _SSH_S)
    try:
        got = json.loads(call.out) if call.code == 0 else None
    except ValueError:
        got = None
    if not isinstance(got, dict) or not isinstance(got.get("state"), str):
        return {"state": "error", "why": call.why or "the bridge gave no answer that can be read"}
    return got


def note_name(session: str) -> str:
    """A note of each session that asked to take the phone, so that its supervisor releases it."""
    return f"{HELD}/{hashlib.sha256(session.encode('utf-8')).hexdigest()[:32]}"


def notes(home: Path) -> list[dict]:
    state, folder = State(home), State(home).path(HELD)
    found = [state.read(f"{HELD}/{p.name}") for p in sorted(folder.iterdir())] if folder.is_dir() else []
    return [n for n in found if n is not None and isinstance(n.get("session"), str) and isinstance(n.get("nonce"), str)]


def chore(home: Path, host: str, nonce: str, live: Callable[[], set[str]], view: Callable[[], LedgerView]) -> Callable[[], str | None]:
    """What a session of this supervisor held, or asked for, is released when it ended."""
    state = State(home)

    def step() -> str | None:
        whys = []
        for held in notes(home):
            if held["session"] in live():
                continue
            try:
                got = ask(home, view(), host, "release", held["session"], held["nonce"])
            except Refused as exc:
                return str(exc)
            if got["state"] in ("free", "not yours"):
                state.remove(note_name(held["session"]))
            else:
                whys.append(f"the phone is not released: {got.get('why') or got['state']}")
        return whys[0] if whys else None
    return step


def _session(home: Path, nonce: str, token: str) -> bool:
    """True for the main session; a closing child of this supervisor is the other that drives."""
    platform = host_platform()
    if main_problem(home, platform, nonce, token) is None:
        return True
    entry = tokens.child(home, platform, token) if token else None
    if entry is None or entry.kind != "closing" or nonce != (State(home).read_text("nonce") or "").strip():
        raise Refused("only a main session or a closing child drives the phone")
    return False


def _served(home: Path, token: str) -> list[str]:
    """In whose name the main session drives: its own, and the live closing children of its
    supervisor that asked to take the phone, because it serves a child under the child's hold and
    takes none of its own. The arbiter knows which one holds, and refuses the others."""
    children = [n["session"] for n in notes(home) if n["session"] != token
                and getattr(tokens.child(home, host_platform(), n["session"]), "kind", None) == "closing"]
    return [token, *children]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="phone/use.py", add_help=False)    # an -h after adb is adb's
    if argv[:1] in (["-h"], ["--help"]):
        parser.print_help()
        return 0
    parser.add_argument("--home", type=Path, default=H.default_home())
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--cell", default="")
    parser.add_argument("what", choices=("take", "release", "adb"))
    args, rest = parser.parse_known_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    state, note, had = State(args.home), note_name(args.token), True
    try:
        config = read_config(args.home)
        if config is None:
            raise Refused("the supervisor's configuration cannot be read")
        main_session = _session(args.home, args.nonce, args.token)
        view = LedgerView(host.ledger.clone, control_branch=config.control_branch)
        view.refresh()
        if view.halted() is not None and args.what != "release":
            raise Refused("HALT is in force")
        sessions = _served(args.home, args.token) if args.what == "adb" and main_session else [args.token]
        had = state.read(note) is not None
        if args.what == "take":
            # Before it asks: a hold whose answer is lost is still released when the session ends.
            state.write(note, {"schema": 1, "session": args.token, "nonce": args.nonce})
        for session in sessions:
            got = ask(args.home, view, host.host_id, args.what, session, args.nonce, args.cell, rest)
            if got["state"] != "not held":
                break
        # A note that was there before stays on any answer to a take: the hold may stand, and a
        # release answered "not yours" ends a note whose hold is gone.
        if (args.what == "take" and got["state"] not in ("held", "error") and not had) or \
                (args.what == "release" and got["state"] in ("free", "not yours")):
            state.remove(note)
    except (Refused, LedgerUnreachable) as exc:
        if args.what == "take" and not had:
            state.remove(note)          # it reached no arbiter, so it holds nothing
        got = {"state": "refused", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["state"] in ("held", "free", "ran") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
