"""What one host asks of another through the ledger, and how the other takes it
. One JSON answer.

    handoff.py list
    handoff.py open --id <id>
    handoff.py request --key <worktree> --what code-review|closing --host <host>
    handoff.py request --key <worktree> --what approval
    handoff.py collect --key <worktree>
        each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.clones import discard  # noqa: E402
from gates import repo  # noqa: E402
from gates.desk import Desk, Refused, Unjudged  # noqa: E402
from gates.repo import Context  # noqa: E402
from ledger import gitcmd  # noqa: E402
from obligations import carry, heads  # noqa: E402
from obligations.named import Asked, named  # noqa: E402
from obligations.owed import planned  # noqa: E402
from supervisor.blocked import stopped  # noqa: E402
from supervisor.snapshot import Worktree  # noqa: E402
from verify import cells  # noqa: E402
from verify.cells import ATTRIBUTES  # noqa: E402

_TIMEOUT_S = 600
REQUESTS = ("code-review", "closing", "approval")


def asked(desk: Desk) -> list[Asked]:
    return [a for a in named(desk.view.all_records(), desk.host.host_id) if a.left]


def find(desk: Desk, name: str, *what: str) -> Asked:
    found = [a for a in asked(desk) if a.id == name and a.body["what"] in what]
    if not found:
        raise Unjudged("this host was not asked for that, or it is answered")
    return found[0]


def context(desk: Desk, one: Asked) -> Context:
    """A tree of this host's own at exactly that head, which the branch must hold."""
    b = one.body
    clone = desk.home / "repos" / b["repo"].rpartition("/")[2]

    def git(*args: str, check: bool = True):
        return gitcmd.run(clone, *args, timeout=_TIMEOUT_S, check=check)

    # Refs of this call alone, so that two at once, of one head or two, never move or remove
    # each other's, and a name that no ref of an older skill stands in the way of.
    mine = uuid.uuid4().hex[:12]
    asked_ref, base_ref = f"refs/vadgr-work/asked-{mine}", f"refs/vadgr-work/asked-base-{mine}"
    try:
        git("fetch", "-q", "--no-tags", "--refmap=", "origin", f"+refs/heads/{b['branch']}:{asked_ref}")
        if git("merge-base", "--is-ancestor", b["head"], asked_ref, check=False).returncode != 0:
            raise Unjudged("the branch does not hold that head")
        remote = "upstream" if "upstream" in git("remote").stdout.split() else "origin"
        git("fetch", "-q", "--no-tags", "--refmap=", remote, f"+HEAD:{base_ref}")
        base = git("merge-base", b["head"], base_ref).stdout.strip()
    finally:
        for name in (asked_ref, base_ref):
            git("update-ref", "-d", name, check=False)
    tree = repo.exact_tree(clone, desk.home / "asked" / f"{clone.name}-{b['head'][:12]}", b["head"])
    worktree = Worktree(tree, clone.name, b["item"], b["branch"], b["epoch"])
    return Context(desk.home, worktree, base, b["head"], None)


# -- by the assignee -----------------------------------------------------------------------

def request(desk: Desk, c: Context, what: str, host: str) -> dict:
    records = desk.view.all_records()
    item, book = planned(records, c)
    more = {}
    if what == "approval":
        lease, done = desk.view.lease(), cells.approved(records, item.item)
        host = "" if lease is None else lease.holder           # nobody else approves one
        more = {"exclusions": [[*place, why] for place, why in book.excluded.items() if (*place, why) not in done]}
        if not more["exclusions"]:
            raise Unjudged("each exclusion of the matrix is approved")
    rows = {h["host_id"]: h["machine_id"] for h in (desk.view.host_map() or {"hosts": []})["hosts"]}
    if host not in rows or (what == "code-review" and rows[host] == rows.get(desk.host.host_id)):
        raise Unjudged(f"{host} cannot be asked for that")
    pushed = gitcmd.run(c.tree, "ls-remote", "origin", f"refs/heads/{c.worktree.branch}", timeout=_TIMEOUT_S).stdout.split("\t")[0]
    if pushed != c.head:
        raise Unjudged("that head is not pushed")
    desk.append(("request", {"item": item.item, "epoch": item.epoch, "head": c.head, "qualified": heads.qualified(c.tree, c.head),
                             "what": what, "host": host, "repo": item.repo, "branch": c.worktree.branch, **more}))
    return {"result": "done"}


def collect(desk: Desk, c: Context) -> dict:
    """All the files of the results of this head, each with its hash. Nothing is placed
    until every one is checked and written whole. The folder's .gitattributes goes with them,
    at its top, which the conductor copies to the top of the item's folder in the documents."""
    records = desk.view.all_records()
    item, _ = planned(records, c)
    qualified, scratch, got = heads.qualified(c.tree, c.head), desk.home / "carry.git", {}
    # Names as text: a Windows path compares without case, so two names could become one key.
    names: list[str] = []
    folder = desk.home / "evidence" / item.item
    # The store holds one ref of each host and part, so the newest record of each.
    newest = {(r.host, r.body["part"]): r for r in records if r.kind == "cell" and not r.opaque and r.host != desk.host.host_id
              and r.body.get("item") == item.item and r.body.get("qualified") == qualified}
    for r in newest.values():
        wanted = {one["name"]: one["sha256"] for row in r.body["cells"].values() for one in row["evidence"]}
        files = carry.fetch(desk.config.store_url, scratch, item.item, r.host, r.body["part"]) if wanted else {}
        for name, sha in wanted.items():
            if not carry.portable(name):
                raise Unjudged(f"{r.host} {r.body['part']}: {name!r} is no name that every platform can write")
            if hashlib.sha256(files.get(name, b"")).hexdigest() != sha:
                raise Unjudged(f"{r.host} {r.body['part']}: {name} is not what was recorded")
            names.append(f"{r.host}/{r.body['part']}/{name}")
            got[Path(r.host) / r.body["part"] / name] = files[name]
    same = carry.case_clash(names)
    if same is not None:
        raise Unjudged(f"{same} is one file on Windows and macOS with another name")
    _place(folder, {Path(".gitattributes"): ATTRIBUTES, **got})
    return {"result": "done", "files": [str(folder / path) for path in got]}


def _place(folder: Path, got: dict[Path, bytes]) -> None:
    """Every file is written in a folder of its own first, so nothing is placed until all of
    them are whole, and a name can never meet a staged one."""
    folder.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".collect-", dir=folder))
    try:
        for path, data in got.items():
            (stage / path).parent.mkdir(parents=True, exist_ok=True)
            (stage / path).write_bytes(data)
        for path in got:
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / path, folder / path)
    finally:
        discard(stage)


# -- the command ---------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="obligations/handoff.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("list", "open", "request", "collect")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        p.add_argument("--nonce", required=True)
        p.add_argument("--token", required=True)
    made["open"].add_argument("--id", required=True)
    for name in ("request", "collect"):
        made[name].add_argument("--key", required=True)
    made["request"].add_argument("--what", required=True, choices=REQUESTS, dest="asked")
    made["request"].add_argument("--host", default="", help="for a review or a closing pass")
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        desk.refresh()
        if args.what == "list":
            still = stopped(desk.view.all_records())         # what was asked for a blocked item waits with it
            got = {"result": "done", "open": [{**a.shown(), "left": a.left} for a in asked(desk) if a.body["item"] not in still]}
        elif args.what == "open":
            c = context(desk, find(desk, args.id, "cells", "wsl-archive", *REQUESTS))
            got = {"result": "open", "path": str(c.tree), "head": c.head, "base": c.base}
        else:
            c = repo.context(desk, args.key, None, merged=True)
            got = request(desk, c, args.asked, args.host) if args.what == "request" else collect(desk, c)
    except (Unjudged, Refused, ValueError, KeyError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] in ("done", "open") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
