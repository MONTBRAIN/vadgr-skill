"""The closed list of effect kinds. An effect that is not on it is refused, because
an unlisted effect is one nobody worked out how to recover."""

from __future__ import annotations

from typing import Any

from effects.github import GITHUB
from effects.kind import Found, Kind, key
from effects.phone import PHONE

__all__ = ["KINDS", "Found", "Kind", "key", "problem"]


def problem(kinds: dict[str, Kind], kind: Any, fields: Any) -> str | None:
    if not isinstance(kind, str) or kind not in kinds:
        return f"{kind!r} is not a kind of effect"
    if not isinstance(fields, dict) or set(fields) != set(kinds[kind].fields):
        return f"{kind} needs exactly {', '.join(kinds[kind].fields)}"
    if not all(isinstance(v, str) and v for v in fields.values()):
        return f"every field of {kind} is a text"
    return None


KINDS: dict[str, Kind] = {**GITHUB, **PHONE}
