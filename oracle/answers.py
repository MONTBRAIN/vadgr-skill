"""The one seam the oracle reads git and GitHub through.

`Answers` is any object with `get(path)`, which gives GitHub's answer to one GET with `status`,
`body` and `said`, and `git(repo, *args)`, which gives git's answer to one question asked in the
named product's history as a `Run`. The oracle starts no process and holds no token: whoever gives
it an `Answers` decides where the answers come from."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

PAGE, PAGES = 100, 20


@dataclass(frozen=True)
class Run:
    code: int
    out: str
    err: str


class Answers(Protocol):
    def get(self, path: str) -> Any: ...

    def git(self, repo: str, *args: str) -> Run: ...


def body(answers: Answers, path: str, missing: bool = False) -> Any:
    """The body of a 200; with `missing`, None for a 404. Any other answer is no answer."""
    answer = answers.get(path)
    if missing and answer.status == 404:
        return None
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    return answer.body


def listed(answers: Answers, path: str, *, until: str | None = None, by: str = "created_at") -> list[dict]:
    """Every page of a list, down to a short page, or to one whose last row's `by` time is before
    `until`."""
    rows: list[dict] = []
    for page in range(1, PAGES + 1):
        some = body(answers, f"{path}per_page={PAGE}&page={page}")
        if not isinstance(some, list) or not all(isinstance(r, dict) for r in some):
            raise ValueError(f"{path} cannot be read")
        rows += some
        if len(some) < PAGE or (until is not None and some and str(some[-1].get(by)) < until):
            return rows
    raise ValueError(f"{path} has more than {PAGES} pages")
