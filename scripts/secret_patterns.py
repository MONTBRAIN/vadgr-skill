#!/usr/bin/env python3
"""Find credentials in tracked files, in a range of commits and in a GitHub event's text.

The secret-scan workflow runs this through `scripts/ci_gates.py`. `scripts/check_no_secrets.py` is
the local command around it: it adds the exact values of a local environment file, which a
workflow never has, and the owner-only check of that file.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys


PATTERNS = {
    "OpenAI or Anthropic API key": re.compile(
        rb"sk-((proj|svcacct|admin|ant)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9_-]{32,})"
    ),
    "Google API key": re.compile(rb"AIza[0-9A-Za-z_-]{30,}"),
    # OAuth access and identity tokens are the credential this daemon mints at
    # runtime; they never appear in an env file, so only a shape check can
    # catch one. The signature floor keeps unsigned test tokens out.
    "signed JWT": re.compile(rb"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"),
    "GitHub token": re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}"),
    "GitHub fine-grained token": re.compile(rb"github_pat_[A-Za-z0-9_]{50,}"),
    "Tailscale key": re.compile(rb"tskey-[a-z]+-[A-Za-z0-9-]{16,}"),
    "private key": re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
}
KNOWN_TEST_VALUES = (b"sk-ant-oat01-" + b"VERYSECRETTOKEN",)
def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        check=check,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def commits_for(git_range: str | None) -> list[str]:
    if not git_range:
        return []
    left = git_range.split("..", 1)[0]
    if not left or set(left) == {"0"}:
        return ["HEAD"]
    result = git("rev-list", "--reverse", git_range, check=False)
    if result.returncode != 0:
        raise RuntimeError("the requested Git range is not available")
    commits = result.stdout.decode().splitlines()
    return commits or ["HEAD"]


def tracked_paths(commit: str) -> list[str]:
    output = git("ls-tree", "-r", "-z", "--name-only", commit).stdout
    return [item.decode(errors="surrogateescape") for item in output.split(b"\0") if item]


def unsafe_env_path(path: str) -> bool:
    name = pathlib.PurePosixPath(path).name
    return (name == ".env" or name.startswith(".env.")) and name != ".env.example"


def _lines(data: bytes) -> list[bytes]:
    """The lines of a text in any width: UTF-16 has a NUL byte beside each ASCII one."""
    return data.replace(b"\0", b"").splitlines()


def has_unallowed_match(pattern: re.Pattern[bytes], line: bytes) -> bool:
    for value in KNOWN_TEST_VALUES:
        line = line.replace(value, b"")
    return pattern.search(line) is not None


def pattern_paths(commit: str, label: str, pattern: re.Pattern[bytes]) -> list[str]:
    """The files of the commit that hold the pattern: those that git grep finds, binary ones
    too, and those the commit changed, read in any width, which git grep cannot."""
    result = git(
        "grep", "-l", "-z", "-E", "-e", pattern.pattern.decode(), commit, "--", check=False
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git grep failed for {label}")
    names = {item[len(commit) + 1:] for item in result.stdout.split(b"\0") if item}
    changed = git("diff-tree", "-m", "--root", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames", commit).stdout
    names |= {item for item in changed.split(b"\0") if item}
    paths = []
    for name in sorted(names):
        path = os.fsdecode(name)
        data = git("show", f"{commit}:{path}", check=False)
        if data.returncode == 0 and any(has_unallowed_match(pattern, item) for item in _lines(data.stdout)):
            paths.append(path)
    return paths


def worktree_pattern_paths(pattern: re.Pattern[bytes]) -> list[str]:
    paths = []
    for raw_path in git("ls-files", "-z").stdout.split(b"\0"):
        if not raw_path:
            continue
        path = pathlib.Path(os.fsdecode(raw_path))
        try:
            data = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, OSError):
            continue
        if any(has_unallowed_match(pattern, item) for item in _lines(data)):
            paths.append(path.as_posix())
    return paths


def exact_value_paths(values: list[bytes]) -> list[str]:
    findings = set()
    output = git("ls-files", "-z").stdout
    for raw_path in output.split(b"\0"):
        if not raw_path:
            continue
        path = pathlib.Path(os.fsdecode(raw_path))
        try:
            data = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, OSError):
            continue
        if any(value in data for value in values):
            findings.add(path.as_posix())
    return sorted(findings)


def exact_value_commit_paths(values: list[bytes], commit: str) -> list[str]:
    findings = set()
    changed = git(
        "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", commit
    ).stdout
    for raw_path in changed.split(b"\0"):
        if not raw_path:
            continue
        path = os.fsdecode(raw_path)
        content = git("show", f"{commit}:{path}", check=False)
        if content.returncode == 0 and any(value in content.stdout for value in values):
            findings.add(path)
    return sorted(findings)


def scan(git_range: str | None, event_file: pathlib.Path | None, values=()) -> set[tuple[str, str, str]]:
    """Each finding as (commit or place, path, reason); `values` are exact credential values to look for."""
    findings: set[tuple[str, str, str]] = set()
    commits = commits_for(git_range)
    for path in git("ls-files", "-z").stdout.split(b"\0"):
        if path and unsafe_env_path(os.fsdecode(path)):
            findings.add(("worktree", os.fsdecode(path), "tracked environment file"))
    for label, pattern in PATTERNS.items():
        for path in worktree_pattern_paths(pattern):
            findings.add(("worktree", path, label))
    for commit in commits:
        short = git("rev-parse", "--short", commit).stdout.decode().strip()
        for path in tracked_paths(commit):
            if unsafe_env_path(path):
                findings.add((short, path, "tracked environment file"))
        message = git("show", "-s", "--format=%B", commit).stdout
        for label, pattern in PATTERNS.items():
            for path in pattern_paths(commit, label, pattern):
                findings.add((short, path, label))
            if any(has_unallowed_match(pattern, item) for item in _lines(message)):
                findings.add((short, "commit message", label))

    if values:
        for path in exact_value_paths(values):
            findings.add(("worktree", path, "exact local credential value"))
        for commit in commits:
            short = git("rev-parse", "--short", commit).stdout.decode().strip()
            for path in exact_value_commit_paths(values, commit):
                findings.add((short, path, "exact local credential value"))
    if event_file:
        event = event_file.read_bytes()
        for label, pattern in PATTERNS.items():
            if pattern.search(event):
                findings.add(("event", "GitHub event text", label))
    return findings


def report(findings: set[tuple[str, str, str]]) -> int:
    if findings:
        print("SECRET CHECK FAILED")
        for commit, path, reason in sorted(findings):
            print(f"  {commit}: {path}: {reason}")
        print("Rotate any exposed credential before removing it from Git history.")
        return 1

    print("SECRET CHECK PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--git-range")
    parser.add_argument("--event-file", type=pathlib.Path)
    args = parser.parse_args()
    try:
        findings = scan(args.git_range, args.event_file)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"secret check could not run: {error}", file=sys.stderr)
        return 2
    return report(findings)


if __name__ == "__main__":
    raise SystemExit(main())
