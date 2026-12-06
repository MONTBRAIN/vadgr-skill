"""Answers for the oracle in the tests: git asked in a clone the test built, GitHub asked of a fake,
and a record of the answers a reading used, which a replay answers from alone."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oracle.answers import Run
from oracle.read import Inputs
from oracle.signals import Repo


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


@dataclass(frozen=True)
class Answer:
    """GitHub's answer as a record holds it."""
    status: int | None
    body: Any
    said: str


class NotFetched(ValueError):
    """A question the record does not hold: the reading fails rather than answer it another way."""


class Recording:
    """Answers that ask `answers` once for each question and answer it again from what it kept, so
    the record holds exactly the answers a reading used."""

    def __init__(self, answers):
        self.answers = answers
        self._git: dict[tuple[str, tuple[str, ...]], Run] = {}
        self._get: dict[str, object] = {}

    def git(self, repo: str, *args: str) -> Run:
        key = (repo, tuple(args))
        if key not in self._git:
            self._git[key] = self.answers.git(repo, *args)
        return self._git[key]

    def get(self, path: str):
        if path not in self._get:
            self._get[path] = self.answers.get(path)
        return self._get[path]

    def record(self, inputs: Inputs) -> bytes:
        """The inputs and every answer kept, as JSON with sorted keys and rows and only ASCII, so the
        same answers give the same bytes."""
        first_seen = None if inputs.first_seen is None else sorted([r, t, w] for (r, t), w in inputs.first_seen.items())
        doc = {"schema": 1,
               "inputs": {"products": [[p.name, p.full, p.head, p.tags, p.base] for p in inputs.products],
                          "plan": inputs.plan, "patch_log": inputs.patch_log, "now": inputs.now, "first_seen": first_seen},
               "git": sorted(([repo, list(args), run.code, run.out, run.err] for (repo, args), run in self._git.items()),
                             key=lambda row: (row[0], row[1])),
               "get": sorted(([path, answer.status, answer.body] for path, answer in self._get.items()),
                             key=lambda row: row[0])}
        return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class _Replayed:
    def __init__(self, git: dict, get: dict):
        self._git, self._get = git, get

    def git(self, repo: str, *args: str) -> Run:
        try:
            return self._git[(repo, tuple(args))]
        except KeyError:
            raise NotFetched(f"git {' '.join(args)} in {repo} is not in the record") from None

    def get(self, path: str):
        try:
            return self._get[path]
        except KeyError:
            raise NotFetched(f"{path} is not in the record") from None


def Replay(text: bytes | str) -> tuple[_Replayed, Inputs]:
    """Answers that answer only from a record, and the inputs it was made with."""
    doc = json.loads(text)
    if type(doc.get("schema")) is not int or doc["schema"] != 1:
        raise ValueError(f"a record of schema {doc.get('schema')!r} is not read")
    git = {(repo, tuple(args)): Run(code, out, err) for repo, args, code, out, err in doc["git"]}
    get = {path: Answer(status, body, "no answer" if status is None else str(status)) for path, status, body in doc["get"]}
    given = doc["inputs"]
    first_seen = None if given["first_seen"] is None else {(r, t): w for r, t, w in given["first_seen"]}
    inputs = Inputs(tuple(Repo(*row) for row in given["products"]), given["plan"], given["patch_log"], given["now"],
                    first_seen)
    return _Replayed(git, get), inputs
