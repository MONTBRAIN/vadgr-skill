"""The brake: after two oracle events within one evidence soak the system releases no new work,
and it lifts by itself after more than a soak with none."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from oracle.defects import Defect
from oracle.signals import number


@dataclass(frozen=True)
class Brake:
    state: str                 # on | off
    tripped_at: str | None
    lifts_after: str | None
    minors: tuple              # "<repository> <version>": the braked minors


OFF = Brake("off", None, None, ())


def _seconds(when: str) -> float:
    return datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def brake(defects: list[Defect], now: str, freeze: int, soak_s: float) -> Brake:
    on, tripped, minors, last = False, None, set(), 0.0
    seen: list[Defect] = []
    for one in sorted((d for d in defects if d.at <= now), key=lambda d: (d.at, d.key)):
        t = _seconds(one.at)
        if on and t - last > soak_s:
            on, tripped, minors = False, None, set()
        seen.append(one)
        window = [d for d in seen if t - _seconds(d.at) <= soak_s]
        if sum(d.weight for d in window) >= freeze:
            if not on:
                on, tripped = True, one.at
            minors |= {(d.repo, m) for d in window for m in d.minors if m}
        last = t
    if not on or _seconds(now) - last > soak_s:
        return OFF
    return Brake("on", tripped, _iso(last + soak_s), tuple(f"{repo} {m}" for repo, m in sorted(minors, key=lambda rm: (rm[0], number(rm[1])))))


def shown(b: Brake | None, whole: bool = False) -> str:
    """The brake as status prints it, or as level prints it whole."""
    if b is None:
        return "brake -"
    if b.state != "on" or not whole:
        return f"brake {b.state}"
    return f"brake on, tripped at {b.tripped_at}, lifts after {b.lifts_after}, minors {', '.join(b.minors)}"
