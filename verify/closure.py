"""The closure of set one: every file a set one job executes, read from fetched files with their git
modes and executed never, and the code owners check that gives each of them to the owner alone."""

from __future__ import annotations

import argparse
import ast
import functools
import codecs
import hashlib
import io
import json
import posixpath
import re
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

from verify.cells import blob
from verify.owners import PLACES, Owners, matches
from verify.record import NotFetched
from verify.workflow_yaml import Refused, load
from verify.workflows import Rules, fold, is_workflow, tree as workflow_tree, with_key

ROOT = "root"
_LINK, _SUBMODULE, EXECUTABLE = "120000", "160000", "100755"
_MODES = frozenset({"100644", EXECUTABLE, _LINK, _SUBMODULE})

# The extensions of a file the walk counts as runnable; the fetch job reads every blob that has one.
RUNNABLE = (".py", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".psd1", ".js", ".mjs", ".cjs", ".ts", ".bat",
            ".cmd", ".dart", ".rb", ".pl", ".exe", ".com")
_SHELL_EXT = (".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd")
_LOADABLE = (".py", ".pyc", ".pyd", ".so")
_PYTHONS = frozenset({"python", "python3", "py"})
_SH_SHELLS = frozenset({"sh", "bash", "zsh"})
_PS_SHELLS = frozenset({"pwsh", "powershell"})
# Words that run what follows them, which a data word may not be: a tool could hand them its arguments.
_INTERPRETER_WORDS = _PYTHONS | _SH_SHELLS | _PS_SHELLS | {"node", "cmd"}
_RUNS_TEXT = frozenset({"call", "eval", "iex", "invoke-expression"})
_FOLDER = frozenset({"cd", "chdir", "pushd", "popd", "set-location", "push-location", "pop-location", "sl", "export"})
_JOB_ENV = frozenset({"GITHUB_ENV", "GITHUB_PATH"})
_RUNNERS = frozenset({"pytest", "py.test", "npx", "yarn", "pnpm", "make", "tox", "nox", "deno", "bun"})
_RUNNERS2 = frozenset({("cargo", "r"), ("cargo", "run"), ("cargo", "t"), ("cargo", "test"),
                       ("dart", "run"), ("dart", "test"),
                       ("dotnet", "test"),
                       ("flutter", "test"),
                       ("go", "generate"), ("go", "run"), ("go", "test"),
                       ("npm", "cit"), ("npm", "clean-install-test"), ("npm", "exec"), ("npm", "install-ci-test"),
                       ("npm", "install-test"),
                       ("npm", "it"), ("npm", "pack"), ("npm", "publish"), ("npm", "restart"), ("npm", "rum"),
                       ("npm", "run"), ("npm", "run-script"), ("npm", "start"), ("npm", "stop"), ("npm", "t"),
                       ("npm", "sit"), ("npm", "test"), ("npm", "tst"), ("npm", "urn"), ("npm", "x"),
                       ("poetry", "run"),
                       ("uv", "run")})
_RUNNER_ORDER = sorted(_RUNNERS2)
# npm runs scripts from many commands and any start of a name, so a tool npm may run only these commands.
_NPM_INSTALLS = frozenset({"ci", "clean-install", "i", "in", "ins", "inst", "insta", "instal", "install"})
_RUNNER_MODULES = frozenset({"pytest", "unittest"})
_RUNNER_HEADS = frozenset(h for h, _ in _RUNNERS2)
_SH_KEYWORDS = frozenset({"if", "then", "else", "elif", "fi", "do", "done", "while", "until"})
_PYTHON_FLAGS = frozenset({"-B", "-E", "-I", "-O", "-OO", "-s", "-S", "-u"})
_SH_FLAGS = frozenset({"-e", "-u", "-x", "--noprofile", "--norc"})
_PS_FLAGS = frozenset({"-noprofile", "-noninteractive", "-nologo"})
_LOOKUP_EXT = (".ps1", ".cmd", ".bat", ".exe", ".com")
# The runner images' default PATHEXT, with the two a Python install adds; cmd tries each of them.
_PATHEXT = (".com", ".exe", ".bat", ".cmd", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".msc", ".cpl", ".py", ".pyw")
_CMD_EXT = (".ps1",) + _PATHEXT
# A `#!` line names one interpreter in a system folder, or `/usr/bin/env` and a name, with no argument.
_HASH_BANG = re.compile(rb"#! ?(?:/bin/|/usr/bin/|/usr/local/bin/|/usr/bin/env )([A-Za-z0-9_.+-]+)\Z")
_ENVIRON = frozenset({"os.environ", "os.environb"})
_ENVIRON_READS = frozenset({"get", "items", "keys", "values", "copy"})
# The step `shell` values the script rule reads, and the shell each is: the names and GitHub's own forms.
_SHELL_VALUES = {"bash": "sh", "sh": "sh", "pwsh": "pwsh", "powershell": "pwsh", "cmd": "cmd",
                 "bash --noprofile --norc -eo pipefail {0}": "sh", "sh -e {0}": "sh",
                 "pwsh -command \". '{0}'\"": "pwsh", "powershell -command \". '{0}'\"": "pwsh",
                 '%ComSpec% /D /E:ON /V:OFF /S /C "CALL "{0}""': "cmd"}
_WORD_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./:@+-")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=")
_SH_VAR = re.compile(r"\$(?:\{[A-Za-z0-9_]+\}|[A-Za-z0-9_]+)")
_PS_VAR = re.compile(r"\$(?i:env):[A-Za-z0-9_]+")
_CMD_VAR = re.compile(r"%[A-Za-z0-9_]+%")
_SHADOWS = frozenset(sys.stdlib_module_names) | {"sitecustomize", "usercustomize", "java", "vms_lib", "_winreg",
                                                  "win32evtlog", "win32evtlogutil", "test", "tzdata", "pip", "pgen2"}
# A module that runs a process, changes the import path or reads its own .pth files under another name.
_DYNAMIC_MODULES = frozenset({"importlib", "runpy", "posix", "nt", "_posixsubprocess", "_winapi", "site", "pkgutil",
                              "builtins"})
# A module reached as the attribute of another is read under a name that no rule knows.
_REACHED = frozenset({"os", "sys", "subprocess", "builtins", "importlib"})
# What decides where an import is found: a write to any of them is refused.
_IMPORT_PATHS = frozenset({"sys.path", "sys.meta_path", "sys.path_hooks", "sys.path_importer_cache"})
_DYNAMIC_CALLS = frozenset({"exec", "eval", "compile", "__import__"})
_CHDIR = frozenset({"os.chdir", "os.fchdir", "contextlib.chdir"})
_SHELL_CALLS = frozenset({"os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput",
                          "asyncio.create_subprocess_shell"})
_ARGS_CALLS = frozenset({"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
                         "subprocess.check_output", "pty.spawn", "os.startfile", "os.posix_spawn", "os.posix_spawnp"})
_EXEC = frozenset(f"os.exec{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe"))
_SPAWN = frozenset(f"os.spawn{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe"))
_PROCESS = _SHELL_CALLS | _ARGS_CALLS | _EXEC | _SPAWN | {"asyncio.create_subprocess_exec"}
# A program of a process list whose later items a non-literal could make run something else.
_RUNS_OTHERS = _INTERPRETER_WORDS | {"env", "xargs", "sudo"}
# The review's one call. With its tools on, `claude` runs what its input asks, so the word fits only
# as the first item of exactly this list.
CLAUDE = ("claude", "-p", "--model", "fable", "--effort", "high", "--output-format", "json", "--tools", "",
          "--strict-mcp-config")


@dataclass(frozen=True)
class File:
    """A file of a tree, equal to another by mode and git blob id: its bytes are left out of
    equality, so a file read and the same file unread are equal and two unread files differ."""
    mode: str
    data: bytes | None = field(compare=False)   # None for a file whose bytes were not read
    blob: str


def bytes_of(files: dict, path: str) -> bytes:
    """The bytes of a file of the tree; NotFetched when the fetch job did not read them, so the
    reading fails rather than read the file as empty or refuse it."""
    data = files[path].data
    if data is None:
        raise NotFetched(f"{path}: its bytes were not fetched")
    return data


@dataclass
class Closure:
    files: dict = field(default_factory=dict)       # {path: via}
    edges: dict = field(default_factory=dict)       # {path: [path]}
    refused: list = field(default_factory=list)     # [(path, reason)]


@dataclass(frozen=True)
class Allow:
    """What the owner allows in executable text: the tools a command word may name, the modules `-m`
    may name that no place of the tree holds, the GitHub expressions, and the names a `NAME=value`
    word or a workflow `env` key may set."""
    tools: frozenset = frozenset()
    modules: frozenset = frozenset()
    expressions: frozenset = frozenset()
    env: frozenset = frozenset()

    @classmethod
    def of(cls, constants: dict) -> "Allow":
        found = {}
        for key, name in (("script_tools", "tools"), ("script_modules", "modules"),
                          ("script_expressions", "expressions"), ("script_env", "env")):
            value = constants.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"{key} is not a list of strings")
            found[name] = frozenset(value)
        return cls(**found)


class _Unfit(Exception):
    """Text that does not fit the grammar: what does not fit."""


@dataclass
class _Word:
    text: str                 # the word with its quotes removed
    built: bool = False       # holds a variable or a GitHub expression, so it is built at run time
    data_only: bool = False   # holds a `%`
    pieces: list = field(default_factory=list)     # each quoted part, split at white space
    name: str | None = None   # the name of a `NAME=value` word


def _name(word: str) -> str:
    """A command word by its last path segment, lower case, with `.exe` and a version dropped."""
    last = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    last = last.removesuffix(".exe")
    return re.sub(r"(?<=[a-z])[0-9.]+$", "", last)


def _runner_name(word: str) -> str:
    """A runner word by its last path segment, lower case, with `.exe`, `.cmd`, `.bat` or `.ps1` dropped."""
    last = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        last = last.removesuffix(ext)
    return last


def _runner(words: list) -> str | None:
    """A runner anywhere in a command; a two-word runner's second word may be any later word of it,
    matched as the whole word, where the first word is matched by its last path segment."""
    texts = [w for w in words if w]
    names = [_runner_name(w) for w in texts]
    # Each word's last place, so a head word looks ahead once.
    last = {word: j for j, word in enumerate(texts)}
    for j, name in enumerate(names):
        if name in _RUNNERS:
            return name
        later = next((s for h, s in _RUNNER_ORDER if h == name and last.get(s, -1) > j), None)
        if later:
            return f"{name} {later}"
    return None


_CUT = re.compile(r"([=,:@+])")       # the characters a word's values are cut at
_TOKENS = re.compile(r"([=,:@+/])")    # and its pieces, at those and at /, the characters kept
_DOTS = re.compile(r"(?:^|[=,:@+/])\.\.+(?=$|[=,:@+/])")   # a piece of two dots or more
_OPTION = re.compile(r"[-+/]([A-Za-z0-9]+)")   # a value that may be an option with its own value joined
_MOST_PIECES = 32                      # a tree path of more pieces is refused, which bounds a word's reading
_LONGEST_FILE_NAME = 255               # and one with a longer name in bytes, which no runner's file system holds
# The longest name the data rule looks for, so the option forms of a value are read for names no further.
_LONGEST_NAME = max(len(n) for n in _INTERPRETER_WORDS | _RUNS_TEXT | _RUNNERS | _RUNNER_HEADS | {"npm", "source"})


def _pieces(text: str) -> list:
    """A word or a tree path as the rule reads it: piece, character, piece, ..., piece, as `_written` gives it."""
    return _written(text)[0]


def _written(text: str) -> tuple:
    """A word or a tree path as the rule reads it, and beside it each piece as written: piece, character,
    piece, ..., piece, cut at `/`, `=`, `,`, `:`, `@` and `+`. Each piece loses its trailing dots and spaces,
    as a Windows runner drops them at a name's end and a tool that splits the word may leave them at a
    piece's end, and a piece left empty between two `/` goes with one of them, as `./` and `//` name
    nothing. Every step acts on one piece, so the reading of a run of pieces does not depend on the pieces
    around it; the pieces as written stand at the same places, so a check of what was dropped reads the
    piece it checks."""
    tokens = _TOKENS.split(text)
    out, raw = [tokens[0].rstrip(". ")], [tokens[0]]
    for k in range(1, len(tokens), 2):
        separator, piece = tokens[k], tokens[k + 1].rstrip(". ")
        if separator == "/" and out[-1] == "" and len(out) > 1 and out[-2] == "/":
            out[-1], raw[-1] = piece, tokens[k + 1]
        else:
            out += [separator, piece]
            raw += [separator, tokens[k + 1]]
    return out, raw


def _name_forms(value: str) -> list:
    """The option forms of a value that may hide a name, as `-ebash` hides `bash`: without its sign and each
    count of the letters and digits after it. A name is a last segment, which every form of a value with a
    `/` shares, so only a value without one has forms. A form's name is the value's name less the count, so
    only the counts that leave no more than the longest name, and no less than one character, are read."""
    m = _OPTION.match(value)
    body = value[1:]
    if not m or "/" in body or "\\" in body:
        return []
    core = _name(body)
    return [body[c:] for c in range(max(0, len(core) - _LONGEST_NAME), min(len(m.group(1)), len(core) - 1) + 1)]


@functools.lru_cache(maxsize=4096)
def _readings(word: str, forms: bool = True) -> tuple:
    """A data word, each of its values, and with `forms` the name forms of each value, a value after `+`
    read with its own sign and with the `+`, as the data rule reads them for names: a name joined to an
    option, as `--exec=bash` or `-ebash`, is read as it is alone."""
    parts = _CUT.split(word)
    out = [word]
    for k in range(0, len(parts), 2):
        if parts[k] != word:
            out.append(parts[k])
        if forms:
            for value in [parts[k]] + (["+" + parts[k]] if k and parts[k - 1] == "+" else []):
                out.extend(_name_forms(value))
    return tuple(out)


def _segments(names: list) -> list:
    """A path's names as Windows and the shells read them: every trailing dot and space of a name
    dropped, empty and `.` names dropped, and a name followed by `..` removed with it."""
    out: list = []
    for name in names:
        name = name if name in (".", "..") else name.rstrip(". ")
        if name in ("", "."):
            continue
        if name == ".." and out and out[-1] != "..":
            out.pop()
        else:
            out.append(name)
    return out


def _file_dialect(path: str) -> str:
    """By its extension, in its case, as every extension of the closure is matched."""
    return "pwsh" if path.endswith((".ps1", ".psm1")) else "cmd" if path.endswith((".bat", ".cmd")) else "sh"


def _bare(word: str) -> bool:
    return "/" not in word and "\\" not in word


def _env_name(word: str) -> str:
    """A word as a name: a leading `$`, `${...}`, cmd's `%...%` and `env:` dropped."""
    bare = word.lstrip("$").removeprefix("{").removesuffix("}")
    if len(bare) > 2 and bare.startswith("%") and bare.endswith("%"):
        bare = bare[1:-1]
    return bare[4:] if bare.lower().startswith("env:") else bare


def _element(s: str, j: int, dialect: str | None, allow: Allow, quoted: bool) -> tuple[str, bool, bool, int]:
    """One part of a word at `s[j]`: its text, whether it is built at run time, whether it may only
    be data, and where the next part starts. Anything the grammar does not allow raises."""
    c = s[j]
    if s.startswith("${{", j):
        end = s.find("}}", j + 3)
        if end < 0:
            raise _Unfit("${{ with no }} on its line")
        expression = s[j + 3:end].strip(" \t")
        if expression not in allow.expressions:
            raise _Unfit(f"${{{{ {expression} }}}}: an expression script_expressions does not name")
        return s[j:end + 2], True, False, end + 2
    if c == "$":
        pattern = _SH_VAR if dialect in ("sh", None) else _PS_VAR if dialect == "pwsh" else None
        found = pattern.match(s, j) if pattern else None
        if found is None:
            raise _Unfit(f"{s[j:j + 12]}: a $ that is no variable of this text's shell")
        return found.group(0), True, False, found.end()
    if c == "%":
        if dialect == "cmd":
            found = _CMD_VAR.match(s, j)
            if found is None:
                raise _Unfit("%: no variable of cmd")
            return found.group(0), True, False, found.end()
        if dialect in ("sh", "pwsh"):
            return c, False, True, j + 1
        raise _Unfit("%")
    if c == "\\":
        if dialect in ("cmd", "pwsh"):
            return c, False, False, j + 1
        raise _Unfit("\\")
    if c in ",=":
        if dialect != "cmd" or quoted:
            return c, False, False, j + 1
        raise _Unfit(f"{c}, which cmd reads as a separator")
    if c in _WORD_CHARS or (quoted and c in " \t"):
        return c, False, False, j + 1
    raise _Unfit(c)


def _word(line: str, i: int, dialect: str | None, allow: Allow) -> tuple[_Word, int]:
    """The word that starts at `line[i]`, and where it ends."""
    if line[i] == "=":
        raise _Unfit("a word that starts with =")
    start, parts, built, data_only, quoted = i, [], False, False, False
    while i < len(line) and line[i] not in " \t;|&<>":
        if line[i] in "'\"":
            quote = line[i]
            close = line.find(quote, i + 1)
            if close < 0:
                raise _Unfit(f"{quote}: a quote that does not close on its line")
            inner = line[i + 1:close]
            j, text = 0, []
            while j < len(inner):
                part, b, d, j = _element(inner, j, dialect, allow, True)
                text.append(part)
                built, data_only = built or b, data_only or d
            parts.append("".join(text))
            quoted = True
            i = close + 1
        else:
            part, b, d, i = _element(line, i, dialect, allow, False)
            parts.append(part)
            built, data_only = built or b, data_only or d
    assignment = _ASSIGNMENT.match(line, start)
    name = assignment.group(1) if assignment and assignment.end() <= i else None
    whole = "".join(parts)
    # A word with a quote in it is read again as the words its unquoted text splits into.
    return _Word(whole, built, data_only, whole.split() if quoted else [], name), i


def _tokens(line: str, dialect: str | None, allow: Allow) -> list:
    """The words, separators and redirections of a line of commands."""
    out, i = [], 0
    while i < len(line):
        c = line[i]
        if c in " \t":
            i += 1
        elif line.startswith(("&&", "||"), i):
            out.append(("sep", line[i:i + 2]))
            i += 2
        elif c in "|;":
            out.append(("sep", c))
            i += 1
        elif c in "&<":
            raise _Unfit(c)
        else:
            fixed = next((r for r in ("2>&1", "1>&2", ">&2") if line.startswith(r, i)), None)
            op = fixed or next((r for r in ("2>", ">>", ">") if line.startswith(r, i)), None)
            if fixed:
                i += len(fixed)
                if i < len(line) and line[i] not in " \t;|":
                    raise _Unfit(f"{fixed}{line[i]}: a redirection that does not fit")
                out.append(("redirect", fixed, None))
            elif op:
                i += len(op)
                while i < len(line) and line[i] in " \t":
                    i += 1
                if i >= len(line) or line[i] in ";|&<>":
                    raise _Unfit(f"{op} with no word after it")
                target, i = _word(line, i, dialect, allow)
                out.append(("redirect", op, target))
            else:
                word, i = _word(line, i, dialect, allow)
                if i < len(line) and line[i] == ">" and word.text.isdigit() and not word.built:
                    raise _Unfit(f"{word.text}>: a redirection that does not fit")
                out.append(("word", word))
    return out


def _commands(tokens: list) -> list:
    """The commands of a line, each its words and redirections; only a last `;` may end a line."""
    commands, current, seps = [], [], []
    for token in tokens:
        if token[0] == "sep":
            commands.append(current)
            seps.append(token[1])
            current = []
        else:
            current.append(token)
    commands.append(current)
    for k, command in enumerate(commands):
        if not command and not (k == len(commands) - 1 and seps and seps[-1] == ";" and k > 0 and commands[k - 1]):
            raise _Unfit("a separator with no command beside it")
    return [c for c in commands if c]


class _Walk:
    def __init__(self, files: dict, workflows: dict, python: str, allow: Allow):
        self.files, self.workflows, self.pin, self.allow = files, workflows, python, allow
        self.out = Closure()
        self._edges: dict[str, set] = {}
        self._seen: set = set()
        self._shadowed: set = set()
        self._shell_folder: dict[str, str] = {}
        self._shell_named: dict[str, bool] = {}
        self._queue: list = []
        self._at, self._at_label = "", None      # the line being read, and the text it is a line of
        self._refused: set = set()
        self.lower: dict[str, list] = {}
        self.dirs: set = {""}
        # Each tree path as a word is read, lower case, as a trie of its pieces: each piece maps to
        # the paths that end there and to the next node by the character after it. A walk follows a word
        # piece by piece and leaves at the first piece no path continues with. A path of more pieces than
        # the limit, with a name longer than a file system holds, or with a backslash, which a Windows runner
        # reads as a folder, is refused below and left out, so no walk is longer than the limit and no
        # option form is read past the longest piece.
        self.trie: dict = {}
        self._folders: dict = {}
        self.longest_piece = 0
        unread = []
        for path in files:
            tokens = _pieces(path.lower())
            if len(tokens) // 2 + 1 > _MOST_PIECES:
                unread.append((path, f"a path of more than {_MOST_PIECES} pieces, which the rule does not read"))
                continue
            if "\\" in path:
                unread.append((path, "a name with a backslash, which a Windows runner reads as a folder"))
                continue
            if "__pycache__" in path.lower().split("/"):
                unread.append((path, "a folder of compiled Python, which Python may run in place of a source"))
                continue
            if any(len(name.encode("utf-8")) > _LONGEST_FILE_NAME for name in path.split("/")):
                unread.append((path, f"a name longer than {_LONGEST_FILE_NAME} bytes, which no runner holds"))
                continue
            node = self.trie
            for k in range(0, len(tokens), 2):
                self.longest_piece = max(self.longest_piece, len(tokens[k]))
                entry = node.setdefault(tokens[k], ([], {}))
                if k + 1 == len(tokens):
                    entry[0].append(path)
                else:
                    node = entry[1].setdefault(tokens[k + 1], {})
        self.base_names = {path.rsplit("/", 1)[-1].lower() for path in files}
        self._runnable: dict[str, bool] = {}
        self.children: dict[str, set] = {}
        for path in files:
            self.lower.setdefault(path.lower(), []).append(path)
            parts = path.split("/")
            for k in range(len(parts)):
                folder = "/".join(parts[:k])
                self.children.setdefault(folder, set()).add(parts[k])
                if k:
                    self.dirs.add(folder)
        for path, why in unread:
            self.refuse(path, why)
        for same in self.lower.values():
            if len(same) > 1:
                for path in same:
                    self.refuse(path, "two paths are equal but for case, and a Windows or macOS runner holds one")

    # -- bookkeeping ------------------------------------------------------------------------------

    def refuse(self, path: str, why: str) -> None:
        if path == self._at_label:
            why = self._at + why                 # where in the text being read: its step and its line
        if (path, why) not in self._refused:
            self._refused.add((path, why))
            self.out.refused.append((path, why))

    def join(self, path: str, via: str) -> bool:
        """Add a file to the closure; False when it is a link or a submodule, which is not read."""
        old = self.out.files.get(path)
        self.out.files[path] = via if old is None else min(old, via)
        if via != ROOT:
            self._edges.setdefault(via, set()).add(path)
        if self.files[path].mode in (_LINK, _SUBMODULE):
            self.refuse(path, "a link or a submodule, so the job would run what it points to")
            return False
        return True

    def text_of(self, path: str) -> str | None:
        try:
            return bytes_of(self.files, path).decode("utf-8")
        except UnicodeDecodeError:
            self.refuse(path, "not UTF-8")
            return None

    def read_as_utf_8(self, path: str) -> bool:
        """Python reads a file by its coding line, which a parse of the text does not see."""
        try:
            name = tokenize.detect_encoding(io.BytesIO(bytes_of(self.files, path)).readline)[0]
            if codecs.lookup(name).name == "utf-8":          # utf8 and UTF_8 too; a byte order mark is utf-8-sig
                return True
        except (SyntaxError, LookupError):
            pass
        self.refuse(path, "a coding line other than UTF-8, so Python reads what the walk does not")
        return False

    def kind(self, path: str) -> str:
        """By the extension; a `#!` line decides only for a file with no script extension. The system
        runs what a `#!` line names, so it must name one interpreter in a system folder, with no
        argument, and of the extension's kind when there is one; else the file is refused."""
        data = bytes_of(self.files, path)
        by_extension = "python" if path.endswith(".py") else "shell" if path.endswith(_SHELL_EXT) else None
        if not data.startswith(b"#!"):
            return by_extension or "other"
        found = _HASH_BANG.match(data.split(b"\n", 1)[0].removesuffix(b"\r"))
        name = _name(found.group(1).decode("ascii")) if found else "env"
        named = "python" if name in _PYTHONS else "shell" if name in _SH_SHELLS else "other"
        agrees = {".py": name in _PYTHONS, ".sh": name in _SH_SHELLS, ".bash": name in _SH_SHELLS,
                  ".zsh": name in _SH_SHELLS, ".ps1": name in _PS_SHELLS, ".psm1": name in _PS_SHELLS}
        extension = posixpath.splitext(path)[1]
        if name == "env" or (by_extension and not agrees.get(extension, False)):
            self.refuse(path, "#!: a line that does not name one interpreter of this file's kind under /bin/, "
                              "/usr/bin/ or /usr/local/bin/ with no argument")
            return "refused"
        return by_extension or named

    # -- the walk ---------------------------------------------------------------------------------

    def run(self, roots: dict) -> Closure:
        for path in sorted(roots):
            if path not in self.files:
                continue
            if not self.join(path, ROOT):
                continue
            if path in self.workflows:
                self._queue.append(("workflow", path, None))
                continue
            kind = self.kind(path)
            if kind == "python":
                self._queue.append(("python", path, ("",)))
            elif kind == "shell":
                self._shell_folder.setdefault(path, "")
                self._queue.append(("shell", path, ""))
            elif path.startswith(".github/workflows/"):
                self.refuse(path, "a set one workflow the subset cannot read")
        while self._queue:
            task = self._queue.pop(0)
            if task in self._seen:
                continue
            self._seen.add(task)
            what, path, ctx = task
            try:
                if what == "workflow":
                    self.workflow(path, self.workflows[path])
                elif what == "python":
                    text = self.text_of(path)
                    if text is not None and self.read_as_utf_8(path):
                        self.python(path, text, ctx, path)
                elif what == "shell":
                    self.reach_shell(path, ctx)
            except NotFetched:
                raise                         # a file not fetched fails the reading, never a refusal
            except Exception as exc:          # an input of a shape no rule expects is refused, never raised
                self.refuse(path, f"cannot be read by any rule: {exc.__class__.__name__}")
        self.out.edges = {k: sorted(v) for k, v in self._edges.items()}
        return self.out

    def reach(self, path: str, via: str, folder: str) -> bool:
        """A file a script word names: read it by its kind; True when it runs Python."""
        if not self.join(path, via):
            return False
        kind = self.kind(path)
        if kind == "python":
            entry = posixpath.dirname(path)
            self._queue.append(("python", path, (entry, "") if entry else ("",)))
            return True
        if kind == "shell":
            held = self._shell_folder.setdefault(path, folder)
            if held != folder:
                self.refuse(path, "reached from two working folders")
                return False
            return self.reach_shell(path, folder)
        if kind == "other":                     # a refused #! line is refused once, for itself
            self.refuse(path, "not followed: its imports are not read")
        return False

    def reach_shell(self, path: str, folder: str) -> bool:
        """Read a shell file once, now; True when it runs Python, so the step that reached it does."""
        if path in self._shell_named:
            return self._shell_named[path]
        self._shell_named[path] = True           # a file that reaches itself stops here, counted as running Python
        text = self.text_of(path)
        if text is not None:
            self._shell_named[path] = self.text(path, text, folder, dialect=_file_dialect(path))
        return self._shell_named[path]

    # -- the workflow rule ------------------------------------------------------------------------

    def env(self, path: str, env, at: str = "") -> None:
        if isinstance(env, dict):
            for key in env:
                if str(key) not in self.allow.env:
                    self.refuse(path, f"{at}env {key}: a name script_env does not name, dynamic")
        elif env is not None:
            self.refuse(path, f"{at}env: not a list of names, dynamic")

    def folder(self, path: str, value, at: str = "") -> str | None:
        if value is None:
            return ""
        value = str(value)
        if "${{" in value:
            self.refuse(path, f"{at}working-directory {value}: a working folder that holds an expression")
            return None
        value = value.replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        value = posixpath.normpath(value) if value else ""
        return "" if value == "." else value

    def mapping(self, path: str, value, what: str) -> dict | None:
        if value is None:
            return {}
        if isinstance(value, dict):
            return value
        self.refuse(path, f"{what}: an unexpected shape")
        return None

    def run_defaults(self, path: str, holder: dict, what: str) -> dict | None:
        defaults = self.mapping(path, holder.get("defaults"), f"{what}defaults")
        return None if defaults is None else self.mapping(path, defaults.get("run"), f"{what}defaults.run")

    def shell(self, path: str, value, what: str) -> str | None:
        """The shell a `shell` value names, or None, refused, when it is no value the rule reads."""
        if isinstance(value, str) and value in _SHELL_VALUES:
            return _SHELL_VALUES[value]
        self.refuse(path, f"{what}shell {value!r}: not a shell value the script rule reads")
        return None

    def workflow(self, path: str, doc) -> None:
        if not isinstance(doc, dict):
            return
        self.env(path, doc.get("env"))
        top = self.run_defaults(path, doc, "")
        if top is None:
            return
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            self.refuse(path, "jobs: an unexpected shape")
            return
        if "shell" in top:
            self.shell(path, top["shell"], "defaults.run.")
        for jid, job in jobs.items():
            if not isinstance(job, dict):
                self.refuse(path, f"job {jid}: an unexpected shape")
                continue
            uses = job.get("uses")
            if isinstance(uses, str) and uses.startswith("./"):
                self.refuse(path, f"job {jid}: a local reusable workflow, refused until a set one file needs one")
                continue
            self.env(path, job.get("env"), f"job {jid}: ")
            mine = self.run_defaults(path, job, f"job {jid}: ")
            steps = job.get("steps") or []
            if mine is None or not isinstance(steps, list):
                if isinstance(mine, dict):
                    self.refuse(path, f"job {jid}: steps: an unexpected shape")
                continue
            if "shell" in mine:
                self.shell(path, mine["shell"], f"job {jid}: defaults.run.")
            job_folder = mine.get("working-directory", top.get("working-directory"))
            job_shell = mine.get("shell", top.get("shell"))
            runs_on = job.get("runs-on")
            runner_shell = (None if not isinstance(runs_on, str) or "${{" in runs_on
                            else "pwsh" if runs_on.startswith("windows-")
                            else "sh" if runs_on.startswith(("ubuntu-", "macos-")) else None)
            ready, checkouts = False, 0
            for number, s in enumerate(steps, start=1):
                at = f"job {jid}: step {number}: "
                if not isinstance(s, dict):
                    self.refuse(path, f"{at}a step of an unexpected shape")
                    continue
                self.env(path, s.get("env"), at)
                uses = s.get("uses")
                given = s.get("with") if isinstance(s.get("with"), dict) else {}
                action = fold(uses.split("@")[0]).rstrip("/") if isinstance(uses, str) else None
                if action == "actions/checkout":
                    checkouts += 1
                    overlay = _overlay(given, checkouts)
                    if overlay is not None:
                        self.refuse(path, f"{at}{overlay}")
                if isinstance(uses, str):
                    if uses.startswith("./"):
                        self.refuse(path, f"{at}a local action, refused until a set one file needs one")
                    elif action == "actions/setup-python":
                        version = with_key(given, "python-version")
                        ready = version is not None and given[version] == self.pin      # the last one decides
                    elif action == "actions/github-script" and with_key(given, "script") is not None:
                        self.refuse(path, f"{at}with.script: JavaScript that no rule parses")
                folder = self.folder(path, s.get("working-directory", job_folder), at)
                if folder is None:
                    continue
                if "shell" in s:
                    dialect = self.shell(path, s["shell"], at)
                elif job_shell is not None:
                    dialect = _SHELL_VALUES.get(job_shell) if isinstance(job_shell, str) else None
                else:
                    dialect = runner_shell
                if not isinstance(s.get("run"), str):
                    continue
                if dialect is None:
                    if "shell" not in s and job_shell is None:
                        self.refuse(path, f"{at}a run step with no shell on a runner whose shell is not known")
                    continue
                if self.text(path, s["run"], folder, dialect=dialect, where=at) and not ready:
                    self.refuse(path, f"{at}runs Python without actions/setup-python at {self.pin} before it")

    # -- the script rule --------------------------------------------------------------------------

    def text(self, label: str, text: str, folder: str, process: bool = False, dialect: str | None = "sh",
             where: str = "") -> bool:
        """Read executable text by the grammar of the script rule, `dialect` its shell or None when it
        is not known; each line that does not fit is refused. `where`: the job and the step whose
        text it is, which each refusal of it names before its line. True when it names a Python
        interpreter or reaches a file that runs Python."""
        named, outer = False, (self._at, self._at_label)
        try:
            for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), start=1):
                self._at, self._at_label = f"{where}line {number}: ", label
                try:
                    named |= self.line(label, line, folder, process, dialect)
                except _Unfit as exc:
                    self.refuse(label, f"{exc}: unresolved")
        finally:
            self._at, self._at_label = outer
        return named

    def line(self, label: str, line: str, folder: str, process: bool, dialect: str | None) -> bool:
        if "\r" in line:
            raise _Unfit("a carriage return with no line feed after it")
        odd = next((c for c in line if c.isspace() and c not in " \t"), None)
        if odd is not None:
            raise _Unfit(f"{odd!r}: white space other than a space or a tab")
        body = line.strip(" \t")
        if not body:
            return False
        if (dialect in ("sh", "pwsh") and body.startswith("#")) or (
                dialect == "cmd" and (body.startswith("::") or body.split()[0].lower() == "rem")):
            if "${{" in body and label in self.workflows:
                raise _Unfit("${{ in a comment, which GitHub fills in before the shell reads the line")
            return False
        if body[-1] in "\\`^":
            raise _Unfit(f"{body[-1]}: a line that would continue onto the next")
        named = False
        for command in _commands(_tokens(line, dialect, self.allow)):
            named |= self.command(label, command, folder, process, dialect)
        return named

    def command(self, label: str, tokens: list, folder: str, process: bool, dialect: str | None) -> bool:
        """One command: its `NAME=value` words, its command word and its words, then its redirections."""
        words, redirects = [], []
        for token in tokens:
            if token[0] == "word":
                if redirects:
                    raise _Unfit(f"{token[1].text}: a word after a redirection")
                words.append(token[1])
            else:
                redirects.append(token)
        for _, op, target in redirects:
            if target is not None and self.reaches(target.text, folder):
                raise _Unfit(f"{op} {target.text}: a redirection into a file of the tree")
        items = [s for w in words for s in (w.text, *w.pieces)]
        runner = _runner([r for s in items for r in _readings(s)])
        if runner:
            self.refuse(label, f"{runner}: runs repository files")
            return False
        # The words, and apart from them the pieces of each quoted word that holds more than itself.
        for group in ([w.text for w in words], *(w.pieces for w in words if w.pieces not in ([], [w.text]))):
            for k, s in enumerate(group):
                if any(_runner_name(r) == "npm" for r in _readings(s)) and not (
                        k + 1 < len(group) and group[k + 1] in _NPM_INSTALLS):
                    raise _Unfit(f"{s}: npm with no install right after it, which may run the package's scripts")
        targets = [t.text for _, _, t in redirects if t is not None]
        fold = (lambda s: s) if dialect == "sh" else str.upper     # the case each shell reads names in
        changed = next((s for s in items + targets if s.lower() in _FOLDER or any(n in fold(s) for n in _JOB_ENV)
                        or fold(_env_name(s)) == "PATH"), None)
        if changed is not None:
            self.refuse(label, f"{changed}: changes the folder or the job's environment")
            return False
        k = 0
        if dialect == "sh":
            while k < len(words) and words[k].text in _SH_KEYWORDS and not words[k].built:
                k += 1
        while k < len(words) and words[k].name is not None:
            name = words[k].name
            if fold(name) == "PATH":
                self.refuse(label, f"{name}: changes the folder or the job's environment")
                return False
            if name not in self.allow.env:
                raise _Unfit(f"{name}=: a name script_env does not name")
            value = words[k]
            self.data(label, [_Word(value.text[len(name) + 1:], value.built, value.data_only, value.pieces)],
                      folder, dialect)
            k += 1
        rest = words[k:]
        if dialect == "sh":
            if rest and rest[0].text == "for":
                if len(rest) < 3 or not _NAME.match(rest[1].text) or rest[2].text != "in":
                    raise _Unfit("for: not for NAME in")
                if rest[1].text not in self.allow.env:
                    raise _Unfit(f"for {rest[1].text}: a name script_env does not name")
                self.data(label, rest[3:], folder, dialect)
                return False
        if not rest:
            return False
        first, args = rest[0], rest[1:]
        word = first.text.lstrip("@") if dialect == "cmd" else first.text
        if first.built or first.data_only or not word:
            raise _Unfit(f"{first.text}: a command word built at run time")
        lookups = () if dialect == "sh" else _CMD_EXT if dialect == "cmd" else _LOOKUP_EXT
        if dialect is None and _bare(word) and {word.lower() + e for e in ("", *_PATHEXT)} & self.base_names:
            raise _Unfit(f"{word}: a file a folder of the tree holds, which Windows runs from the process's folder")
        if not _bare(word) or self.matches(word, folder, lookups):
            return self.script_command(label, word, args, folder, process, dialect, lookups)
        name = _name(word)
        if name in _PYTHONS:
            return self.python_command(label, word, args, folder, process, dialect)
        if name in _SH_SHELLS | _PS_SHELLS:
            return self.shell_command(label, word, args, folder, process, dialect)
        if (dialect == "cmd" and word.lower() == "call") or (dialect == "sh" and word in ("source", ".")):
            return self.sourced(label, word, args, folder, process, dialect)
        if name == CLAUDE[0]:
            raise _Unfit(f"{word}: not the review's own list")
        tools = self.allow.tools if dialect in ("sh", None) else {t.lower() for t in self.allow.tools}
        if name in _INTERPRETER_WORDS or (word if dialect in ("sh", None) else word.lower()) not in tools:
            raise _Unfit(f"{word}: not a tool script_tools names")
        self.data(label, args, folder, dialect)
        return False

    def data(self, label: str, words: list, folder: str, dialect: str | None) -> None:
        """What a tool could run is not data: each data word, and each piece of a quoted part."""
        items = [s for w in words for s in (w.text, *w.pieces)]
        for k, s in enumerate(items):
            if not s:
                continue
            names = _readings(s)
            if any(_name(r) in _INTERPRETER_WORDS for r in names):
                raise _Unfit(f"{s}: an interpreter as data, which a tool could run")
            if any(r.lower() in _RUNS_TEXT for r in names):
                raise _Unfit(f"{s}: runs text, as data")
            if any(_name(r) == CLAUDE[0] for r in names):
                raise _Unfit(f"{s}: the review's tool as data, which a tool could run")
            if any(r in ("source", ".") for r in _readings(s, forms=False)):
                # The file sourced may follow as the next word, or as a later value of this one.
                if k + 1 < len(items) and self.reaches(items[k + 1], folder):
                    raise _Unfit(f"{s} {items[k + 1]}: sources a file of the tree, as data")
                if s not in ("source", ".") and self.reaches(s, folder):
                    raise _Unfit(f"{s}: sources a file of the tree, as data")
            if any(self.runnable_file(path) for path in self.reaches(s, folder, _LOOKUP_EXT)):
                raise _Unfit(f"{s}: names a script of the tree, as data")

    def reaches(self, word: str, folder: str, extensions: tuple = ()) -> list:
        """The files of the tree a word reaches, as written or with each extension added. The word is read as
        `_pieces` reads it. Any run of its pieces that is a tree path reaches that file, whatever folder it
        starts from, and so does any run read from the working folder that starts a value, a value being
        what the word holds between `=`, `,`, `:`, `@` and `+`. A value that starts with one `-` or `/` and
        letters or digits, or follows a `+`, is also read without the sign and each count of them, as an
        option with its value joined. Case is ignored, a tree path is read as a word is, and a piece that
        holds a variable equals only a piece written the same. A piece of two dots or more does not fit:
        what `..` names once a tool splits the word is more than the rule can know."""
        text = word.replace("\\", "/")
        if _DOTS.search(text):
            raise _Unfit(f"{word}: a piece of dots only, which the rule does not resolve")
        tokens, raw = _written(text.lower())
        starts = [0] + [k + 1 for k in range(1, len(tokens), 2) if tokens[k] != "/"]
        found = []
        for i in range(0, len(tokens), 2):
            found += self._walk(tokens, i, extensions)
        for at in starts:
            if folder:
                found += self._from(folder, tokens, at, extensions)
            found += self._options(tokens, raw, at, folder, extensions, word)
        return list(dict.fromkeys(found))

    def _options(self, tokens: list, raw: list, at: int, folder: str, extensions: tuple, word: str) -> list:
        """The value whose first piece is at place `at` of the tokens, read as an option with its value joined:
        after its own `-`, after the `+` before it, or after a leading `/`. Each form is its first piece without
        the sign and a count of the letters and digits, and walks on into the word's next pieces; only the
        counts that leave a first piece no longer than the longest piece of the tree are read. A value that
        leaves two dots or more as written, once the sign and its letters and digits are taken off, as
        `-e../x.sh` does, does not fit: the form would read as dots a piece loses what the tool reads as a
        parent folder."""
        signed = []                 # each place where a sign's letters start, the piece they start, as written
        if tokens[at][:1] == "-":
            signed.append((at, tokens[at][1:], raw[at][1:]))
        if at and tokens[at - 1] == "+":
            signed.append((at, tokens[at], raw[at]))
        if tokens[at] == "" and at + 2 < len(tokens) and tokens[at + 1] == "/":
            signed.append((at + 2, tokens[at + 2], raw[at + 2]))
        found = []
        for place, first, written in signed:
            left = written[re.match(r"[a-z0-9]*", written).end():]
            if len(left) >= 2 and left.strip(".") == "":
                raise _Unfit(f"{word}: dots left once an option's sign and letters are taken off, which the rule does not resolve")
            letters = re.match(r"[a-z0-9]*", first).end()
            after = tokens[place + 1:place + 1 + 2 * _MOST_PIECES]
            for count in range(max(0, len(first) - self.longest_piece), letters + 1 if letters else 0):
                ahead = [first[count:]] + after
                found += self._walk(ahead, 0, extensions)
                if folder:
                    found += self._from(folder, ahead, 0, extensions)
        return found

    def _walk(self, tokens: list, i: int, extensions: tuple, node: dict | None = None, whole: bool = False) -> list:
        """Each tree path that a run of the tokens' pieces from place i is: the trie is followed piece by
        piece from `node`, its root by default, and an extension is tried on the last piece of each run.
        With `whole`, a run counts only where a value ends, at the end or before a character other than `/`."""
        found, node = [], self.trie if node is None else node
        for k in range(i, len(tokens), 2):
            # A value ends at the end, before a character other than `/`, or before a `/` that ends it.
            ends = (not whole or k + 1 == len(tokens) or tokens[k + 1] != "/"
                    or (tokens[k + 2] == "" and (k + 3 == len(tokens) or tokens[k + 3] != "/")))
            if ends:
                for e in extensions:
                    found += node.get(tokens[k] + e, ((),))[0]
            entry = node.get(tokens[k])
            if entry is None:
                break
            if ends:
                found += entry[0]
            if k + 1 == len(tokens):
                break
            node = entry[1].get(tokens[k + 1])
            if node is None:
                break
        return found

    def _from(self, folder: str, tokens: list, i: int, extensions: tuple) -> list:
        """Each tree path that a run of pieces from place i names from the working folder: the trie is followed
        through the folder's pieces and then on through the word's, and a path counts only where a value
        ends. An absolute word is read from the folder too, as the closure always read it."""
        names = _segments(folder.lower().split("/"))
        while i + 1 < len(tokens) and tokens[i] == "" and tokens[i + 1] == "/":
            i += 2
        node = self._inside("/".join(names))
        return [] if node is None else self._walk(tokens, i, extensions, node, whole=True)

    def _inside(self, folder: str) -> dict | None:
        """The node of the trie a folder leads to, its pieces followed and then a `/`; None when no tree path
        lies under it. Kept per folder, since every value of every word read from it starts there."""
        if folder not in self._folders:
            node = self.trie
            if folder:
                inside = _pieces(folder)
                for k in range(0, len(inside), 2):
                    entry = node.get(inside[k])
                    link = inside[k + 1] if k + 1 < len(inside) else "/"
                    node = entry[1].get(link) if entry is not None else None
                    if node is None:
                        break
            self._folders[folder] = node
        return self._folders[folder]

    def runnable_file(self, path: str) -> bool:
        """Whether a step could run a file of the tree: a script extension, an executable mode, a link
        or a submodule, whose target the rule does not follow, or a `#!` first line. Read once, and
        only for a file a word reaches, so no other file is read."""
        if path not in self._runnable:
            f = self.files[path]
            self._runnable[path] = (path.lower().endswith(RUNNABLE) or f.mode in (EXECUTABLE, _LINK, _SUBMODULE)
                                    or bytes_of(self.files, path).startswith(b"#!"))
        return self._runnable[path]

    def lookup(self, word: str, folder: str):
        w = word.replace("\\", "/")
        # Windows drops every trailing dot and space of a name, for a program an sh step runs there too.
        w = "/".join(s if s in (".", "..") else s.rstrip(". ") for s in w.split("/"))
        while w.startswith("./"):
            w = w[2:]
        if not w or re.match(r"[A-Za-z]:", w) or "$" in w:
            return None
        path = posixpath.normpath(posixpath.join(folder, w)) if folder else posixpath.normpath(w)
        if path in self.files:
            return ("file", path)
        same = self.lower.get(path.lower())
        return ("case", same[0]) if same else None

    def matches(self, word: str, folder: str, extensions: tuple) -> list:
        """Each file a script word names: as written, and with the extensions a shell adds."""
        found = [self.lookup(word, folder)] + [self.lookup(word + e, folder) for e in extensions]
        out = []
        for f in found:
            if f and f not in out:
                out.append(f)
        return out

    def scripts(self, label: str, word: str, folder: str, process: bool, extensions: tuple, fits) -> bool:
        """Each file a script word names, joined and read; `fits(path, kind)` says whether a script of
        that kind may stand here. True when one runs Python."""
        found = self.matches(word, folder, extensions)
        if not found:
            raise _Unfit(f"{word}: names no file of the tree")
        named, misfit = False, None
        for kind, path in found:
            if kind == "case":
                self.refuse(label, f"{word}: differs in case from {path}")
            elif process:
                self.refuse(label, f"{path}: runs a repository file")
            else:
                file_kind = self.kind(path)
                if file_kind in ("python", "shell") and not fits(path, file_kind):
                    misfit = path
                named |= self.reach(path, label, folder)
        if misfit is not None:
            raise _Unfit(f"{misfit}: a script of another kind than this place allows")
        return named

    def script_command(self, label: str, word: str, args: list, folder: str, process: bool, dialect: str | None,
                       extensions: tuple) -> bool:
        def fits(path: str, kind: str) -> bool:
            if dialect == "sh":
                # The shell reads a file with no #! line as its own text.
                return (kind == "python" and bytes_of(self.files, path).startswith(b"#!")) or (
                    kind == "shell" and _file_dialect(path) == "sh")
            if dialect == "cmd":
                return path.endswith((".bat", ".cmd"))
            return dialect == "pwsh" and path.endswith((".ps1", ".bat", ".cmd"))
        named = self.scripts(label, word, folder, process, extensions, fits)
        self.data(label, args, folder, dialect)
        return named

    def python_command(self, label: str, word: str, args: list, folder: str, process: bool,
                       dialect: str | None) -> bool:
        m = 0
        while m < len(args) and not args[m].built and args[m].text in _PYTHON_FLAGS:
            m += 1
        if m == len(args):
            raise _Unfit(f"{word}: reads standard input")
        arg = args[m]
        if arg.text == "-m" and not arg.built:
            if m + 1 == len(args):
                raise _Unfit("-m with no module")
            module = args[m + 1]
            if module.built or module.data_only:
                raise _Unfit(f"{module.text}: a module built at run time")
            self.module(label, module.text, folder, process)
            self.data(label, args[m + 2:], folder, dialect)
            return True
        if arg.text.startswith("-"):
            raise _Unfit(f"{arg.text}: a flag of Python the rule does not read")
        if arg.built or arg.data_only:
            raise _Unfit(f"{arg.text}: a script built at run time")
        self.scripts(label, arg.text, folder, process, () if dialect == "sh" else _LOOKUP_EXT,
                     lambda path, kind: kind == "python")
        self.data(label, args[m + 1:], folder, dialect)
        return True

    def shell_command(self, label: str, word: str, args: list, folder: str, process: bool,
                      dialect: str | None) -> bool:
        powershell = _name(word) in _PS_SHELLS
        m = 0
        while m < len(args):
            text = args[m].text
            low = text.lower()
            if args[m].built:
                break
            if powershell and low in _PS_FLAGS:
                m += 1
            elif (powershell and low == "-executionpolicy") or (not powershell and text == "-o"):
                if m + 1 == len(args):
                    raise _Unfit(f"{text} with no value")
                m += 2
            elif powershell and low == "-file":
                m += 1
                break
            elif not powershell and text in _SH_FLAGS:
                m += 1
            elif text.startswith("-"):
                raise _Unfit(f"{text}: a flag of {word} the rule does not read")
            else:
                break
        if m == len(args):
            raise _Unfit(f"{word}: reads standard input")
        script = args[m]
        if script.built or script.data_only:
            raise _Unfit(f"{script.text}: a script built at run time")
        if powershell:
            named = self.scripts(label, script.text, folder, process, _LOOKUP_EXT,
                                 lambda path, kind: path.endswith(".ps1"))
        else:
            named = self.scripts(label, script.text, folder, process, () if dialect == "sh" else _LOOKUP_EXT,
                                 lambda path, kind: kind == "shell" and _file_dialect(path) == "sh")
        self.data(label, args[m + 1:], folder, dialect)
        return named

    def sourced(self, label: str, word: str, args: list, folder: str, process: bool, dialect: str | None) -> bool:
        """`call` in cmd text and `source` or `.` in sh text, each followed by a script of that shell."""
        if not args:
            raise _Unfit(f"{word} with no script")
        script = args[0]
        if script.built or script.data_only:
            raise _Unfit(f"{script.text}: a script built at run time")
        if dialect == "cmd":
            named = self.scripts(label, script.text, folder, process, _LOOKUP_EXT,
                                 lambda path, kind: path.endswith((".bat", ".cmd")))
        else:
            named = self.scripts(label, script.text, folder, process, (),
                                 lambda path, kind: kind == "shell" and _file_dialect(path) == "sh")
        self.data(label, args[1:], folder, dialect)
        return named

    def module(self, label: str, name: str, folder: str, process: bool) -> None:
        if name.split(".")[0] in _RUNNER_MODULES:
            self.refuse(label, f"-m {name}: runs repository files")
            return
        places = (folder, "") if folder else ("",)
        if not any(self.candidates(p, name.split(".")[0]) for p in places):
            if name not in self.allow.modules:
                raise _Unfit(f"-m {name}: a module no place of the tree holds and script_modules does not name")
            self.shadows(places)                    # it runs from a folder whose files may stand in for its imports
            return                                  # a tool the owner allows
        if process:
            self.refuse(label, f"-m {name}: runs a repository file")
            return
        found = self.resolve(label, name, places)
        if found and found[0] == "package":
            main = found[1] + "/__main__.py"
            if main in self.files:
                if self.candidates(found[1], "__main__") != [main]:
                    self.refuse(label, f"-m {name}: ambiguous, more than one __main__")
                elif self.join(main, label):
                    self._queue.append(("python", main, places))
            else:
                self.refuse(label, f"-m {name}: a package with no __main__.py")

    # -- the Python rule --------------------------------------------------------------------------

    def candidates(self, place: str, stem: str) -> list:
        out = []
        for child in self.children.get(place, ()):
            full = f"{place}/{child}" if place else child
            if child == stem and full in self.dirs:
                out.append(full)
            elif child.startswith(stem + ".") and child.endswith(_LOADABLE) and full in self.files:
                out.append(full)
        return sorted(out)

    def shadows(self, places: tuple) -> None:
        for place in places:
            if place in self._shadowed:
                continue
            self._shadowed.add(place)
            for child in sorted(self.children.get(place, ())):
                stem = child.split(".", 1)[0]
                if stem and stem in _SHADOWS:
                    full = f"{place}/{child}" if place else child
                    self.refuse(full, "shadows the standard library on a set one job's import path")

    def step(self, label: str, name: str, cand: str, more: bool):
        """One candidate of a dotted name: a package folder or a module file."""
        if cand in self.dirs:
            init = cand + "/__init__.py"
            if init not in self.files:
                self.refuse(label, f"{name}: a namespace package, refused")
                return None
            if self.candidates(cand, "__init__") != [init]:
                self.refuse(label, f"{name}: ambiguous, more than one __init__")
                return None
            if self.join(init, label):
                self._queue.append(("python", init, self._places))
            return ("package", cand)
        if cand.endswith(".py"):
            if self.join(cand, label):
                self._queue.append(("python", cand, self._places))
            if more:
                self.refuse(label, f"{name}: unresolved, a module is not a package")
                return None
            return ("module", cand)
        self.refuse(label, f"{name}: not source")
        return None

    def resolve(self, label: str, name: str, places: tuple):
        self._places = places
        parts = name.split(".")
        hits = [(p, c) for p in places for c in [self.candidates(p, parts[0])] if c]
        if not hits:
            if parts[0] not in sys.stdlib_module_names:
                self.refuse(label, f"{name}: outside the tree, and set one code imports nothing installed")
            return None
        if len(hits) > 1 or len(hits[0][1]) > 1:
            self.refuse(label, f"{name}: ambiguous, more than one candidate")
            return None
        found = self.step(label, name, hits[0][1][0], len(parts) > 1)
        for n, part in enumerate(parts[1:], start=2):
            if found is None or found[0] != "package":
                return None
            cands = self.candidates(found[1], part)
            if not cands:
                self.refuse(label, f"{name}: unresolved in the tree")
                return None
            if len(cands) > 1:
                self.refuse(label, f"{name}: ambiguous, more than one candidate")
                return None
            found = self.step(label, name, cands[0], n < len(parts))
        return found

    def names(self, label: str, found, names) -> None:
        if not found or found[0] != "package":
            return
        for alias in names:
            if alias.name == "*":
                continue
            cands = self.candidates(found[1], alias.name)
            if len(cands) > 1:
                self.refuse(label, f"{alias.name}: ambiguous, more than one candidate")
            elif cands:
                self.step(label, alias.name, cands[0], False)

    def relative(self, label: str, path: str | None, level: int):
        if path is None:
            self.refuse(label, "a relative import outside a package")
            return None
        folder = posixpath.dirname(path)
        for _ in range(level - 1):
            if not folder:
                folder = None
                break
            folder = posixpath.dirname(folder)
        if folder is None or f"{folder}/__init__.py" not in self.files:
            self.refuse(label, "a relative import beyond the top package")
            return None
        return ("package", folder)

    def python(self, label: str, text: str, places: tuple, path: str | None) -> None:
        try:
            self.parsed(label, text, places, path)
        except (RecursionError, MemoryError):
            self.refuse(label, "nested too deep to read")

    def parsed(self, label: str, text: str, places: tuple, path: str | None) -> None:
        try:
            module = ast.parse(text)
        except (SyntaxError, ValueError) as exc:
            self.refuse(label, f"does not parse: {exc.__class__.__name__}")
            return
        self.shadows(places)
        parent = {child: node for node in ast.walk(module) for child in ast.iter_child_nodes(node)}
        aliases: dict[str, str] = {}
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                for a in node.names:
                    aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for a in node.names:
                    aliases[a.asname or a.name] = f"{node.module}.{a.name}"
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.split(".")[0] in _DYNAMIC_MODULES:
                        self.refuse(label, f"import {a.name}: dynamic")
                    else:
                        self.resolve(label, a.name, places)
            elif isinstance(node, ast.ImportFrom):
                if any(a.name == "*" for a in node.names):
                    self.refuse(label, f"from {'.' * node.level}{node.module or ''} import *: dynamic")
                if node.level:
                    found = self.relative(label, path, node.level)
                    self._places = places
                    if found and node.module:
                        for part in node.module.split("."):
                            cands = self.candidates(found[1], part) if found and found[0] == "package" else []
                            if len(cands) != 1:
                                self.refuse(label, f"from {'.' * node.level}{node.module}: unresolved")
                                found = None
                                break
                            found = self.step(label, node.module, cands[0], False)
                    self.names(label, found, node.names)
                elif node.module.split(".")[0] in _DYNAMIC_MODULES:
                    self.refuse(label, f"from {node.module}: dynamic")
                else:
                    found = self.resolve(label, node.module, places)
                    self._places = places
                    self.names(label, found, node.names)
            elif isinstance(node, ast.Call):
                self.call(label, node, aliases, places)
            elif isinstance(node, (ast.Name, ast.Attribute)) and _qualify(node, aliases) in _ENVIRON:
                self.environ(label, node, parent, aliases)
            elif isinstance(node, (ast.Name, ast.Attribute)) and "__path__" in (getattr(node, "id", None), getattr(node, "attr", None)):
                self.refuse(label, "__path__: another import path, dynamic")
            elif isinstance(node, (ast.Name, ast.Attribute)) and not isinstance(parent.get(node), ast.Attribute) \
                    and _REACHED & {part.lstrip("_") for part in (_qualify(node, aliases) or "").split(".")[1:]}:
                self.refuse(label, f"{_qualify(node, aliases)}: a module reached through another name, unresolved")
            elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
                for t in targets:
                    base = t.value if isinstance(t, ast.Subscript) else t
                    if _qualify(base, aliases) in _IMPORT_PATHS:
                        self.refuse(label, f"a write to {_qualify(base, aliases)}: dynamic")

    def call(self, label: str, node: ast.Call, aliases: dict, places: tuple) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in _DYNAMIC_CALLS:
            self.refuse(label, f"{node.func.id}(): dynamic")
            return
        qual = _qualify(node.func, aliases)
        if qual is None:
            return
        if ".".join(qual.split(".")[:2]) in _IMPORT_PATHS and qual.count(".") >= 2:
            self.refuse(label, f"{qual}(): a write to {'.'.join(qual.split('.')[:2])}, dynamic")
        elif qual in _CHDIR:
            self.refuse(label, f"{qual}(): a change of folder, unresolved")
        elif qual in ("os.putenv", "os.unsetenv"):
            self.refuse(label, f"line {node.lineno}: {qual}(): changes the environment a later process inherits")
        elif qual in _PROCESS:
            self.process(label, node, qual, aliases)

    def process(self, label: str, node: ast.Call, qual: str, aliases: dict) -> None:
        """A call that starts a process, its refusals named by the line of the call."""
        outer = (self._at, self._at_label)
        self._at, self._at_label = f"line {getattr(node, 'lineno', 0)}: ", label
        try:
            self._process(label, node, qual, aliases)
        finally:
            self._at, self._at_label = outer

    def _process(self, label: str, node: ast.Call, qual: str, aliases: dict) -> None:
        if any(k.arg is None for k in node.keywords):
            self.refuse(label, f"{qual}(**...): arguments no reader sees, unresolved")
            return
        if qual.startswith("subprocess.") and len(node.args) > 1:
            self.refuse(label, f"{qual}(): more than one positional argument, unresolved")
            return
        keywords = {k.arg: k.value for k in node.keywords}
        if qual == "os.startfile":
            if len(node.args) > 3:
                self.refuse(label, f"{qual}(): a working folder by position, unresolved")
                return
            target = node.args[0] if node.args else None
            if (isinstance(target, ast.Constant) and isinstance(target.value, str)
                    and self.lookup(target.value, "")):
                self.refuse(label, f"{qual}(): opens a file of the tree with the program its type names, unresolved")
                return
        for key in ("cwd", "executable"):
            if key in keywords:
                self.refuse(label, f"{qual}({key}=...): unresolved")
                return
        shell = keywords.get("shell")
        shelled = qual in _SHELL_CALLS or (shell is not None and not (isinstance(shell, ast.Constant) and shell.value is False))
        args = list(node.args)
        if qual in _SPAWN:
            args = args[1:]
        posix = qual in ("os.posix_spawn", "os.posix_spawnp")
        form = qual.rsplit(".", 1)[1].removeprefix("exec").removeprefix("spawn")
        given = qual in _EXEC | _SPAWN and "e" in form   # an environment given by position
        env = keywords.get("env")
        if qual in _EXEC | _SPAWN or posix:
            if "v" in form or posix:
                env = args[2] if len(args) > 2 else env
            elif given:
                env = args[-1] if len(args) > 2 else None
        if (env is not None or given or posix) and not self.named_mapping(env, aliases):
            self.refuse(label, f"{qual}(): an environment that is not a literal mapping of names script_env "
                               "names, unresolved")
            return
        if qual in _EXEC | _SPAWN or posix:
            if not args:
                self.refuse(label, f"{qual}(): a program that is not a literal, unresolved")
                return
            if "v" in form or posix:
                listed = args[1] if len(args) > 1 else None
                rest = list(listed.elts)[1:] if isinstance(listed, (ast.List, ast.Tuple)) else [ast.Name(id="_")]
            else:
                rest = args[2:-1] if given else args[2:]   # every argument after the program's own name
            return self.items(label, [args[0], *rest], qual)
        if qual == "asyncio.create_subprocess_exec":
            return self.items(label, args, qual)
        first = args[0] if args else keywords.get("args", keywords.get("cmd"))
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            self.text(label, first.value, "", True, dialect=None, where=self._at + "string ")
        elif isinstance(first, (ast.List, ast.Tuple)) and not shelled:
            self.items(label, list(first.elts), qual)
        else:
            self.refuse(label, f"{qual}(): a program that is not a literal, unresolved")

    def named_mapping(self, node, aliases: dict) -> bool:
        """A literal mapping whose keys `script_env` names; `**os.environ` in it adds no name."""
        if not isinstance(node, ast.Dict):
            return False
        return all(_qualify(v, aliases) in _ENVIRON if k is None else self.named_key(k)
                   for k, v in zip(node.keys, node.values))

    def named_key(self, node) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in self.allow.env

    def environ(self, label: str, node, parent: dict, aliases: dict) -> None:
        """`os.environ` may only be read, and written by a literal key `script_env` names, since a
        process started after it inherits the names."""
        up = parent.get(node)
        call = parent.get(up)
        if isinstance(up, ast.Subscript) and up.value is node:
            if isinstance(up.ctx, ast.Load) or (isinstance(up.ctx, ast.Store) and self.named_key(up.slice)):
                return
        elif isinstance(up, ast.Attribute) and isinstance(call, ast.Call) and call.func is up:
            if up.attr in _ENVIRON_READS:
                return
            if up.attr == "setdefault" and call.args and self.named_key(call.args[0]):
                return
            if (up.attr == "update" and all(k.arg in self.allow.env for k in call.keywords)
                    and all(self.named_mapping(a, {}) and None not in a.keys for a in call.args)):
                return
        elif isinstance(up, ast.Compare) and node in up.comparators and all(isinstance(o, (ast.In, ast.NotIn))
                                                                          for o in up.ops):
            return
        elif isinstance(up, ast.Dict) and any(k is None and v is node for k, v in zip(up.keys, up.values)):
            return
        self.refuse(label, f"line {node.lineno}: {_qualify(node, aliases)}: a use of the environment other than "
                           "a read, which a later process inherits")

    def items(self, label: str, items: list, qual: str) -> None:
        """A process list: its literal items are the words of one command of no known shell, read by the
        grammar, where `cmd` as the command word and a shell's text flag do not fit."""
        if not items or not (isinstance(items[0], ast.Constant) and isinstance(items[0].value, str)):
            self.refuse(label, f"{qual}(): a program that is not a literal, unresolved")
            return
        words = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None for e in items]
        if tuple(words) == CLAUDE and CLAUDE[0] in self.allow.tools:
            return
        if _name(words[0]) in _RUNS_OTHERS and any(w is None for w in words[1:]):
            self.refuse(label, f"{qual}(): an argument that is not a literal after {words[0]}, unresolved")
            return
        try:
            parsed = [_Word("", built=True) if w is None else self.item(w) for w in words]
            self.command(label, [("word", p) for p in parsed], "", True, None)
        except _Unfit as exc:
            self.refuse(label, f"{qual}(): {exc}: unresolved")

    def item(self, text: str) -> _Word:
        """One literal item of a process list as one word; an item with white space as a quoted part."""
        if any(c in text for c in " \t"):
            quote = '"' if '"' not in text else "'" if "'" not in text else None
            if quote is None:
                raise _Unfit(f"{text}: an item with both quotes")
            text = f"{quote}{text}{quote}"
        if not text:
            return _Word("")
        word, end = _word(text, 0, None, self.allow)
        if end != len(text):
            raise _Unfit(f"{text}: an item that is not one word")
        return word


def _overlay(given: dict, number: int) -> str | None:
    """A checkout that puts another commit's files where the walk read this commit's."""
    if number > 1:
        return "a second checkout in one job runs or writes another commit's files"
    if with_key(given, "path") is not None:
        return "with.path: a checkout into a folder of the walked tree"
    repository, ref = with_key(given, "repository"), with_key(given, "ref")
    named = None if repository is None else "".join(str(given[repository]).split())
    this = named in (None, "${{github.repository}}")
    if not this and "${{" in named:
        return "with.repository: an expression other than ${{ github.repository }}, so the walk cannot tell which"
    if this and ref is not None and "".join(str(given[ref]).split()) != "${{github.sha}}":
        return "with.ref: another commit of this repository than the one walked"
    return None


def _qualify(node, aliases: dict) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = _qualify(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    return None


# -- the public functions -------------------------------------------------------------------------

def roots(files: dict, workflows: list, code: list) -> tuple[dict, list]:
    found, refused = {}, []
    for w in workflows:
        if w.set == 1 and w.path in files:
            found[w.path] = ROOT
    for entry in code:
        if not isinstance(entry, str):
            refused.append((repr(entry), "a set_one_code entry that is not a path"))
            continue
        hits = [p for p in files if p.startswith(entry)] if entry.endswith("/") else [entry] * (entry in files)
        if not hits:
            refused.append((entry, "a set_one_code entry that names no file of the tree"))
        for path in hits:
            found[path] = ROOT
    return found, refused


def closure(files: dict, roots_: dict, workflows: dict, python: str, allow: Allow) -> Closure:
    """`allow`: the owner's script constants; `Allow()` allows no tool, module, expression or name."""
    return _Walk(files, workflows, python, allow).run(roots_)


def covered(paths, owners: Owners, errors, login: str, side: str) -> list:
    want = frozenset({"@" + login.lower().lstrip("@")})
    every = sorted(set(paths) | set(PLACES))
    why = f"not the owner's on the {side}"
    if owners.path is None:
        unread = [(owners.place or PLACES[0], f"{reason} on the {side}") for _, reason in owners.refused]
        return unread + [(p, why) for p in every]
    out = []
    for n, reason in owners.refused:
        out.append((owners.path, f"line {n}: {reason}" if n else reason))
    for e in errors or []:
        line = e.get("line") if isinstance(e, dict) else None
        kind = e.get("kind") if isinstance(e, dict) else None
        out.append((owners.path, f"line {line}: {kind or 'a line GitHub reports as an error'}"))
    for line in owners.lines:
        if line.owners != want:
            out.append((owners.path, f"line {line.number}: names {' '.join(sorted(line.owners)) or 'nobody'}, "
                                     f"not the owner alone"))
    for path in every:
        if not any(matches(line.pattern, path) for line in owners.lines):
            out.append((path, why))
    return out


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def lines(found: Closure, refusals: list) -> list:
    out = {f"closure {_json([p, via])}" for p, via in found.files.items()}
    out |= {f"refused {_json([p, why])}" for p, why in [*found.refused, *refusals]}
    return sorted(out)


def _manifest(path: Path, store: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: not a manifest")
    out = {}
    for name, entry in raw.items():
        mode, digest = entry.get("mode"), entry.get("sha256")
        if mode not in _MODES or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"{name}: a manifest entry that cannot be read")
        data = (store / digest).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"{name}: the stored file does not have its hash")
        out[name] = File(mode, data, blob(data))
    return out


def _settings(constants: dict, repo: str) -> tuple:
    """The pinned interpreter, the workflow rules, what the owner allows and the set one code of the
    repository, from the constants; ValueError, KeyError or TypeError when they cannot be read."""
    code = constants.get("set_one_code") or {}
    if not isinstance(code, dict) or not isinstance(code.get(repo, []), list):
        raise ValueError("set_one_code is neither a mapping of repositories nor of lists")
    return constants["python"], Rules.of(constants), Allow.of(constants), code.get(repo, [])


def check(repo: str, head: dict, base: dict, constants: dict, login: str, errors: list | None) -> tuple:
    """What the command prints, as values: the head's closure and every refusal of either side, the
    base's code owners errors among them. Another command reads a side with exactly these rules."""
    pin, rules, allow, code = _settings(constants, repo)
    texts = {p: bytes_of(head, p) for p in head if is_workflow(p)}
    bases = {p: bytes_of(base, p) for p in base if is_workflow(p)}
    workflows = workflow_tree(repo, texts, bases, rules)
    docs = {}
    for w in workflows:
        if w.set == 1:
            try:
                docs[w.path] = load(texts[w.path].decode("utf-8"))
            except (Refused, UnicodeDecodeError, RecursionError, MemoryError):
                pass
    found_roots, refusals = roots(head, workflows, code)
    found = closure(head, found_roots, docs, pin, allow)
    paths = [*found.files, *(w.path for w in workflows if w.set == 1)]
    for side, files, side_errors in (("base", base, errors), ("head", head, None)):
        kept = {}
        for p in PLACES:
            if p in files and files[p].mode in (_LINK, _SUBMODULE):
                refusals.append((p, f"a link or a submodule on the {side}"))
            elif p in files:
                kept[p] = bytes_of(files, p)
        refusals += covered(paths, Owners.read(kept), side_errors, login, side)
    return found, refusals


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m verify.closure")
    for flag in ("--repo", "--manifest", "--store", "--base-manifest", "--constants", "--login", "--base-errors"):
        parser.add_argument(flag, required=True)
    args = parser.parse_args(argv)
    try:
        constants = json.loads(Path(args.constants).read_text(encoding="utf-8"))
        pin = constants["python"]
        if f"{sys.version_info[0]}.{sys.version_info[1]}" != pin:
            print(f"the interpreter is {sys.version_info[0]}.{sys.version_info[1]}, not the pinned {pin}", file=sys.stderr)
            return 2
        _settings(constants, args.repo)
        head = _manifest(Path(args.manifest), Path(args.store))
        base = _manifest(Path(args.base_manifest), Path(args.store))
        errors = json.loads(Path(args.base_errors).read_text(encoding="utf-8"))
        if isinstance(errors, dict):
            errors = errors.get("errors")
        if errors is not None and not isinstance(errors, list):
            raise ValueError("the errors file holds neither a list nor null")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"an input cannot be read: {exc}", file=sys.stderr)
        return 2
    found, refusals = check(args.repo, head, base, constants, args.login, errors)
    for line in lines(found, refusals):
        print(line)
    return 1 if found.refused or refusals else 0


if __name__ == "__main__":
    sys.exit(main())
