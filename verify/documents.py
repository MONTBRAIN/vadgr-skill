"""The documents of the gate comparison: how a document is read into lines, fences and tables, and
how two versions of a document are compared: line by line, the plan by its iteration tables and
version register, and the tracker by the facts its new lines claim."""

import re
from dataclasses import dataclass
from itertools import accumulate

from oracle.plans import fences, rows
from verify.facts import Beyond

_WIDEST = 64        # columns; the widest table of any runbook has 17, and a wider one costs its width times its rows
_DELIMITER = re.compile(r"[: ]*-[-: ]*")
_SPLIT = re.compile(r"(?<!\\)\|")
_HEADING = re.compile(r"(#{1,6}) (.*)")
_WHERE = "## Where each repo is now"
_ONE_VERSION = re.compile(r"\**`(\d+\.\d+\.\d+)`\**")
_VERSIONS = re.compile(r"`(\d+\.\d+\.\d+)`")
_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)")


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
    out, closed = fences(lines)
    if not closed:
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
        if len(header) > _WIDEST:
            raise Unreadable(f"line {k + 1}: a table of {len(header)} columns, and {_WIDEST} are the most that are read")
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


def plain(cell: str) -> str:
    """A cell of a table as the id, the title or the value that it shows, bold or not."""
    return " ".join(cell.replace("**", "").split())


def headings(every: list[str], fence: list[bool]) -> dict[int, tuple[int, str]]:
    """Each heading outside a fence: its line, its level and its title."""
    return {k: (len(m.group(1)), m.group(2)) for k, line in enumerate(every)
            if not fence[k] and (m := _HEADING.fullmatch(line))}


def section_ends(headings: dict, size: int) -> dict[int, int]:
    """For each heading, the next heading of its level or a higher one, or the end of the file."""
    ends, later = {}, []        # later: the headings after this one that may still end an earlier one
    for k in sorted(headings, reverse=True):
        level = headings[k][0]
        while later and later[-1][1] > level:
            later.pop()
        ends[k] = later[-1][0] if later else size
        later.append((k, level))
    return ends


def results(headings: dict, size: int) -> list[bool]:
    """Whether each line is in a section of results: one whose heading says so, with all below it."""
    inside, ends = [0] * (size + 1), section_ends(headings, size)
    for k, (_, title) in headings.items():
        if "results" in title.lower():
            inside[k + 1] += 1
            inside[ends[k]] -= 1
    return [held > 0 for held in accumulate(inside)]


def cell_tables(found: list[Table], in_results: list[bool]) -> list[Table]:
    """The tables of cells, for the gates of an item and for the comparison: one headed # or id, or one
    headed cell that is in no section of results, where such a table says how each cell ended."""
    return [t for t in found if (first := plain(t.header[0]).lower()) in ("#", "id") or (first == "cell" and not in_results[t.start])]


def loose(every: list[str], fence: list[bool], found: list[Table]) -> list[tuple[int, str]]:
    """Each run of lines that looks like a table and is none, so its rows would be read by nobody."""
    # tables() reads a whole run of pipe lines as one table or as none, so these lines are whole runs.
    in_a_table = {k for t in found for k in range(t.start, t.end)}
    piped = [not fence[k] and line.lstrip(" ").startswith("|") and k not in in_a_table for k, line in enumerate(every)]
    return [(k, f"line {k + 1}: a run of lines that start with | and make no table")
            for k in range(len(every)) if piped[k] and not (k and piped[k - 1])]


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


def _register(text: str) -> tuple[Table, list[list[str]]] | None:
    """The version register: the first table headed Status from the line `## Where each repo is now`
    to the next line that starts `## ` or `# `, with every cell of each of its rows; None when there
    is none."""
    every = lines(text)
    fence = fenced(every)
    start = next((k for k, line in enumerate(every) if line == _WHERE and not fence[k]), None)
    if start is None:
        return None
    end = next((k for k in range(start + 1, len(every)) if not fence[k] and every[k].startswith(("## ", "# "))), len(every))
    found = next((t for t in tables(every[:end], fence[:end]) if t.start > start and t.header[0] == "Status"), None)
    return None if found is None else (found, [cells(every[n]) for n, _ in found.rows])


def _by_name(raw: list[list[str]], skip: str | None) -> dict[str, list[list[str]]]:
    out: dict[str, list[list[str]]] = {}
    for row in raw:
        name = row[0] if row else ""
        if name != skip:
            out.setdefault(name, []).append(row)
    return out


def _compare_register(path: str, old_register: tuple, new_register: tuple | None, facts, repositories: dict) -> tuple[list, list]:
    if new_register is None:
        return [["register", "table"]], []
    (old, old_raw), (new, new_raw) = old_register, new_register
    lost: list = [["register", "header"]] if old.header != new.header else []
    old_released = [row for _, row in old.rows if row[0] == "Released"]
    new_released = [row for _, row in new.rows if row[0] == "Released"]
    one_each = len(old_released) == 1 and len(new_released) == 1
    before, after = _by_name(old_raw, "Released" if one_each else None), _by_name(new_raw, "Released" if one_each else None)
    for name in list(before) + [n for n in after if n not in before]:
        if before.get(name) != after.get(name):
            lost.append(["register", name])
    refused = []
    if one_each:
        was, now = old_released[0], new_released[0]
        for j in range(1, len(new.header)):
            cell = now[j]
            if j < len(was) and was[j] == cell:
                continue
            column = new.header[j].replace("`", "").strip(" ")
            try:
                newest = facts.newest(column) if column in repositories else None
            except Beyond as e:
                refused.append((path, f"the version register names {cell} for {column}: {e}"))
                continue
            if cell != (f"`{newest}`" if newest else "-"):
                refused.append((path, f"the version register names {cell} for {column}, and its newest release is "
                                      f"{newest or 'none'}"))
    return lost, refused


def compare_plan(path: str, base: str | None, head: str | None, facts, repositories: dict) -> tuple[list, list]:
    """What the head loses of the base's iteration tables and version register, and why the head's
    changed `Released` cells are refused. A base that cannot be read raises Unreadable; a head that
    cannot be read is refused and compared as empty, as is a deleted plan. A new plan loses nothing."""
    if base is None:
        return [], []
    old_register = _register(base)
    if old_register is None:
        raise Unreadable("it holds no version register")
    refused: list = []
    try:
        new_register = _register(head) if head is not None else None
        new_rows = rows(head) if head is not None else []
    except Unreadable as e:
        refused.append((path, str(e)))
        new_register, new_rows = None, []
    before, after = rows(base), new_rows
    lost: list = []
    if before != after:
        at = next(k for k in range(max(len(before), len(after)))
                  if k >= len(before) or k >= len(after) or before[k] != after[k])
        was, now = (before[at] if at < len(before) else None), (after[at] if at < len(after) else None)
        lost.append(["plan", (now or was).phase, at + 1, list(was.cells) if was else None, list(now.cells) if now else None])
    more_lost, more_refused = _compare_register(path, old_register, new_register, facts, repositories)
    return lost + more_lost, refused + more_refused


def _released(facts, repo: str, version: str) -> str | None:
    """Why the version is not known to be released in the repository, or None when it is."""
    try:
        return None if facts.released(repo, version) else f"{repo} {version} is not released"
    except Beyond as e:
        return f"{repo} {version}: {e}"


def _plain(cell: str) -> str:
    return cell.replace("*", "").replace("`", "").strip(" ")


def _row_faults(table: Table, row: list[str], facts, repositories: dict) -> list[str]:
    header = [_plain(h).lower() for h in table.header]
    if header[:2] == ["repo", "released"]:
        name = _plain(row[0])
        if name not in repositories:
            return [f"{row[0]} names no repository"]
        one = _ONE_VERSION.fullmatch(row[1])
        if one is None:
            return [f"{row[1]} is not exactly one version"]
        why = _released(facts, name, one.group(1))
        return [why] if why else []
    if header[:2] == ["#", "iteration"] and len(header) > 2 and header[-1] == "state":
        if not row[-1].replace("*", "").lstrip(" ").lower().startswith("done"):
            return []
        faults = []
        for j, h in enumerate(table.header):
            name = _plain(h)
            if name in repositories:
                faults += [why for v in _VERSIONS.findall(row[j]) if (why := _released(facts, name, v))]
        return faults
    return []


def compare_progress(path: str, base: str | None, head: str | None, facts, repositories: dict) -> list:
    """Why the head's new lines of the tracker are refused: each row that the base does not hold
    below the same header line, and each other line that no line of the base equals, is checked
    against the facts. A removed or changed line is no loss. A base that cannot be read raises."""
    if head is None:
        return []
    before = lines(base or "")
    # A row is old only below the same header line, so that no change of a header, a delimiter row
    # or the table that holds a row turns the checks of an old row off.
    old_rows = {(before[t.start], before[n]) for t in tables(before, fenced(before)) for n, _ in t.rows}
    try:
        every = lines(head)
        found = tables(every, fenced(every))
    except Unreadable as e:
        return [(path, str(e))]
    old = set(before)
    row_of = {n: (t, row) for t in found for n, row in t.rows}
    fulls = set(repositories.values())
    refused = []
    for k, line in enumerate(every):
        if (every[row_of[k][0].start], line) in old_rows if k in row_of else line in old:
            continue
        faults = _row_faults(*row_of[k], facts, repositories) if k in row_of else []
        for m in _URL.finditer(line):
            url, full = m.group(0), f"{m.group(1)}/{m.group(2)}"
            if full not in fulls:
                faults.append(f"{url} is not a pull request of the repositories")
                continue
            if len(m.group(3)) > 18:        # no pull request has such a number, and int() would refuse it
                faults.append(f"{url} is not merged")
                continue
            number = int(m.group(3))
            try:
                if not facts.merged(full, number):
                    faults.append(f"{url} is not merged")
            except Beyond as e:
                faults.append(f"{url}: {e}")
        refused += [(path, f"line {k + 1}: {why}") for why in faults]
    return refused
