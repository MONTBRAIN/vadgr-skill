"""What may not leave this machine: a credential, and what names a machine of a tailnet. A reason
names the file and the shape of a credential, and never its value."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Callable

from ledger import gitcmd
from scripts.check_style import DASHES, ENCODED

_TIMEOUT_S = 300
_SHAPES = {
    "a GitHub token": re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}"),
    "a model service key": re.compile(rb"sk-((proj|svcacct|admin|ant)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9_-]{32,})"),
    "a Google key": re.compile(rb"AIza[0-9A-Za-z_-]{30,}"),
    "a tailnet key": re.compile(rb"tskey-[a-z]+-[A-Za-z0-9-]{16,}"),
    "a cloud access key": re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    "a signed token": re.compile(rb"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"),
    "a private key": re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
}
_TAILNET = re.compile(
    rb"(?<![\d.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}(?!\.?\d)"
    rb"|fd7a:115c:a1e0:[0-9a-f:]*[0-9a-f]"
    rb"|(?<![a-z0-9.-])(?:[a-z0-9-]+\.)*(?:tail[0-9a-f]{3,}|[a-z]+-[a-z]+)\.ts\.net(?![a-z0-9-])", re.IGNORECASE)
_NO_MACHINE = (b"100.64.0.0", b"100.100.100.100")           # the start of the range, and the resolver that each tailnet has
_WHOLE_KEY = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.DOTALL)
_NAMES = re.compile(r"(^|/)(\.env(\.[^/]*)?|id_(rsa|dsa|ecdsa|ed25519)|[^/]*\.(pem|key|p12|pfx|jks|keystore))$", re.IGNORECASE)
_HARMLESS = re.compile(r"\.(example|sample|template)$", re.IGNORECASE)
_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
# A shorter value is a word that any text may hold.
_SHORTEST, _AT_ONCE = 12, 100
_EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"          # the tree with nothing in it


def readings(data: bytes) -> list[bytes]:
    """The bytes, and a text of two bytes for each letter as one of a single byte."""
    return [data, data.replace(b"\0", b"")] if b"\0" in data else [data]


def tailnet(data: bytes, known: Callable[[str], bool] = lambda one: False) -> str | None:
    """The first address or name of a machine of a tailnet that is not known already."""
    found = (m.group().decode() for text in readings(data) for m in _TAILNET.finditer(text) if m.group() not in _NO_MACHINE)
    return next((one for one in found if not known(one)), None)


def read_blobs(path: Path, blobs: list[str]) -> list[bytes]:
    call = subprocess.run(["git", "cat-file", "--batch"], cwd=path, input="".join(b + "\n" for b in blobs).encode(),
                          capture_output=True, check=True, timeout=_TIMEOUT_S, env=gitcmd.environment(),
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out, at = [], 0
    for blob in blobs:
        end = call.stdout.index(b"\n", at)
        found = call.stdout[at:end].split()
        if len(found) != 3 or found[0].decode() != blob:
            raise ValueError(f"{blob} cannot be read")
        size = int(found[2])
        out.append(call.stdout[end + 1:end + 1 + size])
        at = end + 1 + size + 1
    return out


# For `git rev-list`. Under `refs/vadgr-work` is only what was fetched from a remote: the upstream has commits that a
# fork may not have yet. What comes back from a damaged clone or from the store is elsewhere, so it is scanned again.
NOT_ON_A_REMOTE = ("--not", "--remotes", "--glob=refs/vadgr-work/*")


class Scanner:
    def __init__(self, home: Path):
        self._home = Path(home)

    def _values(self) -> list[bytes]:
        texts = [os.environ.get(name, "") for name in _VARIABLES]
        folder = self._home / "credentials"
        for path in folder.iterdir() if folder.is_dir() else []:
            if path.is_file():
                texts += path.read_text(encoding="utf-8", errors="replace").splitlines()
        return [t.strip().encode() for t in texts if len(t.strip()) >= _SHORTEST]

    def _added(self, path: Path, parent: str, commit: str) -> list[tuple[str, str]]:
        raw = gitcmd.run(path, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", parent, commit,
                         timeout=_TIMEOUT_S).stdout
        parts, out = raw.split("\0"), []
        for meta, name in zip(parts[::2], parts[1::2]):
            _, mode, _, blob, status = meta.lstrip(":").split()
            if status != "D" and mode != "160000":
                out.append((blob, name))
        return out

    def __call__(self, path: Path, parent: str, commit: str) -> str | None:
        """What the commit adds to its parent, and what each commit before it adds that no
        remote has: those travel with it."""
        before = gitcmd.run(Path(path), "rev-list", "--parents", parent, *NOT_ON_A_REMOTE, timeout=_TIMEOUT_S).stdout.splitlines()
        pairs = [(parent, commit)] if parent != commit else []
        for line in before:
            one, *parents = line.split()
            pairs.append((parents[0] if parents else _EMPTY, one))
        return next((why for old, new in pairs for why in [self._one(Path(path), old, new)] if why is not None), None)

    def _one(self, path: Path, parent: str, commit: str) -> str | None:
        added, values = self._added(path, parent, commit), self._values()
        for _, name in added:
            if _NAMES.search(name) and not _HARMLESS.search(name):
                return f"{name} is a credential by its name"
        for start in range(0, len(added), _AT_ONCE):
            some = added[start:start + _AT_ONCE]
            for (_, name), data in zip(some, read_blobs(Path(path), [b for b, _ in some])):
                why = self._held(name, data, values)
                if why is not None:
                    return why
        return None

    def found(self, name: str, data: bytes) -> str | None:
        return self._held(name, data, self._values())

    def hidden(self, text: str) -> str:
        """The text with nothing that may not leave, for a report that must arrive."""
        text = text.replace("\0", "")
        for sign in (*DASHES, *ENCODED):
            text = re.sub(re.escape(sign), "-", text, flags=re.IGNORECASE)
        data = _WHOLE_KEY.sub(b"<credential>", text.encode("utf-8", "replace"))
        for pattern in (*_SHAPES.values(), *(re.compile(re.escape(v)) for v in sorted(self._values(), key=len, reverse=True))):
            data = pattern.sub(b"<credential>", data)
        return _TAILNET.sub(lambda m: m.group() if m.group() in _NO_MACHINE else b"<tailnet address>", data).decode()

    @staticmethod
    def _held(name: str, data: bytes, values: list[bytes]) -> str | None:
        for text in readings(data):
            for shape, pattern in _SHAPES.items():
                if pattern.search(text):
                    return f"{name} holds {shape}"
            if any(v in text for v in values):
                return f"{name} holds a credential of this host"
        return None
