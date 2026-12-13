"""The conductor gives itself an item under an epoch.
 One JSON answer on standard output.

    assign.py --item <id> --repos <owner/name,owner/name> --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from effects.authority import Authority  # noqa: E402
from effects.branches import item_id_problem  # noqa: E402
from ledger import gitcmd, lease as L  # noqa: E402
from ledger.store import PushOutcome  # noqa: E402
from supervisor.lead import believed  # noqa: E402
from supervisor.machine import boot_id  # noqa: E402
from supervisor.config import read_config  # noqa: E402
from supervisor.state import State  # noqa: E402
from supervisor.tokens import main_problem  # noqa: E402
from verify.records import ITEM_ID  # noqa: E402

_REPO = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


def _refused(why: str) -> dict:
    return {"state": "refused", "why": why}


def assign(args, host: H.Host, config) -> dict:
    platform, repos = host_platform(), [r for r in args.repos.split(",") if r]
    if not ITEM_ID.match(args.item) or not repos or not all(_REPO.match(r) for r in repos):
        return _refused("give an item id and its repositories as owner/name")
    why = item_id_problem(args.item)
    if why is not None:
        return _refused(why)
    why = main_problem(args.home, platform, args.nonce, args.token)
    if why is not None:
        return _refused(why)
    if not believed(State(args.home), boot_id(platform), monotonic())[0]:
        return _refused("this host does not conduct")
    view = LedgerView(host.ledger.clone, control_branch=config.control_branch)
    why = Authority(view, host.host_id, config.home_repo).halted()      # it fetches
    if why is not None:
        return _refused(why)
    rows = [r for r in view.all_records() if r.kind == "assignment" and r.body.get("item") == args.item]
    if any(r.opaque for r in rows):
        # A newer host may hold it, so it is neither taken nor believed.
        return _refused(f"an assignment of {args.item} cannot be read")
    found = [r.body for r in rows]
    newest = max((b["epoch"] for b in found if type(b.get("epoch")) is int), default=0)
    if found:
        holders = {b.get("host") for b in found if b.get("epoch") == newest}
        if holders != {host.host_id}:
            return _refused(f"{args.item} is of another host")
        return {"state": "assigned", "item": args.item, "epoch": newest}
    try:
        outcome = L.conductor_record(host.ledger, "assignment", {"item": args.item, "host": host.host_id, "epoch": 1,
                                                                 "repos": repos})
    except (L.NotHolder, gitcmd.GitError, OSError) as exc:
        return _refused(str(exc))
    if outcome is not PushOutcome.PUSHED:
        return _refused(f"the ledger push is {outcome.value}")
    return {"state": "assigned", "item": args.item, "epoch": 1}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="supervisor/assign.py")
    parser.add_argument("--home", type=Path, default=H.default_home())
    for name in ("item", "repos", "nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    config = read_config(args.home)
    got = _refused("the supervisor's configuration cannot be read") if config is None else assign(args, host, config)
    print(json.dumps(got))
    return 0 if got["state"] == "assigned" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
