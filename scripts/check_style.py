#!/usr/bin/env python3
"""Nothing this project ships should read as machine-written.

`check_docs.py` asks whether the documents agree with each other. This asks
something narrower and mechanical: does the prose carry the tells of generated
text - in markdown, code comments, docstrings, commit templates, and above all
in **the words on the screen**, which is where a reader meets them first.

    python3 scripts/check_style.py                    # the four repos
    python3 scripts/check_style.py path/to/file.md    # one file
    python3 scripts/check_style.py ../vadgr-mobile/lib  # a directory

Exit 0 means clean. Anything else means a tell got through.

Two classes, deliberately separated:

* **Errors** are mechanical and never debatable. An em dash is an em dash.
* **Warnings** are words that *often* signal generated prose but sometimes
  belong. They are printed and do not fail the run, because a check that fires
  on correct work teaches everyone to ignore the output
  (`general/ENGINEERING.md`, and this project has learned it twice).

`history/` is never scanned. It is frozen, and it is not edited to satisfy a
rule written after it.
"""
from __future__ import annotations

import pathlib
import re
import sys

DOCS = pathlib.Path(__file__).resolve().parent.parent
ROOT = DOCS.parent

# The no-argument sweep is the four repos of this project and nothing beside
# them. The workspace parent also holds personal notes no repo ships, and a
# default that always fails on prose outside the project is a red everyone
# learns to skim past.
REPOS = [DOCS, ROOT / "vadgr", ROOT / "vadgr-mobile", ROOT / "vadgr-computer-use"]

# Files whose text a human eventually reads. Binaries, locks and generated
# artifacts are not prose and are not checked.
SUFFIXES = {".md", ".py", ".dart", ".css", ".html", ".sh", ".yaml", ".yml",
            ".txt", ".kt", ".swift", ".js", ".ts", ".rs"}

SKIP_PARTS = {"history", ".venv", "venv", ".cu_venv", "build", "node_modules",
              ".git", ".dart_tool", "__pycache__", ".gradle", "Pods", "ephemeral",
              # vendored dependencies. Their prose is not ours to fix, and a
              # check that fires on files nobody will ever edit is one everyone
              # learns to ignore. Named by the directory every layout uses
              # rather than by each virtualenv's name, which varies.
              "site-packages", "dist-packages",
              # throwaway agent checkouts, and machine-written artifacts:
              # e2e_evidence/*/SUMMARY.md is prose and is NOT skipped, only the
              # artifacts under it, which are logs and JSON nobody wrote
              ".claude", "worktrees", "artifacts",
              # build output, generated from source that IS checked
              "dist", "out", "coverage"}

# Generated intermediates, rewritten on every render from a source that is
# checked. Named rather than skipped by folder, since they sit beside the source.
SKIP_NAMES = re.compile(r"^_.*\.html$")


def is_captured_artifact(path: pathlib.Path) -> bool:
    """True for a machine-written capture under `e2e_evidence/`.

    Evidence is a verbatim record. A capture holds whatever the machine printed,
    and the machine sometimes prints an em dash: LibreOffice titles its windows
    `Untitled 2 - LibreOffice Writer` with one, and that title landed in a probe
    log. Editing the log to satisfy this check would falsify the evidence, which
    is the one thing evidence may never be.

    So the rule the comment above always stated is now the rule the code
    applies: under `e2e_evidence/`, prose is checked and captures are not.
    Markdown there is written by a person, so `SUMMARY.md`, `README.md` and
    `PRECONDITIONS.md` stay in scope; logs, transcripts and JSON do not.
    """
    return "e2e_evidence" in path.parts and path.suffix != ".md"

# --- errors: mechanical, never a false positive ---------------------------

# Written as escapes so this file does not flag itself - a check that
# reports its own definition line teaches everyone to ignore its output.
EM_DASH, EN_DASH = "\u2014", "\u2013"   # style-check: allow

DASHES = {
    EM_DASH: ("em dash", "a colon, a full stop, brackets, or a spaced hyphen"),
    EN_DASH: ("en dash", "a plain hyphen, or the word 'to' for a range"),
}

# The same characters wearing a disguise. A caption written as an HTML entity renders as
# an em dash on screen while a search for the character finds nothing, which is
# exactly how one survived a full sweep of every repository and was spotted by a
# person looking at the rendered mockup.
ENCODED = {   # style-check: allow
    "&mdash;": "em dash, written as an HTML entity",   # style-check: allow
    "&ndash;": "en dash, written as an HTML entity",   # style-check: allow
    "\\u2014": "em dash, written as a unicode escape",   # style-check: allow
    "\\u2013": "en dash, written as a unicode escape",   # style-check: allow
}

# A line carrying this marker is skipped. Use it only where the character or
# the word is the subject rather than the prose: the grep that hunts them, a
# table or a rule naming them, an excerpt being quoted verbatim. It exempts
# nothing by default - every use is deliberate, per line, and one grep for
# the marker audits them all. In markdown it rides in an HTML comment, which
# the rendered page never shows.
ALLOW = "style-check: allow"

# --- warnings: usually a tell, occasionally the right word ----------------

# Each row carries the marker for the same reason ENCODED's rows do: the
# definition of a tell contains the tell, and a checker that flags its own
# table is the first output everyone learns to ignore. The lines in
# AGENTS.md and ENGINEERING.md that quote these words as rules carry the
# same marker, because there too the word is the subject, not the prose.
TELLS = [
    (r"\bdelve\b", "delve"),   # style-check: allow
    (r"\bleverag(e|es|ed|ing)\b", "leverage"),   # style-check: allow
    (r"\bseamless(ly)?\b", "seamless"),   # style-check: allow
    (r"\brobust\b", "robust"),   # style-check: allow
    (r"\bit'?s worth noting\b", "it's worth noting"),   # style-check: allow
    (r"\bit'?s important to note\b", "it's important to note"),   # style-check: allow
    (r"\bin today'?s .{0,20}(world|landscape)\b", "in today's ... landscape"),   # style-check: allow
    (r"\bunlock(ing)? the (power|potential)\b", "unlock the power"),   # style-check: allow
    (r"\bdive deep(er)? into\b", "dive deeper into"),   # style-check: allow
    (r"\ba testament to\b", "a testament to"),   # style-check: allow
    (r"\bnavigat(e|ing) the complexit", "navigating the complexities"),   # style-check: allow
    (r"\bcrucial\b", "crucial"),   # style-check: allow
    (r"\bmoreover\b", "moreover"),   # style-check: allow
    (r"\bfurthermore\b", "furthermore"),   # style-check: allow
]
TELLS = [(re.compile(p, re.I), name) for p, name in TELLS]


def targets(args: list[str]) -> list[pathlib.Path]:
    """Every file worth reading under the given paths, or the four repos."""
    roots = [pathlib.Path(a) for a in args] if args else [r for r in REPOS if r.is_dir()]
    out: list[pathlib.Path] = []
    for r in roots:
        if r.is_file():
            out.append(r)
            continue
        for p in r.rglob("*"):
            if (p.is_file() and p.suffix in SUFFIXES
                    and not SKIP_PARTS & set(p.parts)
                    and not SKIP_NAMES.match(p.name)
                    and not is_captured_artifact(p)):
                out.append(p)
    return sorted(set(out))


# A dash as a number, in decimal or in hexadecimal, with leading zeros or none.
NUMERIC = re.compile(r"&#(0*821[12]|[xX]0*201[34]);")


def text_of(data: bytes) -> str:
    """A text in the width it was written in: UTF-16 by its byte order mark, or by the NUL byte that
    stands beside each ASCII letter; else UTF-8."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "ignore")
    if data[1::2].count(0) > len(data) // 4:
        return data.decode("utf-16-le", "ignore")
    if data[0::2].count(0) > len(data) // 4:
        return data.decode("utf-16-be", "ignore")
    return data.decode("utf-8", "ignore")


def scan(path: pathlib.Path) -> tuple[list[str], list[str]]:
    # A file that cannot be read raises, and main says so: it is no clean file.
    lines = text_of(path.read_bytes()).splitlines()
    errors, warnings = [], []
    full = path.resolve()
    try:
        rel = full.relative_to(ROOT)
    except ValueError:
        rel = full

    # A byte order mark at the start of a source file.
    #
    # Two Rust files picked one up from an editor on a Windows pass. Rust
    # tolerates it, so every suite stayed green and the only visible trace was
    # one line of diff noise on an unrelated `use`. Nothing else in the four
    # repos carries one, and a BOM breaks concatenation, shebangs and a few
    # tools that read the first bytes, so it is an error rather than a warning.
    if path.read_bytes().startswith(b"\xef\xbb\xbf"):
        errors.append(
            f"    {rel}:1 byte order mark - strip the leading EF BB BF"
        )
    for n, line in enumerate(lines, 1):
        # A line may legitimately contain the characters: the command that finds
        # them, this file's own table, a quoted excerpt from history. Marking it
        # is explicit and greppable, which special-casing filenames is not.
        if ALLOW in line:
            continue
        for ch, (label, instead) in DASHES.items():
            if ch in line:
                errors.append(f"{rel}:{n} {label} - use {instead}\n"
                              f"          {line.strip()[:96]}")
        for enc, label in ENCODED.items():
            if enc in line:
                errors.append(f"{rel}:{n} {label} - it renders as one\n"
                              f"          {line.strip()[:96]}")
        if NUMERIC.search(line):
            errors.append(f"{rel}:{n} dash, written as a numeric entity - it renders as one\n"
                          f"          {line.strip()[:96]}")
        for pat, name in TELLS:
            if pat.search(line):
                warnings.append(f"{rel}:{n} '{name}'\n"
                                f"          {line.strip()[:96]}")
    return errors, warnings


def main(argv: list[str]) -> int:
    gone = next((a for a in argv if not pathlib.Path(a).exists()), None)
    if gone is not None:
        print(f"  ERROR: {gone} is not there")
        return 2
    files = targets(argv)
    errors, warnings = [], []
    for f in files:
        try:
            e, w = scan(f)
        except Exception as exc:
            # Loudly. A check that crashes quietly and exits 0 is the worst
            # possible outcome: it reads exactly like a clean run.
            print(f"  ERROR scanning {f}: {exc}")
            return 2
        errors += e
        warnings += w

    print(f"  scanned {len(files)} files")

    if warnings:
        print(f"\n  {len(warnings)} word(s) that often signal generated prose "
              f"- judge each, they do not fail this check:")
        for w in warnings[:40]:
            print(f"    {w}")
        if len(warnings) > 40:
            print(f"    ... and {len(warnings) - 40} more")

    if errors:
        # The label counts findings, not dashes. It said "dash(es)" while a byte
        # order mark was among them, which tells the reader to go looking for a
        # character that is not there.
        print(f"\n  FAIL  {len(errors)} character(s) that should not be here:")
        for e in errors[:60]:
            print(f"    {e}")
        if len(errors) > 60:
            print(f"    ... and {len(errors) - 60} more")
        print("\n  Nothing outside history/ should match.")
        return 1

    print("\n  STYLE CLEAN - no em dashes, no en dashes")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
