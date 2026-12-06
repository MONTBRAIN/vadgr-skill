"""A strict subset of YAML: the forms GitHub workflow files use, and a refusal for everything else.

Set one imports only the standard library, which has no YAML parser. Reading a subset and
refusing the rest makes a difference from GitHub's reading a refusal instead of a misreading.
"""

import re

# YAML's printable set, less the byte order mark and the three Unicode line breaks (U+0085,
# U+2028, U+2029), which a YAML parser reads as the end of a line and this subset does not.
NOT_PRINTABLE = re.compile("[^\t\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufefe\uff00-\ufffd\U00010000-\U0010ffff]")
NULLS = frozenset({"~", "null", "Null", "NULL"})
PLAIN_FIRST = frozenset("&*!|>%@`'\"[]{},#?:")
ESCAPES = {"\\": "\\", '"': '"', "/": "/", "n": "\n", "t": "\t", "r": "\r"}
HEX = frozenset("0123456789abcdefABCDEF")
OUTSIDE = {"&": "an anchor", "*": "an alias", "!": "a tag", "?": "a complex key"}


class Refused(ValueError):
    def __init__(self, line: int, reason: str):
        super().__init__(f"line {line}: {reason}")
        self.line = line
        self.reason = reason


def load(text: str) -> dict:
    """The document's mapping, in file order; a value is a dict, a list, a str, or None."""
    if text.startswith("\ufeff"):
        raise Refused(1, "a byte order mark is outside the subset")
    text = text.replace("\r\n", "\n")
    raw = text.split("\n")
    if raw and raw[-1] == "":
        raw.pop()
    for n, line in enumerate(raw, 1):
        if "\r" in line:
            raise Refused(n, "a carriage return without a line feed")
        bad = NOT_PRINTABLE.search(line)
        if bad:
            raise Refused(n, f"the character U+{ord(bad.group()):04X} is outside the subset")
    return _Parser(raw).document()


def _is_item(s: str) -> bool:
    return s == "-" or s.startswith("- ")


def _colon(s: str):
    """Where a plain key ends: the first ':' followed by a space or the end, before any comment."""
    cut = s.find(" #")
    if cut >= 0:
        s = s[:cut]
    for i, ch in enumerate(s):
        if ch == ":" and (i + 1 == len(s) or s[i + 1] == " "):
            return i
    return None


def _outside(s: str, n: int) -> None:
    if s[0] in OUTSIDE:
        raise Refused(n, f"{OUTSIDE[s[0]]} is outside the subset")


def _quoted(s: str, start: int, n: int):
    """A quoted scalar from s[start], and the index after its closing quote."""
    quote = s[start]
    out = []
    i = start + 1
    while i < len(s):
        ch = s[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), i + 1
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            e = s[i + 1] if i + 1 < len(s) else ""
            if e and e in ESCAPES:
                out.append(ESCAPES[e])
                i += 2
                continue
            if e == "u" and len(s) >= i + 6 and all(c in HEX for c in s[i + 2:i + 6]):
                code = int(s[i + 2:i + 6], 16)
                if 0xD800 <= code <= 0xDFFF:
                    raise Refused(n, "a surrogate escape is outside the subset")
                out.append(chr(code))
                i += 6
                continue
            raise Refused(n, "an escape outside the subset")
        out.append(ch)
        i += 1
    raise Refused(n, "a quoted scalar must close on its line")


def _tail(rest: str, n: int) -> None:
    if rest.strip(" ") == "":
        return
    if rest.startswith(" ") and rest.strip(" ").startswith("#"):
        return
    raise Refused(n, "text after a closing quote or bracket")


def _plain(r: str, n: int, inflow: bool = False) -> str:
    cut = r.find(" #")
    if inflow and cut >= 0:
        raise Refused(n, "a comment inside a flow sequence is outside the subset")
    v = (r[:cut] if cut >= 0 else r).rstrip(" ")
    if v == "":
        raise Refused(n, "an empty item")
    if v[0] in PLAIN_FIRST or _is_item(v):
        raise Refused(n, f"a plain scalar starting with {v[0]!r} is outside the subset")
    if ": " in v or v.endswith(":"):
        raise Refused(n, "a plain scalar may not hold ': ' or end with ':'")
    if inflow and any(c in v for c in "[]{}"):
        raise Refused(n, "a flow sequence may not hold a collection")
    if v in NULLS:
        raise Refused(n, f"{v} reads as null and is outside the subset")
    return v


def _flow(s: str, n: int) -> list:
    items = []
    i = 1
    while True:
        while i < len(s) and s[i] == " ":
            i += 1
        if i >= len(s):
            raise Refused(n, "a flow sequence must close on its line")
        ch = s[i]
        if ch == "]":           # only before the first item: after a comma the check below runs
            i += 1
            break
        if ch in "'\"":
            v, i = _quoted(s, i, n)
        else:
            j = i
            while j < len(s) and s[j] not in ",]":
                j += 1
            v = _plain(s[i:j].strip(" "), n, inflow=True)
            i = j
        items.append(v)
        while i < len(s) and s[i] == " ":
            i += 1
        if i >= len(s):
            raise Refused(n, "a flow sequence must close on its line")
        if s[i] == "]":
            i += 1
            break
        if s[i] != ",":
            raise Refused(n, "text after an item")
        i += 1
        while i < len(s) and s[i] == " ":
            i += 1
        if i < len(s) and s[i] == "]":
            raise Refused(n, "a trailing comma is outside the subset")
    _tail(s[i:], n)
    return items


class _Parser:
    def __init__(self, raw):
        self.raw = raw
        self.i = 0

    def peek(self):
        """The next line outside a block scalar that holds a node: (column, text, line number)."""
        while self.i < len(self.raw):
            line = self.raw[self.i]
            n = self.i + 1
            if "\t" in line:
                raise Refused(n, "a tab is outside the subset")
            s = line.lstrip(" ")
            if s == "" or s.startswith("#"):
                self.i += 1
                continue
            if line.startswith(("---", "...")) and (len(line) == 3 or line[3] == " "):
                raise Refused(n, "a document marker is outside the subset")
            if line.startswith("%"):
                raise Refused(n, "a directive is outside the subset")
            return len(line) - len(s), s, n
        return None

    def document(self) -> dict:
        first = self.peek()
        if first is None:
            raise Refused(max(len(self.raw), 1), "an empty document")
        col, s, n = first
        if col != 0:
            raise Refused(n, "the document must start at column 0")
        if _is_item(s):
            raise Refused(n, "the document must be a mapping")
        return self.mapping(0)         # it reads to the end: no column is less than 0

    def block(self, col: int):
        _, s, _ = self.peek()
        return self.sequence(col) if _is_item(s) else self.mapping(col)

    def mapping(self, col: int, inline=None) -> dict:
        out = {}
        while True:
            if inline is not None:
                s, n = inline
                inline = None
            else:
                nxt = self.peek()
                if nxt is None:
                    break
                indent, s, n = nxt
                if indent < col:
                    break
                if indent > col:
                    raise Refused(n, "a line deeper than the node it would belong to")
                if _is_item(s):
                    raise Refused(n, "a sequence item where a mapping continues")
                self.i += 1
            key, rest = self.key(s, n)
            if key in out:
                raise Refused(n, f"a duplicate key {key}")
            out[key] = self.value(rest, n, col)
        return out

    def sequence(self, col: int) -> list:
        out = []
        while True:
            nxt = self.peek()
            if nxt is None:
                break
            indent, s, n = nxt
            if indent < col or (indent == col and not _is_item(s)):
                break
            if indent > col:
                raise Refused(n, "a line deeper than the node it would belong to")
            self.i += 1
            out.append(self.item(s, n, col))
        return out

    def item(self, s: str, n: int, col: int):
        rest = s[1:]
        body = rest.lstrip(" ")
        if body == "" or body.startswith("#"):
            nxt = self.peek()
            if nxt is not None and nxt[0] > col:
                return self.block(nxt[0])
            return None
        if _is_item(body):
            raise Refused(n, "a nested sequence on one line is outside the subset")
        if self.is_key(body):
            return self.mapping(col + 1 + len(rest) - len(body), inline=(body, n))
        return self.inline(body, n, col)

    def is_key(self, s: str) -> bool:
        if s[0] in "'\"":
            try:
                _, end = _quoted(s, 0, 0)
            except Refused:
                return False
            return s[end:end + 1] == ":" and (len(s) == end + 1 or s[end + 1] == " ")
        if s[0] in PLAIN_FIRST:
            return False
        return _colon(s) is not None

    def key(self, s: str, n: int):
        _outside(s, n)
        if s[0] in "'\"":
            k, end = _quoted(s, 0, n)
            after = s[end:]
            if not after.startswith(":") or (len(after) > 1 and after[1] != " "):
                raise Refused(n, "text after a closing quote or bracket")
            return k, after[1:]
        j = _colon(s)
        if j is None:
            raise Refused(n, "a line that is neither a key nor an item")
        k = s[:j].rstrip(" ")
        if k == "":
            raise Refused(n, "an empty key")
        if k == "<<":
            raise Refused(n, "a merge key is outside the subset")
        if k[0] in PLAIN_FIRST:
            raise Refused(n, f"a key starting with {k[0]!r} is outside the subset")
        return k, s[j + 1:]

    def value(self, rest: str, n: int, col: int):
        r = rest.strip(" ")
        if r == "" or r.startswith("#"):
            nxt = self.peek()
            if nxt is not None:
                indent, s, _ = nxt
                if indent > col:
                    return self.block(indent)
                if indent == col and _is_item(s):
                    return self.sequence(col)
            return None
        return self.inline(r, n, col)

    def inline(self, r: str, n: int, col: int):
        c = r[0]
        _outside(r, n)
        if c in "|>":
            return self.scalar_block(r, n, col)
        if c == "[":
            return _flow(r, n)
        if c == "{":
            if r.startswith("{}"):
                _tail(r[2:], n)
                return {}
            raise Refused(n, "a flow mapping is outside the subset")
        if c in "'\"":
            v, end = _quoted(r, 0, n)
            _tail(r[end:], n)
            return v
        return _plain(r, n)

    def scalar_block(self, r: str, n: int, col: int) -> str:
        style, header = r[0], r[1:]
        strip = header.startswith("-")
        if strip:
            header = header[1:]
        if header.strip(" ") and not (header.startswith(" ") and header.strip(" ").startswith("#")):
            raise Refused(n, "a block scalar header outside the subset")
        taken = []
        base = None
        j = self.i
        while j < len(self.raw):
            line = self.raw[j]
            if line.strip(" ") == "":
                taken.append(j)
                j += 1
                continue
            indent = len(line) - len(line.lstrip(" "))
            if base is None:
                if indent <= col:
                    break
                base = indent
            elif indent < base:
                break
            taken.append(j)
            j += 1
        self.i = j
        if base is None:
            return ""
        texts = []
        leading = True
        for k in taken:
            line = self.raw[k]
            blank = line.strip(" ") == ""
            if blank and leading and len(line) > base:
                raise Refused(k + 1, "a leading empty line deeper than the content")
            leading = leading and blank
            texts.append(line[base:] if len(line) > base else "")
        while texts and texts[-1] == "":
            texts.pop()
        body = "\n".join(texts) if style == "|" else _fold(texts)
        return body if strip else body + "\n"


def _fold(texts) -> str:
    out = ""
    first = True
    previous_deeper = False
    breaks = 0
    for t in texts:
        if t == "":
            breaks += 1
            continue
        deeper = t[0] in " \t"          # YAML counts a tab as well as a space
        if first:
            out = "\n" * breaks + t
        elif breaks == 0:
            out += ("\n" if deeper or previous_deeper else " ") + t
        else:
            out += ("\n" if deeper or previous_deeper else "") + "\n" * breaks + t
        first = False
        previous_deeper = deeper
        breaks = 0
    return out
