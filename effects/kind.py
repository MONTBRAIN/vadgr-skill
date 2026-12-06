"""One kind of effect: its fields, its key, and how it is looked up and made."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Found:
    state: str                   # done, absent or unknown
    detail: str


@dataclass(frozen=True)
class Kind:
    name: str
    fields: tuple[str, ...]      # all of them text, and together the key
    at_most_once: bool
    look: Callable[[Any, dict], Found]
    command: Callable[[Any, dict], list[str]]


def key(kind: str, fields: dict) -> str:
    """The same wish has the same key on every host and in every session."""
    text = json.dumps([kind, sorted(fields.items())], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()
