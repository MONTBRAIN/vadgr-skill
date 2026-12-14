"""What the verifying workflow last decided, read from the artifact of its newest run. Its compute job
reads every open pull request of the machine account and every product's release, and says why each one
waits. It writes nothing on GitHub that says so, so without this a host would wait in silence."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Callable

from oracle.answers import PAGE, body
from verify.decision import Decision, load

ARTIFACT = "decision"
_REFUSALS = ("refused", "lost", "owner")
# What no other gate of the host asks, so it counts before the item is ready.
_EARLY = ("branch", "tip", "compare")


def newest(api: Any, download: Callable[[int, Path], bool], home: Path, docs: str, branch: str) -> Decision:
    """The decision of the newest run of the documents' own default branch; ValueError when none can be read."""
    answer = body(api, f"repos/{docs}/actions/artifacts?name={ARTIFACT}&per_page={PAGE}&page=1")
    rows = answer.get("artifacts") if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        raise ValueError("the list of decisions cannot be read")
    found = []
    for row in rows:
        run = row.get("workflow_run") if isinstance(row, dict) else None
        if not isinstance(run, dict) or type(run.get("id")) is not int or not isinstance(row.get("created_at"), str):
            raise ValueError("the list of decisions cannot be read")
        if row.get("expired") is False and run.get("head_branch") == branch and run.get("head_repository_id") == run.get("repository_id"):
            found.append((row["created_at"], run["id"]))
    if not found:
        raise ValueError("the verifying workflow has left no decision")
    with tempfile.TemporaryDirectory(dir=home, prefix="decision-") as folder:
        path = Path(folder) / f"{ARTIFACT}.json"
        if not download(max(found)[1], Path(folder)) or not path.is_file():
            raise ValueError("the decision could not be downloaded")
        return load(path.read_bytes())


def of_pull(decision: Decision, repo: str, number: int, head: str, ready: bool) -> tuple[list[str], list[str]] | None:
    """What stops that pull request and what it only waits for, in words; None when the run did not
    read it at that head. Before the item is ready, what another gate of the host still owes only waits."""
    row = next((p for p in decision.pulls if (p["repo"], p["number"], p["head"]) == (repo, number, head)), None)
    if row is None:
        return None
    stops, waits = [], []
    for gate, kind, text in row["findings"]:
        (stops if kind in _REFUSALS and (ready or gate in _EARLY) else waits).append(f"{gate} {kind}: {text}")
    return stops, waits


def of_release(decision: Decision, repo: str) -> tuple[str | None, str] | None:
    """The version of the newest release step of that product, and the state of it."""
    return next(((r["version"], r["state"]) for r in decision.releases if r["repo"] == repo), None)
