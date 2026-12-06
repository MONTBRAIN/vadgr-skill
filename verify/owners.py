"""The code owners file, read as GitHub reads it: the first of three places, one pattern and its
owners per line, and each pattern matched by GitHub's documented reading."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

PLACES = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
LIMIT = 3 * 1024 * 1024
# GitHub reads none of these as git does: negation, ranges, and a leading `#` escaped.
_UNREAD = ("!", "[", "\\")


def _regex(pattern: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i) and (i == 0 or pattern[i - 1] == "/") and i + 2 == len(pattern):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def matches(pattern: str, path: str) -> bool:
    """Whether a code owners pattern covers a file path, by GitHub's reading. A slash anywhere but
    at the end ties the pattern to the root, and without one it may match any name on the path. An
    ending slash limits it to folders. With no wildcard in its final part it also covers whatever
    sits inside a folder it names; with `*` or `?` there it covers only the path itself, which is
    GitHub's documented result for `docs/*`, while git also covers the nested files."""
    folder_only = pattern.endswith("/")
    pattern = pattern.rstrip("/")
    if not pattern:
        return False
    anchored = "/" in pattern
    regex = _regex(pattern.lstrip("/"))
    names = path.split("/")
    itself = any(c in pattern.rpartition("/")[2] for c in "*?")
    if itself and folder_only:
        return False
    first = len(names) if itself else 1
    last = len(names) if not folder_only else len(names) - 1
    for k in range(first, last + 1):
        candidate = "/".join(names[:k]) if anchored else names[k - 1]
        if regex.fullmatch(candidate):
            return True
    return False


@dataclass(frozen=True)
class _Line:
    number: int
    pattern: str
    owners: frozenset


@dataclass
class Owners:
    path: str | None
    lines: list = field(default_factory=list)
    refused: list = field(default_factory=list)   # [(line, reason)], line 0 for the whole file
    place: str | None = None                      # the file found, also when it was not read

    @classmethod
    def read(cls, files: dict) -> "Owners":
        path = next((p for p in PLACES if p in files), None)
        if path is None:
            return cls(None, [], [(0, "no code owners file")])
        data = files[path]
        if len(data) > LIMIT:
            return cls(None, [], [(0, f"{path} is over 3 MB, which GitHub does not load")], path)
        if data.startswith(b"\xef\xbb\xbf"):
            return cls(None, [], [(0, f"{path} starts with a byte order mark")], path)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return cls(None, [], [(0, f"{path} is not UTF-8")], path)
        text = text.replace("\r\n", "\n")
        odd = next((c for c in text if c not in "\n\t " and unicodedata.category(c) in ("Cc", "Zl", "Zp", "Zs")), None)
        if odd is not None:
            return cls(None, [], [(0, f"{path} holds U+{ord(odd):04X}, which another reader would split where GitHub does not")], path)
        found = cls(path)
        for number, raw in enumerate(text.split("\n"), start=1):
            words = [w for w in re.split(r"[ \t]+", raw) if w]
            if not words or words[0].startswith("#"):
                continue
            cut = next((n for n, w in enumerate(words) if w.startswith("#")), len(words))
            pattern, owners = words[0], frozenset(w.lower() for w in words[1:cut])
            if any(c in pattern for c in _UNREAD) or "//" in pattern:
                found.refused.append((number, f"{pattern}: a pattern GitHub does not read as git does"))
                continue
            if any("**" in s and s != "**" for s in pattern.split("/")) or pattern.strip("/") == "**":
                found.refused.append((number, f"{pattern}: a ** that is not a whole segment, or ** alone"))
                continue
            found.lines.append(_Line(number, pattern, owners))
        return found

    def of(self, path: str) -> frozenset | None:
        """The owners of the last line that matches, or None when no line does."""
        if self.path is None:
            return None
        for line in reversed(self.lines):
            if matches(line.pattern, path):
                return line.owners
        return None
