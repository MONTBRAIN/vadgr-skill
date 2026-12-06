"""Answers for the oracle in the tests: git asked in a clone the test built, GitHub asked of a fake."""

from __future__ import annotations

import subprocess
from pathlib import Path

from oracle.answers import Run


class LocalAnswers:
    """Each product's git in the clone the test names for it, and GitHub's answers from `api`."""

    def __init__(self, clones: dict[str, Path], api):
        self.clones, self.api = {name: Path(path) for name, path in clones.items()}, api

    def get(self, path: str):
        return self.api.get(path)

    def git(self, repo: str, *args: str) -> Run:
        out = subprocess.run(["git", "-C", str(self.clones[repo]), *args], capture_output=True, text=True,
                             encoding="utf-8", errors="surrogateescape", timeout=600)
        return Run(out.returncode, out.stdout, out.stderr)
