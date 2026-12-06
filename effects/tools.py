"""What the effect kinds reach the world through: GitHub's read calls, and where a
commit lives on this machine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Tools:
    api: Any                              # commands.protections.Api
    worktree: Callable[[str], str]        # the clone that holds a repository's commits
    push_url: Callable[[str], str]        # the machine account's fork, or this repository
    phone: Any = None                     # phone.device.Device
