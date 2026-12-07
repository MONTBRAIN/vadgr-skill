"""The secret-scan workflow's one step: the credential gate and the attribution gate over one range.

GitHub writes the event to a file and names the event, the file and the run's commit in variables.
This reads them, takes only values of a fixed form from the event, and calls each gate's `main`
with an argument list. No shell reads a value of the event, and no program is started by a name
built at run time. The exit code is the larger of the two gates' codes, and 2 when a value of the
event has the wrong form.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import check_no_ai_attribution
import check_no_secrets

COMMIT = re.compile(r"[0-9a-f]{40}")
NO_COMMIT = "0" * 40
BRANCH_NAME = re.compile(r"[A-Za-z0-9._/-]{1,255}")


class BadValue(Exception):
    """A value taken from the event does not have the form this script needs."""


def commit(value) -> str:
    if type(value) is not str or not COMMIT.fullmatch(value):
        raise BadValue(f"{value!r} is not a commit id")
    return value


def exists(sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0


def default_tip(event: dict) -> str:
    name = event["repository"]["default_branch"]
    if type(name) is not str or not BRANCH_NAME.fullmatch(name):
        raise BadValue(f"{name!r} is not a branch name")
    out = subprocess.run(["git", "rev-parse", f"origin/{name}"], capture_output=True, text=True, check=True)
    return commit(out.stdout.strip())


def scan_range(kind: str, event: dict, head: str) -> str | None:
    """The commits to scan: from a pull request's base, or from a push's old tip, to the run's commit.

    A first push has no old tip and a force push leaves one that is gone; both start at the default
    branch, so the scan covers more, not less. No range when the start is the run's own commit."""
    if kind == "pull_request":
        start = commit(event["pull_request"]["base"]["sha"])
    elif kind == "push":
        start = commit(event["before"])
    else:
        return None
    if start == NO_COMMIT or not exists(start):
        start = default_tip(event)
    return None if start == head else f"{start}..{head}"


def gate(module, args: list) -> int:
    """One gate's `main`, given the argument list its command line would get."""
    sys.argv = [module.__name__, *args]
    return module.main()


def main() -> int:
    kind = os.environ.get("GITHUB_EVENT_NAME", "")
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    event = json.loads(Path(path).read_text(encoding="utf-8"))
    head = commit(os.environ.get("GITHUB_SHA", ""))
    window = scan_range(kind, event, head)
    args = ["--event-file", path] + (["--git-range", window] if window else [])
    results = [gate(check_no_secrets, args), gate(check_no_ai_attribution, args)]
    return max(results)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (BadValue, KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"secret-scan: {exc}", file=sys.stderr)
        sys.exit(2)
