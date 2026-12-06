"""Evidence files of one host and one part, as a ref of the snapshot store.
Their bytes are kept as they are."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from ledger import gitcmd
from supervisor.scan import read_blobs

_TIMEOUT_S = 600
_PART = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")


_RESERVED = re.compile(r"\A(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|\Z)", re.IGNORECASE)


def portable(name: str) -> bool:
    """A relative path that Windows, Linux and macOS each write as the same file."""
    return bool(name) and all(_PART.match(part) and not part.endswith(".") and not _RESERVED.match(part)
                              for part in name.split("/"))


def case_clash(names: list[str]) -> str | None:
    """A name that another one of them equals, or equals but for case, which Windows and macOS
    write as the same file. Windows resolves the two to one name, so a name twice is one too."""
    seen: set[str] = set()
    for name in names:
        if name.casefold() in seen:
            return name
        seen.add(name.casefold())
    return None


def ref(item: str, host: str, part: str) -> str:
    for name in (item, host, part):
        if not _PART.match(name) or ".." in name or name.endswith((".", ".lock")):
            raise ValueError(f"{name!r} makes no ref name")
    return f"refs/vadgr/evidence/{item}/{host}/{part}"


def _git(scratch: Path, *args: str, **env: str) -> str:
    identity = {"GIT_AUTHOR_NAME": "vadgr", "GIT_AUTHOR_EMAIL": "vadgr@vadgr.invalid",
                "GIT_COMMITTER_NAME": "vadgr", "GIT_COMMITTER_EMAIL": "vadgr@vadgr.invalid"}
    return gitcmd.run(scratch, *args, timeout=_TIMEOUT_S, env={**identity, **env}).stdout.strip()


def _scratch(path: Path) -> Path:
    if not (path / "HEAD").exists():
        path.mkdir(parents=True, exist_ok=True)
        _git(path, "init", "-q", "--bare")
    return path


def push(store_url: str, scratch: Path, item: str, host: str, part: str, folder: Path, names: list[str]) -> None:
    place = ref(item, host, part)
    _scratch(scratch)
    with tempfile.TemporaryDirectory(prefix="vadgr-index-") as temp:
        index = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        for name in sorted(set(names)):
            blob = _git(scratch, "hash-object", "-w", "--no-filters", "--", str((folder / name).resolve()))
            _git(scratch, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", **index)
        tree = _git(scratch, "write-tree", **index)
    commit = _git(scratch, "commit-tree", tree, "-m", f"evidence of {item} {part} by {host}")
    _git(scratch, "push", "-q", "--no-verify", store_url, f"+{commit}:{place}")


def fetch(store_url: str, scratch: Path, item: str, host: str, part: str) -> dict[str, bytes]:
    _git(_scratch(scratch), "fetch", "-q", "--no-tags", "--refmap=", store_url, f"+{ref(item, host, part)}:refs/vadgr/carried")
    rows = [row for row in gitcmd.run(scratch, "ls-tree", "-r", "-z", "refs/vadgr/carried", timeout=_TIMEOUT_S).stdout.split("\0") if row]
    blobs = [row.partition("\t")[0].split()[2] for row in rows]
    return dict(zip((row.partition("\t")[2] for row in rows), read_blobs(scratch, blobs))) if blobs else {}
