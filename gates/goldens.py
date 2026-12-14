"""The reference images that the goldens workflow made for one head, over those of the worktree. The
session looks at them and commits. One JSON answer.

    goldens.py take --key <worktree> --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.clones import discard  # noqa: E402
from commands.probes import run_tool, save  # noqa: E402
from commands.protections import Api  # noqa: E402
from gates import repo  # noqa: E402
from gates.desk import Desk, Unjudged  # noqa: E402
from ledger import gitcmd  # noqa: E402
from oracle.answers import body  # noqa: E402

_WORKFLOW, _ARTIFACT, _PLACE = "goldens.yml", "goldens", "test/golden"
_IMAGE = re.compile(r"\Agoldens/[a-z0-9][a-z0-9_.-]*\.png\Z")
_PNG, _DIGEST = b"\x89PNG\r\n\x1a\n", re.compile(r"\Asha256:([0-9a-f]{64})\Z")
_MOST, _BYTES, _TIMEOUT_S = 1000, 200 * 2 ** 20, 1800
_LARGE = "the artifact has no size, or is larger than any set of images"


def _rows(api: Api, path: str, key: str) -> list[dict]:
    answer = body(api, path)
    rows = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and type(r.get("id")) is int for r in rows):
        raise Unjudged(f"{path} cannot be read")
    return sorted(rows, key=lambda r: r["id"], reverse=True)


def made(api: Api, full: str, head: str) -> dict:
    """The newest artifact of the newest successful run of the workflow on exactly that head."""
    runs = [r for r in _rows(api, f"repos/{full}/actions/workflows/{_WORKFLOW}/runs?head_sha={head}&per_page=100", "workflow_runs")
            if r.get("head_sha") == head and (r.get("status"), r.get("conclusion")) == ("completed", "success")]
    if not runs:
        raise Unjudged(f"{_WORKFLOW} has no successful run on {head[:12]}")
    found = [a for a in _rows(api, f"repos/{full}/actions/runs/{runs[0]['id']}/artifacts?per_page=100", "artifacts")
             if a.get("name") == _ARTIFACT and a.get("expired") is False]
    if not found or _DIGEST.match(str(found[0].get("digest"))) is None:
        raise Unjudged(f"run {runs[0]['id']} has no artifact {_ARTIFACT} with a digest, or it has expired")
    if not isinstance(found[0].get("size_in_bytes"), int) or found[0]["size_in_bytes"] > _BYTES:
        raise Unjudged(_LARGE)
    return found[0]


def images(path: Path) -> dict[str, bytes]:
    """The images of the zip. Only a plain name in the one folder is taken, so no entry can leave it."""
    with zipfile.ZipFile(path) as z:
        rows = [row for row in z.infolist() if _IMAGE.match(row.orig_filename)]
        if len(rows) > _MOST or sum(row.file_size for row in rows) > _BYTES:
            raise Unjudged(_LARGE)
        if not rows or len({row.filename for row in rows}) != len(rows):
            raise Unjudged("the artifact holds no image, or one of them twice")
        found = {row.filename: z.read(row) for row in rows}
    bad = next((name for name, data in found.items() if not data.startswith(_PNG)), None)
    if bad is not None:
        raise Unjudged(f"{bad} is no PNG")
    return found


def take(desk: Desk, key: str, api: Api) -> dict:
    c = repo.context(desk, key, None)
    clone = next((k for k in desk.config.clones if k.path == f"repos/{c.worktree.repo}"), None)
    if clone is None:
        raise Unjudged(f"{c.worktree.repo} is no clone of this host")
    full = "/".join((clone.upstream or clone.origin).removesuffix(".git").split("/")[-2:])
    artifact = made(api, full, c.head)
    work = Path(tempfile.mkdtemp(prefix="goldens-", dir=desk.home))
    try:
        kept = work / "goldens.zip"
        got = save(["gh", "api", f"repos/{full}/actions/artifacts/{artifact['id']}/zip"], kept, _TIMEOUT_S)
        if got.code != 0:
            raise Unjudged(f"the artifact cannot be downloaded: {got.why}")
        if "sha256:" + hashlib.sha256(kept.read_bytes()).hexdigest() != artifact["digest"]:
            raise Unjudged("the hash of the download is not the digest of the artifact")
        new = images(kept)
        root = c.tree / _PLACE
        if (root / "goldens").resolve() != c.tree.resolve() / _PLACE / "goldens":
            raise Unjudged(f"a folder of {_PLACE} is a link")
        there = {path.relative_to(root).as_posix() for path in (root / "goldens").glob("*.png")}
        changed = sorted(name for name, data in new.items() if name not in there or (root / name).read_bytes() != data)
        for name in changed:
            target = root / name
            whole = work / "image"
            whole.write_bytes(new[name])
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(whole, target)
        return {"result": "taken", "head": c.head, "changed": changed, "not_in_the_artifact": sorted(there - set(new))}
    finally:
        discard(work)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gates/goldens.py")
    parser.add_argument("what", choices=("take",))
    parser.add_argument("--home", type=Path, default=H.default_home())
    for name in ("key", "nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        got = take(Desk(args.home, host, args.nonce, args.token), args.key, Api(run_tool))
    except (Unjudged, ValueError, KeyError, RuntimeError, zipfile.BadZipFile, zlib.error, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] == "taken" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
