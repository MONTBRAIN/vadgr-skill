"""The runbook of a minor: its parts, its cells, and what its own matrix excludes for a
platform. What cannot be read is an error and never an empty list."""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass

from verify.documents import Table, Unreadable, cell_tables, fenced, headings, lines, loose, plain, results, tables

PLATFORMS = ("windows", "linux", "macos", "wsl")
_PART = re.compile(r"## Part ([A-Z][A-Z0-9]*)\b")
_ID = re.compile(r"\A[A-Z][A-Z0-9]*(-[A-Z0-9]+)*[a-z]?\Z")
_MATRIX = re.compile(r"## Per-OS results\b")
_PLACE = re.compile(r"\A(?:platforms?|os|operating system.*)\Z", re.IGNORECASE)     # the column that says where a cell runs
# What a cell may say there beside its platforms. With any other word, such as `except`, nobody can say
# which platforms it names, and it is a cell of every one.
_KNOWN = frozenset({*PLATFORMS, "native", "both", "and", "or", "then", "where", "supported", "architecture", "architectures", "session", "sessions",
                    "x64", "arm64", "x86_64", "aarch64", "intel", "apple", "silicon", "x11", "wayland"})
_NOT_NEEDED = re.compile(r"\Anot-needed\b[:.,\s]*", re.IGNORECASE)


def not_needed(cell: str) -> re.Match | None:
    """A value of a results table that leaves out its platform, read alike by the gates and the comparison:
    the match of `Not-Needed` on the shown text, after which the reason comes."""
    return _NOT_NEEDED.match(plain(cell))


@dataclass(frozen=True)
class Cell:
    id: str
    part: str
    definition: str
    platforms: tuple[str, ...] = PLATFORMS


@dataclass(frozen=True)
class Runbook:
    cells: list[Cell]
    excluded: dict[tuple[str, str], str]

    def parts(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for cell in self.cells:
            found.setdefault(cell.part, []).append(cell.id)
        return found

    def cells_of(self, platform: str, part: str | None = None) -> list[Cell]:
        """The cells that this platform has, of every part or of one."""
        if platform not in PLATFORMS:
            raise KeyError(platform)
        return [c for c in self.cells if platform in c.platforms and (c.part, platform) not in self.excluded and part in (None, c.part)]

    def owed(self, platform: str) -> list[str]:
        return list(dict.fromkeys(cell.part for cell in self.cells_of(platform)))


def _row(line: str) -> list[str]:
    parts = re.split(r"(?<!\\)\|", line.strip().removeprefix("|"))
    if len(parts) > 1 and not parts[-1].strip():
        parts.pop()
    return [plain(part) for part in parts]


def _in(section: tuple[int, int], every: list[str], found: list[Table]) -> list[tuple[list[str], list[list[str]]]]:
    """Each table of a section, as its header and its rows, each row as wide as it is written."""
    first, end = (bisect_left(found, line, key=lambda t: t.start) for line in section)
    return [(_row(every[t.start]), [_row(every[n]) for n, _ in t.rows]) for t in found[first:end]]


def _placed(header: list[str], row: list[str]) -> tuple[str, ...]:
    """The platforms that a row of a table of cells names. One that names none, as each row of a table
    with no such column, is of all."""
    said = " ".join(value for name, value in zip(header, row) if _PLACE.match(name.replace("*", "").strip()))
    words = {word for word in re.findall(r"\w+", said.lower()) if not word.isdigit()}
    return tuple(p for p in PLATFORMS if p in words) if words <= _KNOWN and words & set(PLATFORMS) else PLATFORMS


def _cells(part: str, tables_of_it: list[tuple[list[str], list[list[str]]]]) -> list[Cell]:
    found = []
    for header, rows in tables_of_it:
        status = [n for n, name in enumerate(header) if name.lower() in ("status", "result")]
        for row in rows:
            if len(row) != len(header):
                raise Unreadable(f"Part {part}: a row of {len(row)} columns under {len(header)}: {row[0]}")
            if not _ID.match(row[0]):
                raise Unreadable(f"Part {part}: {row[0]!r} is not the id of a cell")
            kept = [[header[n], value] for n, value in enumerate(row) if n not in status]
            found.append(Cell(row[0], part, hashlib.sha256(json.dumps(kept).encode()).hexdigest(), _placed(header, row)))
    if not found:
        raise Unreadable(f"Part {part} has no cell")
    return found


def _platform(title: str) -> str | None:
    words = title.lower()
    return next((p for p in ("wsl", "macos", "linux", "windows") if p in words), None)


def _excluded(results: list[tuple[list[str], list[list[str]]]], parts: set[str]) -> dict[tuple[str, str], str]:
    of_parts = [t for t in results if t[0][0].lower() == "part"]
    if not of_parts:
        raise Unreadable("there is no table of results per platform")
    header, rows = of_parts[0]
    columns = {n: p for n, p in ((n, _platform(title)) for n, title in enumerate(header)) if n and p}
    if len(set(columns.values())) != len(columns):
        raise Unreadable("a platform has two columns")
    excluded: dict[tuple[str, str], str] = {}
    seen: set[str] = set()
    for row in rows:
        name = row[0].removeprefix("Part ").partition(":")[0].strip()
        if name not in parts:
            continue                      # such as the overall row, which says nothing of a cell
        for n, platform in columns.items():
            value = row[n] if n < len(row) else ""
            said = not_needed(value)
            if said is None:
                continue
            if not value[said.end():].strip():
                raise Unreadable(f"{row[0]}: a Not-Needed of {platform} gives no reason")
            excluded[(name, platform)] = value[said.end():].strip()
        if name in seen:
            raise Unreadable(f"Part {name} has two rows")
        seen.add(name)
    return excluded


def parse(text: str) -> Runbook:
    every = lines(text.replace("\r\n", "\n"))
    fence = fenced(every)
    found = tables(every, fence)
    if broken := loose(every, fence, found):
        raise Unreadable(broken[0][1])
    titles = headings(every, fence)
    of_cells = cell_tables(found, results(titles, len(every)))
    heads = [k for k, (level, _) in titles.items() if level == 2]
    sections = list(zip(heads, [*heads[1:], len(every)]))
    cells: list[Cell] = []
    parts: list[str] = []
    for section in sections:
        if (title := _PART.match(every[section[0]])) is None:
            continue
        part = title.group(1)
        if part in parts:
            raise Unreadable(f"Part {part} is there twice")
        parts.append(part)
        cells += _cells(part, _in(section, every, of_cells))
    if not cells:
        raise Unreadable("there is no part")
    twice = sorted(i for i, n in Counter(c.id for c in cells).items() if n > 1)
    if twice:
        raise Unreadable(f"{', '.join(twice)} is there twice")
    matrix = next((_in(section, every, found) for section in sections if _MATRIX.match(every[section[0]])), [])
    book = Runbook(cells, _excluded(matrix, set(parts)))
    held = {c.id for p in PLATFORMS for c in book.cells_of(p)}
    owed = {part for p in PLATFORMS for part in parts if (part, p) not in book.excluded}
    nobody = [c.id for c in cells if c.part in owed and c.id not in held]
    if nobody:
        raise Unreadable(f"the matrix excludes every platform that has {', '.join(nobody)}")
    return book
