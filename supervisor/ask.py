"""What the sessions ask of the supervisor and give to each other, by files
. One JSON answer on standard output.

    ask.py child --kind review --item <id> --duration <s> --brief-file <f> --nonce <n> --token <t>
    ask.py answer <request>          started, failed, refused or waiting
    ask.py read <child token>        live, ended, overdue or unknown, and its findings
    ask.py findings <child token> --file <f>      by the child itself
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.host import default_home  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from effects.kind import key  # noqa: E402
from effects.kinds import problem  # noqa: E402
from effects.phone import PHONE  # noqa: E402
from supervisor import children, tokens  # noqa: E402
from supervisor.sessions import CHILD_KINDS  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402

EFFECTS, DONE = "child-effects", "child-effects-done"


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _child(args) -> tuple[int, dict]:
    why = main_problem(args.home, host_platform(), args.nonce, args.token)
    if why is not None:
        return 1, {"state": "refused", "why": why}
    return 0, {"request": children.request(args.home, args.nonce, args.token, args.kind, args.item, args.duration,
                                           _text(args.brief_file))}


def _answer(args) -> tuple[int, dict]:
    got = children.answer(args.home, args.name)
    return 0, {"state": "waiting"} if got is None else {k: got.get(k) for k in ("state", "why", "token")}


def _read(args) -> tuple[int, dict]:
    ended = children.outcome(args.home, args.name)
    live = ended is None and tokens.child(args.home, host_platform(), args.name) is not None
    return 0, {"state": ended or ("live" if live else "unknown"),
               "findings": State(args.home).read_text(f"{children.FINDINGS}/{args.name}")}


def _findings(args) -> tuple[int, dict]:
    if tokens.child(args.home, host_platform(), args.name) is None:
        return 1, {"state": "refused", "why": "this is no child session of the supervisor"}
    State(args.home).write_text(f"{children.FINDINGS}/{args.name}", _text(args.file))
    return 0, {"state": "kept"}


def _pair(text: str) -> tuple[str, str]:
    name, sep, value = text.partition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"{text!r} is not name=value")
    return name, value


def _effect(args) -> tuple[int, dict]:
    """By a closing child, for its own item. Named by what it asks, so that one wish is once. A
    pairing code is sent at most once, so its answer stands; an install asked again is looked at
    again, because the phone may have another build or be back."""
    entry, fields = tokens.child(args.home, host_platform(), args.name), dict(args.field)
    if entry is None or entry.kind != "closing" or problem(PHONE, args.kind, fields) is not None:
        return 1, {"state": "refused", "why": "this session may not ask for that"}
    name = key(args.kind, {**fields, "item": entry.item})[:32]
    state = State(args.home)
    if args.kind == "install-build" and state.read(f"{DONE}/{name}") is not None:
        state.remove(f"{EFFECTS}/{name}")
        state.remove(f"{DONE}/{name}")
    asked = state.read(f"{EFFECTS}/{name}")
    if asked is None or tokens.child(args.home, host_platform(), str(asked.get("child"))) is None:
        # Asked by nobody yet, or by a child that ended: it is this child's to read.
        state.write(f"{EFFECTS}/{name}", {"schema": 1, "kind": args.kind, "fields": fields, "item": entry.item, "child": args.name})
    return 0, {"state": "asked", "effect": name}


def _effects(args) -> tuple[int, dict]:
    why = main_problem(args.home, host_platform(), args.nonce, args.token)
    if why is not None:
        return 1, {"state": "refused", "why": why, "effects": []}
    state, folder = State(args.home), State(args.home).path(EFFECTS)
    names = sorted(p.name for p in folder.iterdir() if children.NAME.match(p.name)) if folder.is_dir() else []
    platform = host_platform()
    found = [{"id": n, **obj} for n in names for obj in [state.read(f"{EFFECTS}/{n}")] if obj is not None and state.read(f"{DONE}/{n}") is None
             and tokens.child(args.home, platform, str(obj.get("child"))) is not None]
    return 0, {"state": "list", "effects": found}


def _effect_done(args) -> tuple[int, dict]:
    why = main_problem(args.home, host_platform(), args.nonce, args.token)
    if why is not None:
        return 1, {"state": "refused", "why": why}
    State(args.home).write(f"{DONE}/{args.name}", {"schema": 1, "result": args.result, "why": args.why})
    return 0, {"state": "kept"}


def _effect_answer(args) -> tuple[int, dict]:
    got = State(args.home).read(f"{DONE}/{args.name}")
    return 0, {"state": "waiting"} if got is None else {"state": got.get("result"), "why": got.get("why")}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/ask.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("child", "answer", "read", "findings", "effect", "effects", "effect-done", "effect-answer")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=default_home())
    made["child"].add_argument("--kind", required=True, choices=CHILD_KINDS)
    made["child"].add_argument("--item", required=True)
    made["child"].add_argument("--duration", required=True, type=int)
    made["child"].add_argument("--brief-file", required=True, type=Path)
    made["child"].add_argument("--nonce", required=True)
    made["child"].add_argument("--token", required=True)
    for name in ("answer", "read", "findings", "effect", "effect-done", "effect-answer"):
        made[name].add_argument("name")
    for name in ("effects", "effect-done"):
        made[name].add_argument("--nonce", required=True)
        made[name].add_argument("--token", required=True)
    made["effect"].add_argument("--kind", required=True)
    made["effect"].add_argument("--field", action="append", type=_pair, default=[])
    made["effect-done"].add_argument("--result", required=True)
    made["effect-done"].add_argument("--why", required=True)
    made["findings"].add_argument("--file", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.what not in ("child", "effects") and not children.NAME.match(args.name):
        code, got = 1, {"state": "refused", "why": "this is no token"}
    else:
        code, got = {"child": _child, "answer": _answer, "read": _read, "findings": _findings, "effect": _effect,
                     "effects": _effects, "effect-done": _effect_done, "effect-answer": _effect_answer}[args.what](args)
    print(json.dumps(got))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
