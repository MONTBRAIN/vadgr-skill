"""/vadgr level on a host: show the owner's ceiling, freeze and mode, or record a request to
change one and name the owner's command. Only his identity writes the control branch."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import Api  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from gates.desk import Unjudged  # noqa: E402
from gates.mode import FIVE, current  # noqa: E402
from ledger.control import CEILING, LEVELS, MODE, MODES, Ceiling, Mode, ceiling_of, mode_of  # noqa: E402
from ledger.store import LedgerUnreachable  # noqa: E402
from ledger.lease import newest  # noqa: E402
from oracle.brake import shown  # noqa: E402
from supervisor.config import read_config  # noqa: E402

# Each request and the value it takes, if any. The values are fixed words, so the
# command a host prints is safe to paste into any shell.
WANTS = {"ceiling": LEVELS, "mode": MODES, "freeze": (), "unfreeze": ()}


def ceiling_words(ceiling: Ceiling) -> str:
    return f"ceiling {ceiling.level}" + (" frozen" if ceiling.frozen else "") + (", unreadable" if ceiling.why else "")


def mode_words(mode: Mode) -> str:
    return f"mode {mode.mode}" + (f" since {mode.since[:10]}" if mode.since else "") + (", unreadable" if mode.why else "")


def request(argv: list[str], parser) -> str:
    """The request as words, or a usage error."""
    what, value = (argv + [None, None])[:2]
    if len(argv) > 2 or what not in WANTS or (value is None) != (not WANTS[what]) or \
            (value is not None and value not in WANTS[what]):
        parser.error("give ceiling L0 to L4, mode A, B or schedule, freeze or unfreeze")
    return " ".join(w for w in (what, value) if w)


def main(argv: list[str]) -> int:
    parser = H.parser("/vadgr level")
    parser.add_argument("words", nargs="*")
    args = parser.parse_args(argv)
    wants = request(args.words, parser) if args.words else None
    host, code = H.opened(args.home, mapped=True)
    if host is None:
        return code
    if wants is not None:
        # Recorded again each time: the owner's command is what writes nothing twice.
        code = host.add("level-requested", {"wants": wants})
        print("the owner runs this from his clone of the skill, with his clone of the documents, never from a host:")
        print(f"  python owner/level.py --clone DOCUMENTS_CLONE {wants}")
        return code
    config = read_config(args.home)
    view = LedgerView(host.ledger.clone, ledger_branch=host.ledger.branch,
                      control_branch=config.control_branch if config is not None else "control")
    try:
        view.refresh()
    except LedgerUnreachable as exc:
        print(f"the ledger cannot be reached: {exc}", file=sys.stderr)
        return H.UNREADABLE
    print(ceiling_words(ceiling_of(view.control_text(CEILING))))
    print(mode_words(mode_of(view.control_text(MODE))))
    code = H.OK
    try:
        found = current(args.home, view, Api(run_tool), view.now().strftime("%Y-%m-%dT%H:%M:%SZ"))
        print(f"A iterations {found.count} of {FIVE}" if found.count < FIVE else f"A iterations {found.count}, alternating")
        print(f"iteration {found.open.name} {found.modes[found.open.name]}" if found.open else "iteration -, the plan has run out")
    except Unjudged as exc:
        print(f"the mode cannot be computed: {exc}", file=sys.stderr)
        print("A iterations -")
        print("iteration -")
        code = H.UNREADABLE
    print(shown(newest(view.all_records()), whole=True))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
