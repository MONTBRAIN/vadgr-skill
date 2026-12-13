"""The review job: it installs the pinned Claude Code, gives it the prompt of one manifest on
standard input, with no tool, and writes what it printed. It holds the model's credential and no
GitHub token, so it imports nothing of the API module, and it is the one module of set one that
starts the tool.

The tool's bytes come from its vendor's download host and run only when their sha256 is the
manifest's. The answer is kept as it came: the validate job judges it.

    python -B -m verify.ask --store DIR --manifest SHA256 --out FILE
        prints answer=<sha256 of FILE>; exit 1 when the manifest cannot be read
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path

from verify import review
from verify.review import Manifest

SCHEMA = 1
NAME = "claude"
URL = "https://downloads.claude.ai/claude-code-releases/{version}/linux-x64/claude"
MOST = 2**30                  # bytes of the tool's file
CHUNK = 2**20
DOWNLOAD_S, CALL_S = 60, 1500
PROJECT = ("CLAUDE.md", ".claude", ".mcp.json")


class Failed(Exception):
    """The tool cannot be installed or started here."""


def transport() -> urllib.request.HTTPSHandler:
    """The handler that carries the download: HTTPS with the default TLS context."""
    return urllib.request.HTTPSHandler(context=ssl.create_default_context())


class _Every(urllib.request.HTTPErrorProcessor):
    """Every status comes back as an answer, so a redirect is never followed."""

    def https_response(self, request, response):
        return response


def bare(folder: Path, home: Path) -> None:
    """Failed when the session would read a file of a project or of a user."""
    for at in (folder, *folder.parents):
        for name in PROJECT:
            if os.path.lexists(at / name):
                raise Failed(f"{name} is in the working folder or above it")
    if os.path.lexists(home / ".claude"):
        raise Failed("the home folder holds .claude")


def download(version: str, sha256: str, to: Path) -> None:
    """The tool's file at that version, kept only with that sha256."""
    request = urllib.request.Request(URL.format(version=version), method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Every(), transport())
    seen, size = hashlib.sha256(), 0
    try:
        with opener.open(request, timeout=DOWNLOAD_S) as response, open(to, "wb") as out:
            if response.getcode() != 200:
                raise Failed(f"the download answered {response.getcode()}")
            while chunk := response.read(CHUNK):
                size += len(chunk)
                if size > MOST:
                    raise Failed(f"the download is over {MOST} bytes")
                seen.update(chunk)
                out.write(chunk)
    except (OSError, http.client.HTTPException) as exc:
        raise Failed(f"the download failed ({type(exc).__name__})") from None
    if seen.hexdigest() != sha256:
        raise Failed("the download does not have the constant's sha256")


def install(tool: dict, home: Path, path: str) -> Path:
    """The tool as `claude` in a folder that PATH already names; nothing runnable when it fails."""
    folder = home / ".local" / "bin"
    if str(folder) not in path.split(os.pathsep):
        raise Failed("PATH does not name the folder the tool goes into")
    if shutil.which(NAME, path=path) is not None:
        raise Failed("another claude is already on PATH")
    folder.mkdir(parents=True, exist_ok=True)
    part, target = folder / f"{NAME}.part", folder / NAME
    try:
        download(tool["version"], tool["sha256"], part)
        os.chmod(part, 0o755)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)
    return target


def call(prompt: bytes) -> tuple[str | None, str | None]:
    """The cause of a call that gave no output, or the output. A non-zero exit is the output's to say."""
    try:
        done = subprocess.run(["claude", "-p", "--model", "fable", "--effort", "high", "--output-format", "json",
                               "--tools", "", "--strict-mcp-config"], input=prompt, capture_output=True, timeout=CALL_S)
    except subprocess.TimeoutExpired:
        return "time", None
    except OSError:
        return "tool", None
    return None, done.stdout.decode("utf-8", "replace")


def ask(m: Manifest, digest: str, store: Path, folder: Path, home: Path, path: str) -> tuple[str | None, str | None]:
    """(cause, output) of the one call over the manifest; a cause when there was none."""
    if m.stop is not None:
        return m.stop, None

    def stored(sha256: str) -> bytes:
        data = (store / sha256).read_bytes()
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError("a file of the store does not have its hash")
        return data

    prompt = review.prompt(m, digest, stored)
    if prompt is None:
        return "input", None
    try:
        bare(folder, home)
        install(m.tool, home, path)
    except (Failed, OSError) as exc:
        print(f"no call: {exc}", file=sys.stderr)
        return "tool", None
    return call(prompt)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.ask")
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        m = review.read((args.store / args.manifest).read_bytes(), args.manifest)
        cause, out = ask(m, args.manifest, args.store, Path.cwd(), Path.home(), os.environ.get("PATH", ""))
    except (OSError, ValueError) as exc:
        print(f"the review job failed: {exc}", file=sys.stderr)
        return 1
    data = json.dumps({"schema": SCHEMA, "manifest": args.manifest, "cause": cause, "out": out}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True).encode("ascii")
    args.out.write_bytes(data)
    print(f"answer={hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
