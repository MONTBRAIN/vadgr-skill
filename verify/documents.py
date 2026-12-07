"""The documents of the gate comparison: how a document is read into lines, fences and tables,
and how two versions of a document are compared line by line."""

import re
from dataclasses import dataclass

_FENCE = re.compile(r" {0,3}```")
_DELIMITER = re.compile(r"[: ]*-[-: ]*")
_SPLIT = re.compile(r"(?<!\\)\|")


class Unreadable(ValueError):
    """A document, a table or a gate script that its reader cannot read in full. The reason says why."""


def text(data: bytes) -> str:
    """A document's text: UTF-8 with no byte order mark, each carriage return before a line feed dropped."""
    if data.startswith(b"\xef\xbb\xbf"):
        raise Unreadable("it starts with a byte order mark")
    try:
        return data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as e:
        raise Unreadable(f"it is not UTF-8: {e.reason} at byte {e.start}") from None


def lines(text: str) -> list[str]:
    """The text between line feeds; a final line feed adds no empty line."""
    found = text.split("\n")
    return found[:-1] if found[-1] == "" else found


def fenced(lines: list[str]) -> list[bool]:
    """For each line, whether it lies in a code fence, the opening and closing lines included."""
    out, inside = [], False
    for line in lines:
        fence = _FENCE.match(line) is not None
        out.append(inside or fence)
        if fence:
            inside = not inside
    if inside:
        raise Unreadable("a code fence does not close")
    return out


def cells(row: str) -> list[str]:
    """A table row split at each | that no \\ precedes, one leading and one trailing | dropped."""
    parts = _SPLIT.split(row.strip(" "))
    if parts and parts[0] == "":
        parts = parts[1:]
    if parts and parts[-1] == "":
        parts = parts[:-1]
    return [p.strip(" ") for p in parts]


@dataclass(frozen=True)
class Table:
    start: int                  # the index of its header line
    header: list[str]           # as written
    names: list[str]            # each column's name: its header, and its count from 2 when it repeats
    rows: list[tuple[int, list[str]]]    # each row's line index and cells, padded or cut to the header
    end: int                    # the index after its last line


def tables(lines: list[str], fence: list[bool]) -> list[Table]:
    """Each run of lines that start with | outside a fence and whose second line is a delimiter row."""
    found, k = [], 0
    while k < len(lines):
        if fence[k] or not lines[k].lstrip(" ").startswith("|"):
            k += 1
            continue
        end = k
        # A run never reaches a fenced line: the line that opens a fence does not start with |.
        while end < len(lines) and lines[end].lstrip(" ").startswith("|"):
            end += 1
        header = cells(lines[k])
        delimiter = cells(lines[k + 1]) if end - k >= 2 else []
        if header and len(delimiter) == len(header) and all(_DELIMITER.fullmatch(c) for c in delimiter):
            rows = [(n, _fitted(cells(lines[n]), len(header))) for n in range(k + 2, end)]
            found.append(Table(k, header, _names(header), rows, end))
        k = end
    return found


def _fitted(row: list[str], width: int) -> list[str]:
    return (row + [""] * (width - len(row)))[:width]


def _names(header: list[str]) -> list[str]:
    """Each column's name: its header, or with the smallest free count from 2 when that is taken."""
    used: set[str] = set()
    count: dict[str, int] = {}
    out = []
    for h in header:
        name, n = h, count.get(h, 1)
        while name in used:
            n += 1
            name = f"{h} ({n})".lstrip(" ")
        count[h] = n
        used.add(name)
        out.append(name)
    return out


def kept(base: list[str], head: list[str]) -> int | None:
    """The index of the first base line the head does not keep in order, or None."""
    at = 0
    for k, line in enumerate(base):
        while at < len(head) and head[at] != line:
            at += 1
        if at == len(head):
            return k
        at += 1
    return None


def part(text: str, heading: str | None) -> tuple[int, list[str]]:
    """The lines from the one line equal to the heading to the line before the next `# ` line, with
    the number of its first line; the whole text when the heading is None."""
    every = lines(text)
    if heading is None:
        return 1, every
    at = [k for k, line in enumerate(every) if line == heading]
    if len(at) != 1:
        raise Unreadable(f"the heading {heading!r} is in the text {len(at)} times, not once")
    end = next((k for k in range(at[0] + 1, len(every)) if every[k].startswith("# ")), len(every))
    return at[0] + 1, every[at[0]:end]
