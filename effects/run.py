"""The only way a session makes an effect outside the ledger.

    run.py do <kind> --field name=value ... --reason text
           (--item <id> --epoch <n> | --escalation) --nonce <n> --token <t>
    run.py reconcile --nonce <n> --token <t>

One JSON answer on standard output; exit 0 only when what was asked is settled.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import Api  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import Authority, ESCALATION, request_claim, work_claim  # noqa: E402
from effects.kinds import KINDS  # noqa: E402
from effects.leaving import Leaving  # noqa: E402
from effects.runner import Result, Runner  # noqa: E402
from effects.tools import Tools  # noqa: E402
from phone.device import USE, Device  # noqa: E402
from supervisor.config import Clone, Config, read_config  # noqa: E402
from supervisor.scan import Scanner  # noqa: E402
from supervisor.tokens import effect_problem  # noqa: E402


def _device(home: Path, credentials: list[str], run) -> Device:
    def adb(*args: str) -> tuple[int, str] | None:
        call = run([sys.executable, "-B", str(USE), *credentials, "adb", *args], 1900)
        try:
            got = json.loads(call.out)
        except ValueError:
            return None
        return (got["code"], got["out"]) if isinstance(got, dict) and got.get("state") == "ran" and type(got.get("code")) is int else None
    return Device(home, adb, credentials)


def tools(home: Path, run=run_tool, credentials: list[str] | None = None) -> Tools:
    config = read_config(home)

    def clone(repo: str) -> Clone:
        for c in config.clones if config is not None else []:
            if c.path.startswith("repos/") and (c.upstream or c.origin).endswith(f"/{repo}.git"):
                return c
        raise ValueError(f"{repo} is not a repository of this host")

    return Tools(api=Api(run), worktree=lambda repo: str(home / clone(repo).path), push_url=lambda repo: clone(repo).origin,
                 phone=_device(home, credentials or [], run))


def runner_of(home: Path, host: H.Host, config: Config, nonce: str, token: str) -> Runner:
    """For the main session of these tokens, and only while it holds the lease."""
    platform = host_platform()
    view = LedgerView(host.ledger.clone, control_branch=config.control_branch)       # the guard refreshes it
    reach = tools(home, run_tool, ["--home", str(home), "--nonce", nonce, "--token", token])
    authority, leaving = Authority(view, host.host_id, config.home_repo), Leaving(view, host.host_id, reach, Scanner(home))
    return Runner(home, host.ledger, platform,
                  guard=lambda: effect_problem(home, platform, nonce, token) or authority.halted(),
                  authority=lambda *effect: authority.why_not(*effect) or leaving.why_not(*effect), tools=reach, kinds=KINDS)


def _pair(text: str) -> tuple[str, str]:
    name, sep, value = text.partition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"{text!r} is not name=value")
    return name, value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="effects/run.py")
    sub = parser.add_subparsers(dest="what", required=True)
    do, again = sub.add_parser("do"), sub.add_parser("reconcile")
    for p in (do, again):
        p.add_argument("--home", type=Path, default=H.default_home())
        p.add_argument("--nonce", required=True)
        p.add_argument("--token", required=True)
    do.add_argument("kind")
    do.add_argument("--field", action="append", type=_pair, default=[])
    do.add_argument("--field-file", action="append", type=_pair, default=[])
    do.add_argument("--reason", required=True)
    do.add_argument("--item")
    do.add_argument("--epoch", type=int)
    do.add_argument("--escalation", action="store_true")
    do.add_argument("--request")
    return parser


def _fields(args, parser: argparse.ArgumentParser) -> dict[str, str]:
    pairs = [*args.field, *((name, Path(path).read_bytes().decode("utf-8")) for name, path in args.field_file)]
    if len({name for name, _ in pairs}) != len(pairs):
        parser.error("a field is given twice")
    return dict(pairs)


def main(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.what == "do":
        if [args.escalation, args.item is not None, args.request is not None].count(True) != 1 or (args.item is None) != (args.epoch is None):
            parser.error("give --item and --epoch, or --request, or --escalation")
        fields = _fields(args, parser)
    host, code = H.opened(args.home)
    if host is None:
        return code
    config = read_config(args.home)
    if config is None:
        print("the supervisor's configuration cannot be read")
        return H.UNREADABLE
    runner = runner_of(args.home, host, config, args.nonce, args.token)
    if args.what == "do":
        claim = ESCALATION if args.escalation else request_claim(args.request) if args.request else work_claim(args.item, args.epoch)
        result = runner.perform(args.kind, fields, args.reason, claim)
        print(json.dumps(asdict(result)))
        return 0 if result.state == "done" else 1
    results: list[Result] = runner.reconcile()
    print(json.dumps([asdict(r) for r in results]))
    return 0 if all(r.state in ("done", "void") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
