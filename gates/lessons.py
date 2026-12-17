"""What went wrong, as a lesson, closed only when it is encoded where it is enforced
: a change on the default branch of the documents or of a product, which
changes the file of the test, the check, the policy or the skill step that now stops it. A
note is no encoding, and neither is a commit that did not merge, since only a merge has
passed the gates. One JSON answer.

    lessons.py add --observation <text>
    lessons.py encode --lesson <id> --kind test|check|policy|skill --repo <owner/name> --commit <sha> --path <file>
    lessons.py list
        each with --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from gates.desk import Desk, Refused, Unjudged  # noqa: E402
from gates.mode import settings_of  # noqa: E402
from ledger import gitcmd  # noqa: E402
from ledger.records import Record  # noqa: E402

KINDS = ("test", "check", "policy", "skill")
_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")
_MOST, _TIMEOUT_S = 2000, 600


def still_open(records: list[Record]) -> list[dict]:
    # A name that is no text closes nothing and is not closed: it stays open, where the owner sees it.
    closed = {r.body.get("lesson") for r in records if r.kind == "encoding" and not r.opaque and isinstance(r.body.get("lesson"), str)}
    return [r.body for r in records if r.kind == "lesson" and not r.opaque
            and not (isinstance(r.body.get("lesson"), str) and r.body["lesson"] in closed)]


def add(desk: Desk, observation: str) -> dict:
    text = " ".join(observation.split())
    if not text or len(text) > _MOST:
        raise Refused(f"say what was observed, in at most {_MOST} characters")
    name = hashlib.sha256(f"{desk.host.host_id} {len(desk.view.all_records())} {text}".encode()).hexdigest()[:12]
    desk.append(("lesson", {"lesson": name, "observation": text}))
    return {"result": "done", "lesson": name}


def _git(clone: Path, *args: str, check: bool = True):
    return gitcmd.run(clone, *args, timeout=_TIMEOUT_S, check=check)


def encode(desk: Desk, lesson: str, kind: str, repo: str, commit: str, path: str) -> dict:
    records = desk.view.all_records()
    if lesson not in [x.get("lesson") for x in still_open(records)]:
        raise Refused(f"there is no open lesson {lesson}")
    noted = min(r.at for r in records if r.kind == "lesson" and not r.opaque and r.body.get("lesson") == lesson)
    if not _COMMIT.match(commit) or not path or path.startswith(("/", "-")) or ".." in path.split("/"):
        raise Refused("give a whole commit and a path in it")
    settings = settings_of(desk.view)
    if repo not in (settings["docs"], settings["skill"], *settings["products"]):
        raise Refused(f"{repo} is not the documents, the skill repository or a product")
    clone = desk.home / "repos" / repo.rpartition("/")[2]
    remote = "upstream" if "upstream" in _git(clone, "remote").stdout.split() else "origin"
    _git(clone, "fetch", "-q", "--no-tags", "--refmap=", remote, "+HEAD:refs/vadgr-work/lessons")
    if _git(clone, "merge-base", "--is-ancestor", commit, "refs/vadgr-work/lessons", check=False).returncode != 0:
        raise Refused(f"{commit[:12]} is not on the default branch of {repo}")
    changed = _git(clone, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-z", commit).stdout.split("\0")
    if path not in changed or _git(clone, "cat-file", "-e", f"{commit}:{path}", check=False).returncode != 0:
        raise Refused(f"{commit[:12]} does not change {path}, or removes it")
    # What was enforced before the lesson did not stop what the lesson saw.
    when = datetime.fromisoformat(_git(clone, "show", "-s", "--format=%cI", commit).stdout.strip())
    if when < datetime.fromisoformat(noted.replace("Z", "+00:00")):
        raise Refused(f"{commit[:12]} was committed before the lesson")
    desk.append(("encoding", {"lesson": lesson, "kind": kind, "repo": repo, "commit": commit, "path": path}))
    return {"result": "done"}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gates/lessons.py")
    sub = parser.add_subparsers(dest="what", required=True)
    made = {name: sub.add_parser(name) for name in ("add", "encode", "list")}
    for p in made.values():
        p.add_argument("--home", type=Path, default=H.default_home())
        p.add_argument("--nonce", required=True)
        p.add_argument("--token", required=True)
    made["add"].add_argument("--observation", required=True)
    for name in ("lesson", "repo", "commit", "path"):
        made["encode"].add_argument(f"--{name}", required=True)
    made["encode"].add_argument("--kind", required=True, choices=KINDS)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        desk.refresh()
        if args.what == "add":
            got = add(desk, args.observation)
        elif args.what == "encode":
            got = encode(desk, args.lesson, args.kind, args.repo, args.commit, args.path)
        else:
            got = {"result": "done", "open": still_open(desk.view.all_records())}
    except Refused as exc:
        got = {"result": "refused", "why": str(exc)}
    except (Unjudged, ValueError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
