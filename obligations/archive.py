"""The WSL archive of one qualified head: built by a Linux host, fetched by the WSL host,
each by its hash. One JSON answer.

    archive.py build --id <what was asked>
    archive.py fetch --id <what was asked>
        each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform as machine_platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H, shelf, work  # noqa: E402
from commands.admission import scrubbed  # noqa: E402
from commands.clones import discard  # noqa: E402
from commands.gone import retired  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.procs import Tree  # noqa: E402
from gates.desk import Desk, Unjudged  # noqa: E402
from gates.items import current  # noqa: E402
from ledger import gitcmd  # noqa: E402
from obligations import heads  # noqa: E402
from obligations.handoff import context, find  # noqa: E402
from obligations.named import Asked  # noqa: E402
from verify import cells  # noqa: E402
from verify.records import Record, in_order  # noqa: E402

NONE = "no producer for the WSL archive"
_COPY_S, _BUILD_S = 1800, 14400
# Nobody is there to accept a host key. The tailnet says which machine answers, nothing secret is sent, and the
# hash on the ledger judges the bytes.
_SSH = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={os.devnull}", "-o", "LogLevel=ERROR"]


@dataclass(frozen=True)
class Producer:
    command: list[str]
    makes: str

    def run(self, source: Path, env: dict[str, str], log: Path, minor: str) -> str | None:
        words = {"{minor}": minor, "{arch}": machine_platform.machine()}
        command = [words.get(part, part) for part in self.command]
        tool = shutil.which(command[0], path=env.get("PATH")) or command[0]
        with open(log, "wb") as out:
            running = Tree([tool, *command[1:]], cwd=source, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
            try:
                code = running.process.wait(timeout=_BUILD_S)
            except subprocess.TimeoutExpired:
                return f"past its time limit of {_BUILD_S} s"
            finally:
                running.end()
        return None if code == 0 else f"exit {code}"


PRODUCERS = {"vadgr": Producer(["sh", "packaging/wsl/build.sh", "{minor}", "{arch}"], "target/package/*-wsl-*.tar.gz")}


def _durable(data: bytes, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# -- on the Linux host -------------------------------------------------------------------

def build(desk: Desk, one: Asked) -> dict:
    if host_platform() != "linux":
        raise Unjudged("only a Linux host builds the WSL archive")
    c = context(desk, one)
    item = current(desk.view.all_records(), one.body["item"])
    producer = PRODUCERS.get(c.worktree.repo)
    if producer is None or item is None:
        raise Unjudged(f"{c.worktree.repo} has no producer of a WSL archive")
    qualified = heads.qualified(c.tree, c.head)
    # A folder of its own for each attempt, so that a build that crashed leaves nothing in the way.
    folder = desk.home / "builds"
    folder.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{qualified[:12]}-", dir=folder))
    source, temp = work / "source", work / "tmp"
    for path in (source, temp):
        path.mkdir()
    heads.export(c.tree, c.head, source)
    env = {**scrubbed(os.environ, "linux", desk.home), "TMPDIR": str(temp)}
    why = producer.run(source, env, work / "build.log", item.minor)
    made = [path for path in source.glob(producer.makes) if path.is_file()]
    if why is None and len(made) != 1:
        why = f"it made {len(made)} archives and not one"
    if why is not None:
        for path in (source, temp):
            discard(path)
        # Its own ledger, which has also what no push has brought out yet.
        if why not in [r.body.get("why") for r in desk.host.ledger.records(desk.host.host_id) if _is_failure(r, item.item, qualified)]:
            desk.append(("archive-failed", {"item": item.item, "epoch": one.body["epoch"], "qualified": qualified, "why": why}))
        raise Unjudged(f"{why}; {work / 'build.log'}")
    data = made[0].read_bytes()
    sha, place = hashlib.sha256(data).hexdigest(), f"artifacts/{qualified[:16]}/{made[0].name}"
    _durable(data, shelf.HOME / place)
    shelf.show(shelf.HOME / place)
    desk.append(("archive", {"item": item.item, "epoch": one.body["epoch"], "head": c.head, "qualified": qualified,
                             "name": made[0].name, "place": place, "sha256": sha, "size": len(data)}))
    discard(work)
    return {"result": "built", "sha256": sha}


def _failed(records: list[Record], item: str, qualified: str) -> Record | None:
    """The newest word of a builder that could not."""
    return next((r for r in reversed(in_order(records)) if _is_failure(r, item, qualified)), None)


def _is_failure(r: Record, item: str, qualified: str) -> bool:
    return r.kind == "archive-failed" and not r.opaque and (r.body.get("item"), r.body.get("qualified")) == (item, qualified)


# -- on the WSL host ----------------------------------------------------------------------

def copy(peer: str, place: str, dest: Path) -> str | None:
    """Over the tailnet, as the account that can read the artifacts and nothing else."""
    call = run_tool(["scp", "-q", *_SSH, f"{shelf.ACCOUNT}@{peer}:{place}", str(dest)], _COPY_S)
    return None if call.code == 0 else call.why


def present(peer: str, place: str) -> bool | None:
    """Whether the builder holds that file, or None when it does not answer."""
    call = run_tool(["ssh", *_SSH, "-o", "ConnectTimeout=20", f"{shelf.ACCOUNT}@{peer}", "test", "-f", place], 60)
    return True if call.code == 0 else False if call.code == 1 else None


def fetch(desk: Desk, one: Asked) -> dict:
    found = cells.archive(desk.view.all_records(), one.body["item"], one.body["qualified"])
    if found is None:
        last = _failed(desk.view.all_records(), one.body["item"], one.body["qualified"])
        raise Unjudged(NONE if last is None else f"{NONE}: {last.host} says {last.body.get('why')}")
    body, builder = found.body, found.host
    dest = local(desk.home, body)
    if not dest.exists():
        peer = next((h["hostname"] for h in (desk.view.host_map() or {"hosts": []})["hosts"] if h["host_id"] == builder), None)
        if peer is None:
            _lost(desk, one, builder, found.id, "off the host map")
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(dest.name + ".partial")
        desk.halted()
        why = copy(peer, body["place"], partial)
        there = present(peer, body["place"]) if why is not None else True
        if there is None:
            gone = _gone(desk, builder)
            if gone is not None:
                _lost(desk, one, builder, found.id, gone)
            raise Unjudged(f"{builder} cannot be reached: {why}")
        if there and why is not None:
            partial.unlink(missing_ok=True)
            raise Unjudged(f"the copy failed and is tried again: {why}")
        data = partial.read_bytes() if why is None else b""
        partial.unlink(missing_ok=True)
        if why is not None or hashlib.sha256(data).hexdigest() != body["sha256"]:
            _refuse(desk, one, builder, found.id, "the archive is not what was recorded")
            raise Unjudged(why or "the hash of the copy is not the one that was recorded")
        _durable(data, dest)
    return {"result": "fetched", "path": str(dest), "sha256": body["sha256"]}


def local(home: Path, body: dict) -> Path:
    """Where the WSL host keeps the bytes of a recorded archive, by their hash."""
    return home / "archives" / body["sha256"] / body["name"]


def _gone(desk: Desk, builder: str) -> str | None:
    records, lease = desk.view.all_records(), desk.view.lease()
    if builder in retired(records):
        return "retired"
    how = work.word(records, builder, lease.holder if lease is not None else None, desk.view.now(), desk.view.constants())
    return how if how == "dead" else None


def _lost(desk: Desk, one: Asked, builder: str, record: str, how: str) -> NoReturn:
    """The conductor gives what a host that is gone owes to a live one of its platform."""
    _refuse(desk, one, builder, record, f"the host that built it is {how}")
    raise Unjudged(f"{builder}, which built the archive, is {how}: it is owed again")


def _refuse(desk: Desk, one: Asked, builder: str, record: str, why: str) -> None:
    """The archive is owed again, and that record does not answer."""
    rows = [r.body for r in desk.view.all_records() if r.kind == "obligation" and not r.opaque and r.body.get("what") == "wsl-archive"
            and r.body.get("item") == one.body["item"] and r.body.get("qualified") == one.body["qualified"]]
    refused = sorted({record, *(s for row in rows for s in row.get("refused", []))})
    desk.append(("obligation", {**one.body, "what": "wsl-archive", "host": builder, "platform": "linux", "parts": [],
                                "why": why, "refused": refused}))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="obligations/archive.py")
    parser.add_argument("what", choices=("build", "fetch"))
    parser.add_argument("--home", type=Path, default=H.default_home())
    for name in ("id", "nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        desk.refresh()
        got = build(desk, find(desk, args.id, "wsl-archive")) if args.what == "build" else fetch(desk, find(desk, args.id, "cells"))
    except (Unjudged, ValueError, KeyError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] in ("built", "fetched") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
