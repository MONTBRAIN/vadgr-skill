"""The candidate runs of a product: which run of the candidate workflow answers for a commit and an
architecture. The fetch job asks for the artifacts of that run and the compute job reads them, both
by this one rule, so the record holds exactly the run the decision takes. No token and no request."""

from __future__ import annotations

WORKFLOW = ".github/workflows/candidate.yml"
ARCHITECTURES = ("x64", "arm64")
_SET_ASIDE = ("cancelled", "skipped")


def key(commit: str, architecture: str) -> str:
    """The title the candidate workflow gives a run dispatched on that commit for that architecture."""
    return f"candidate {commit} {architecture}"


def first_keyed(runs: list, commit: str, architecture: str) -> dict | None:
    """The run that decides for that commit and architecture: of the runs of the candidate workflow
    dispatched with that commit as their head and that key as their title, the first by run number
    that was not cancelled or skipped. A later one decides nothing. None when there is none; a kept
    run whose run number is not a whole number above 0 raises ValueError."""
    keyed = [r for r in runs if isinstance(r, dict) and r.get("path") == WORKFLOW and r.get("event") == "workflow_dispatch"
             and r.get("head_sha") == commit and r.get("display_title") == key(commit, architecture)
             and r.get("conclusion") not in _SET_ASIDE]
    if any(type(r.get("run_number")) is not int or r["run_number"] <= 0 for r in keyed):
        raise ValueError("a candidate run whose run number is not a whole number above 0")
    return min(keyed, key=lambda r: r["run_number"], default=None)
