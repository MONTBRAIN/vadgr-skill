"""The owner's mode of each iteration as a host shows and gates on it: the plan at the tip of
this host's clone of the documents, his settings and his record, read with the computation of
verify/mode.py."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from commands.protections import check_records
from gates.desk import Unjudged
from ledger import gitcmd
from ledger.control import MODE, Mode, mode_of
from oracle.answers import listed as _listed
from oracle.plans import RULING, Iteration, iterations  # noqa: F401  read here and by callers
from verify.mode import (FIVE, Facts, Pull, approval, as_of, count, modes, open_iteration, read_facts,  # noqa: F401
                         released, run_in_a, started, successful)

_TIMEOUT_S = 600


# -- what GitHub records ----------------------------------------------------------------

def listed(api, path: str, *, until: str | None = None, by: str = "created_at") -> list[dict]:
    try:
        return _listed(api, path, until=until, by=by)
    except ValueError as exc:
        raise Unjudged(str(exc)) from exc


# -- what a host shows and gates on -----------------------------------------------------

def digest(text: str | None) -> str:
    """Which record of his mode a pass read: "" for none."""
    return "" if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def plan_at_tip(home: Path, docs: str) -> str:
    """PLANS.md at the tip of the documents' default branch, from this host's clone."""
    clone = Path(home) / "repos" / docs.rpartition("/")[2]
    try:
        remote = "upstream" if "upstream" in gitcmd.run(clone, "remote", timeout=_TIMEOUT_S).stdout.split() else "origin"
        gitcmd.run(clone, "fetch", "-q", "--no-tags", "--refmap=", remote, "+HEAD:refs/vadgr-work/plans", timeout=_TIMEOUT_S)
        return gitcmd.run(clone, "show", "refs/vadgr-work/plans:PLANS.md", timeout=_TIMEOUT_S).stdout
    except (gitcmd.GitError, OSError) as exc:
        raise Unjudged(f"PLANS.md cannot be read: {exc}")


def settings_of(view) -> dict:
    settings, _ = check_records(view)
    if settings is None:
        raise Unjudged("authority/settings.json cannot be read")
    return settings


@dataclass(frozen=True)
class Now:
    order: list[Iteration]
    facts: Facts
    modes: dict[str, str]
    count: int
    open: Iteration | None
    schedule: dict[str, str] = field(default_factory=dict)     # the modes with his record set aside


def current(home: Path, view, api, now: str) -> Now:
    """The schedule as it stands now, or Unjudged when something it reads cannot be read."""
    settings = settings_of(view)
    try:
        order = iterations(plan_at_tip(home, settings["docs"]))
    except ValueError as exc:
        raise Unjudged(str(exc))
    try:
        facts = read_facts(api, settings["owner"], settings["docs"], settings["products"], order)
    except ValueError as exc:
        raise Unjudged(str(exc)) from exc
    return Now(order, facts, modes(order, facts, mode_of(view.control_text(MODE)), now), count(order, facts, now),
               open_iteration(order, facts), modes(order, facts, Mode("schedule", None, ""), now))
