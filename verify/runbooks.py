"""The runbooks of the gate comparison: each cell's expected observable and oracle, and the platform
matrix, read from `E2E/<version>/e2e.md`, and what a change of a runbook loses."""

import re
from bisect import bisect_right
from dataclasses import dataclass, field

from verify.documents import Table, fenced, kept, lines, tables
from verify import parts

PATH = re.compile(r"E2E/\d+\.\d+\.\d+/e2e\.md")
PLATFORMS = frozenset({"wsl", "linux", "windows", "macos", "android", "ios", "windows native", "native windows",
                       "native linux"})
_HEADING = re.compile(r"(#{1,6}) (.*)")
_BLOCK = re.compile(r"\*\*Cell ([A-Za-z0-9][A-Za-z0-9._-]*) - ")
_TITLE = re.compile(r"([A-Za-z][A-Za-z0-9._-]*): ")
_LABEL = re.compile(r" *(\*\*)?([A-Za-z][A-Za-z0-9]*(?: [A-Za-z0-9]+){0,5})(:\*\*|\*\*:|:)")
_SPACE = re.compile(r"\s+")
_ORACLE_WORDS = ("Machine", "Oracle", "Verdict")


@dataclass
class Runbook:
    cells: dict = field(default_factory=dict)    # (id, n) -> {kind: text}
    matrix: dict = field(default_factory=dict)   # (table, row, n, column) -> value


@dataclass
class _Parsed:
    book: Runbook
    record: set         # the keys of the record cells: rows of tables headed # or id with no kind column
    signs: list         # why each sign of a cell that no cell of a known form holds is one


def read(text: str) -> Runbook:
    return _parse(text).book


def complete(runbook: Runbook, text: str) -> list[str]:
    """Why a runbook that a change touches does not read in full; empty when it does."""
    parsed = _parse(text)
    reasons = []
    if not any(texts.get("expected") for texts in runbook.cells.values()):
        reasons.append("it holds no cell with expected text")
    for (ident, n), texts in runbook.cells.items():
        if (ident, n) not in parsed.record and not texts.get("expected"):
            reasons.append(f"cell {ident} ({n}) has no expected text")
    if not any(_required(v) for v in runbook.matrix.values()):
        reasons.append("it has no required platform entry")
    return reasons + parsed.signs


def adds_to(base: str, head: str) -> bool:
    """Whether the head's text keeps the base's and only adds new sentences after it."""
    if head == base or not base:
        return True
    lead = base + " " if base.endswith((".", "!", "?")) else base + ". "
    return head.startswith(lead) and len(head) > len(lead)


def compare(path: str, base: str | None, head: str | None) -> list[list]:
    """What the head loses of the base's runbook; a new runbook loses nothing. A base with no cell
    with expected text, a new runbook's empty one among them, is compared by its lines instead. What
    a platform owed and owes no more is lost too, as the gates of an item read both."""
    base = base or ""
    old, gone = read(base), [["owed", path, cell, platform] for cell, platform in sorted(_owed(base) - _owed(head or ""))]
    if not any(texts.get("expected") for texts in old.cells.values()):
        before = lines(base)
        at = (0 if before else None) if head is None else kept(before, lines(head))
        return gone + ([] if at is None else [["line", path, at + 1, before[at]]])
    new = read(head) if head is not None else Runbook()
    lost = gone
    for key, texts in old.cells.items():
        if key not in new.cells:
            lost.append(["cell", path, *key])
        for kind, text in texts.items():
            if not adds_to(text, new.cells.get(key, {}).get(kind, "")):
                lost.append(["cell", path, *key, kind])
    for key, value in old.matrix.items():
        if _required(value) and not (key in new.matrix and _required(new.matrix[key])):
            lost.append(["matrix", path, *key])
    return sorted(lost, key=lambda i: [str(p) for p in i])


def _owed(text: str) -> set[tuple[str, str]]:
    """Each cell and platform that has it, by the parser of the gates. One that they cannot read owes nothing."""
    try:
        book = parts.parse(text)
    except parts.Unreadable:
        return set()
    return {(cell.id, platform) for platform in parts.PLATFORMS for cell in book.cells_of(platform)}


def _cells_table(t: Table) -> bool:
    return bool(t.header) and (t.header[0] == "#" or t.header[0].lower() == "id")


def _column_kind(header: str) -> str | None:
    low = header.lower()
    if "expected" in low:
        return "expected"
    if "oracle" in low or "verdict" in low:
        return "oracle"
    return None


def _label(line: str) -> str | None:
    """The kind a labelled paragraph's first line opens: "expected", "oracle", "" for another label,
    and None when the line is no label."""
    m = _LABEL.match(line)
    if m is None or (m.group(1) is not None) != (m.group(3) != ":"):
        return None
    first = m.group(2).split(" ")[0]
    return "expected" if first == "Expected" else "oracle" if first in _ORACLE_WORDS else ""


def _required(value: str) -> bool:
    return not value.replace("*", "").replace("`", "").lstrip(" ").startswith("Not-Needed")


def _flat(parts: list[str]) -> str:
    return _SPACE.sub(" ", " ".join(parts)).strip()


def _breaks(every: list[str], fence: list[bool], headings: dict, found: list[Table]) -> set[int]:
    """The lines after which a paragraph ends though the next line is not blank: a heading, the last
    line of a table and the line that closes a code fence, as Markdown renders them."""
    closing = {k for k in range(len(every)) if fence[k] and (k + 1 == len(every) or not fence[k + 1])}
    return set(headings) | {t.end - 1 for t in found} | closing


def _paragraph_starts(every: list[str], fence: list[bool], breaks: set, start: int, end: int):
    """Each line from start to end that is not blank, and whether it opens a paragraph that may be
    labelled: a fenced line never opens a label."""
    first = True
    for k in range(start, end):
        if not every[k].strip():
            first = True
            continue
        yield k, first and not fence[k]
        first = k in breaks


def _runs(every: list[str], fence: list[bool], breaks: set, start: int, end: int) -> dict[str, str]:
    """The text of each kind in lines start to end: a kind runs from its labelled paragraph to the next."""
    parts: dict[str, list[str]] = {}
    kind = None
    for k, opens in _paragraph_starts(every, fence, breaks, start, end):
        if opens and (label := _label(every[k])) is not None:
            kind = label or None
        if kind is not None:
            parts.setdefault(kind, []).append(every[k])
    return {kind: _flat(texts) for kind, texts in parts.items()}


def _section_ends(headings: dict, size: int) -> dict[int, int]:
    """For each heading, the next heading of its level or a higher one, or the end of the file."""
    ends, later = {}, []        # later: the headings after this one that may still end an earlier one
    for k in sorted(headings, reverse=True):
        level = headings[k][0]
        while later and later[-1][1] > level:
            later.pop()
        ends[k] = later[-1][0] if later else size
        later.append((k, level))
    return ends


def _parse(text: str) -> _Parsed:
    every = lines(text)
    fence = fenced(every)
    found = tables(every, fence)
    headings = {k: (len(m.group(1)), m.group(2)) for k, line in enumerate(every)
                if not fence[k] and (m := _HEADING.fullmatch(line))}
    breaks = _breaks(every, fence, headings, found)
    cells = []      # (line, form, id, texts), in any order until sorted
    for t in (t for t in found if _cells_table(t)):
        kinds = [_column_kind(h) for h in t.header]
        for n, row in t.rows:
            texts = {kind: _flat([c for c, k in zip(row, kinds) if k == kind])
                     for kind in ("expected", "oracle") if kind in kinds}
            cells.append((n, "row", row[0], texts))
    blocks = [(k, m.group(1)) for k, line in enumerate(every) if not fence[k] and (m := _BLOCK.match(line))]
    titled = {k: m.group(1) for k, (_, title) in headings.items()
              if (m := _TITLE.match(title)) is not None and any(c.isdigit() for c in m.group(1))}
    # A start of a cell is a line of a table headed # or id, its header included, a block's first line,
    # and every heading that starts with an id, cell or not: where a cell ends never depends on what follows.
    starts = sorted([k for t in found if _cells_table(t) for k in (t.start, *(n for n, _ in t.rows))]
                    + [k for k, _ in blocks] + list(titled))
    heading_lines = sorted(headings)
    section_end = _section_ends(headings, len(every))

    def after(sorted_lines: list[int], k: int) -> int:
        at = bisect_right(sorted_lines, k)
        return sorted_lines[at] if at < len(sorted_lines) else len(every)

    held = []       # the lines each block and heading cell holds, for the signs
    for k, ident in blocks:
        end = min(after(starts, k), after(heading_lines, k))
        held.append((k, end))
        cells.append((k, "block", ident, _runs(every, fence, breaks, k, end)))
    for k, ident in titled.items():
        end = min(after(starts, k), section_end[k])
        texts = _runs(every, fence, breaks, k + 1, end)
        if texts:
            held.append((k + 1, end))
            cells.append((k, "heading", ident, texts))
    cells.sort()
    book, seen, record, numbered = Runbook(), {}, set(), {}
    for line, form, ident, texts in cells:
        seen[ident] = seen.get(ident, 0) + 1
        book.cells[(ident, seen[ident])] = texts
        numbered[line] = seen[ident]
        if form == "row" and not texts:
            record.add((ident, seen[ident]))
    _matrix(book, len(every), found, headings, section_end, numbered)
    return _Parsed(book, record, _signs(every, fence, found, breaks, blocks, sorted(held)))


def _matrix(book: Runbook, size: int, found: list[Table], headings: dict, section_end: dict, numbered: dict) -> None:
    inside = [0] * (size + 1)   # how many results sections hold each line, by a difference array
    for k, (_, title) in headings.items():
        if "results" in title.lower():
            inside[k + 1] += 1
            inside[section_end[k]] -= 1
    for k in range(1, size + 1):
        inside[k] += inside[k - 1]
    seen: dict[tuple[str, str], int] = {}
    for t in (t for t in found if inside[t.start] and not _cells_table(t)):
        for _, row in t.rows:
            key = (t.header[0], row[0])
            seen[key] = seen.get(key, 0) + 1
            for column in range(1, len(t.header)):
                book.matrix[(t.header[0], row[0], seen[key], t.names[column])] = row[column]
    for t in (t for t in found if _cells_table(t)):
        platforms = [c for c, h in enumerate(t.header) if h.replace("*", "").replace("`", "").strip(" ").lower() in PLATFORMS]
        for n, row in t.rows:
            for c in platforms:
                book.matrix[(t.header[0], row[0], numbered[n], t.names[c])] = row[c]


def _signs(every, fence, found: list[Table], breaks: set, blocks, held: list) -> list[str]:
    out = []
    for t in found:
        if not _cells_table(t) and any(_column_kind(h) for h in t.header):
            out.append((t.start, f"line {t.start + 1}: a table of {t.header[0] or 'no first header'} holds an "
                                 "expected or oracle column, and is not a table of cells"))
    firsts = [a for a, _ in held]

    def in_a_cell(k: int) -> bool:      # the cells' lines do not overlap, so the last that starts before k
        at = bisect_right(firsts, k) - 1
        return at >= 0 and k < held[at][1]

    for k, opens in _paragraph_starts(every, fence, breaks, 0, len(every)):
        if opens and _label(every[k]) and not in_a_cell(k):
            out.append((k, f"line {k + 1}: an expected or oracle paragraph outside every cell"))
    starts = {k for k, _ in blocks}
    out += [(k, f"line {k + 1}: a line that starts **Cell and is not the start of a cell")
            for k, line in enumerate(every) if not fence[k] and line.startswith("**Cell ") and k not in starts]
    # tables() reads a whole run of pipe lines as one table or as none, so these lines are whole runs.
    in_a_table = {k for t in found for k in range(t.start, t.end)}
    piped = [not fence[k] and line.lstrip(" ").startswith("|") and k not in in_a_table for k, line in enumerate(every)]
    out += [(k, f"line {k + 1}: a run of lines that start with | and make no table")
            for k in range(len(every)) if piped[k] and not (k and piped[k - 1])]
    return [why for _, why in sorted(out)]
