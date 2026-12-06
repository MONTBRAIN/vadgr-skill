"""The closure of set one: every file a set one job executes, read from fetched files with their git
modes and executed never, and the code owners check that gives each of them to the owner alone."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import posixpath
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from verify.owners import PLACES, Owners, matches
from verify.workflow_yaml import Refused, load
from verify.workflows import Rules, tree as workflow_tree

ROOT = "root"
_LINK, _SUBMODULE, _EXECUTABLE = "120000", "160000", "100755"
_MODES = frozenset({"100644", _EXECUTABLE, _LINK, _SUBMODULE})

_SCRIPT_EXT = (".py", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".psd1", ".js", ".mjs", ".cjs", ".ts", ".bat",
               ".cmd", ".dart", ".rb", ".pl")
_SHELL_EXT = (".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd")
_LOADABLE = (".py", ".pyc", ".pyd", ".so")
_PYTHONS = frozenset({"python", "python3", "py"})
_SHELLS = frozenset({"sh", "bash", "zsh", "pwsh", "powershell"})
_INTERPRETERS = _PYTHONS | _SHELLS | {"node"}
_WRAPPERS = _INTERPRETERS | {"env", "cmd", "xargs", "sudo"}
_STARTS = frozenset({"if", "then", "do", "else", "elif", "while", "until", "!", "time"})
# Words after which a command starts in every text, matched in any case as PowerShell and cmd match them.
_START_WORDS = _STARTS | {"return", "call", "iex", "invoke-expression", "eval", "trap"}
_FOLDER = frozenset({"cd", "chdir", "pushd", "popd", "set-location", "push-location", "pop-location", "sl"})
_JOB_ENV = frozenset({"GITHUB_ENV", "GITHUB_PATH"})
_RUNNERS = frozenset({"pytest", "py.test", "npx", "yarn", "pnpm", "make", "tox", "nox", "deno", "bun"})
_RUNNERS2 = frozenset({("go", "test"), ("go", "run"), ("cargo", "test"), ("cargo", "run"), ("flutter", "test"),
                       ("dart", "test"), ("dart", "run"), ("npm", "test"), ("npm", "run"), ("npm", "t"),
                       ("npm", "tst"), ("npm", "run-script"), ("uv", "run"), ("poetry", "run"), ("dotnet", "test")})
_RUNNER_MODULES = frozenset({"pytest", "unittest"})
_RUNNER_HEADS = frozenset(h for h, _ in _RUNNERS2)
# The characters a shell continues a line at: sh at `\`, PowerShell at a backtick, cmd at `^`.
_CONTINUE = "\\`^"
# Past this many characters of joined lines, the text is not read every way.
_JOINED_LIMIT = 2_000_000
_WINDOWS_EXT = (".ps1", ".cmd", ".bat")
_DIALECTS = {"sh": "sh", "bash": "sh", "zsh": "sh", "pwsh": "pwsh", "powershell": "pwsh", "cmd": "cmd",
             "%comspec%": "cmd"}
_ASSIGNMENTS = re.compile(r"\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*")
_ENV_KEYS = frozenset({"PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "ENV", "NODE_OPTIONS", "NODE_PATH"})
_SHADOWS = frozenset(sys.stdlib_module_names) | {"sitecustomize", "usercustomize", "java", "vms_lib", "_winreg",
                                                  "win32evtlog", "win32evtlogutil", "test", "tzdata", "pip", "pgen2"}
_DYNAMIC_MODULES = frozenset({"importlib", "runpy"})
_DYNAMIC_CALLS = frozenset({"exec", "eval", "compile", "__import__"})
_CHDIR = frozenset({"os.chdir", "os.fchdir", "contextlib.chdir"})
_SHELL_CALLS = frozenset({"os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput",
                          "asyncio.create_subprocess_shell"})
_ARGS_CALLS = frozenset({"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
                         "subprocess.check_output", "pty.spawn", "os.startfile", "os.posix_spawn", "os.posix_spawnp"})
_EXEC = frozenset(f"os.exec{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe"))
_SPAWN = frozenset(f"os.spawn{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe"))
_PROCESS = _SHELL_CALLS | _ARGS_CALLS | _EXEC | _SPAWN | {"asyncio.create_subprocess_exec"}

_SPLIT = re.compile(r"[\s;|&<>(){}=,\"'`]+")
_BOUNDARY = re.compile(r";|\||&|\(|\)|`")
_HEREDOC_AT = re.compile(r"<<(-?)")     # in `<<<`, a here-string, the `<` ends an empty word, so no body
_WORD_ENDS = " \t;|&)<>\n"
_AFTER_DASH = re.compile(r"(?<!\S)-[ \t]*\Z")      # a `-` word, then only white space, up to a `<<`
_BODY = "\x01"           # in the reading with bodies in place, the word before a body the cut-out reading matched
_INLINE_C = re.compile(r"(?<!\S)((?i:-c|/c|-co(?:m(?:m(?:a(?:n(?:d)?)?)?)?)?|-cwa|-commandwithargs))[ \t]+"
                       r"(\"(?:[^\"\\]|\\.)*\"|'[^']*')", re.S)
_MARK = re.compile(r"\x00(\d+)\x00")


def _text_flag(low: str) -> bool:
    """A flag after which a shell takes a text: `-c`, `/c`, `-cwa`, or a prefix of `-Command` or
    `-CommandWithArgs` from `-co`, lower case."""
    return low in ("-c", "/c", "-cwa") or (len(low) >= 3 and ("-command".startswith(low)
                                                               or "-commandwithargs".startswith(low)))


def _flag_dialect(flag: str) -> str | None:
    """The shell a flag names: `/c` names cmd and the PowerShell flags PowerShell; `-c` names none,
    so the word before it decides."""
    low = flag.lower()
    return None if low == "-c" else "cmd" if low == "/c" else "pwsh"


def _encoded(low: str) -> bool:
    """`-ec`, or a prefix of `-EncodedCommand`, lower case: PowerShell runs an encoded text."""
    return low == "-ec" or (len(low) >= 2 and "-encodedcommand".startswith(low))


def _module_flag(word: str) -> bool:
    """`-m` in a form Python takes: alone, touching its module, or ending a word of short flags."""
    return word == "-m" or (word.startswith("-") and not word.startswith("--") and len(word) > 2
                            and (word.startswith("-m") or word.endswith("m")))


def _continues(line: str) -> bool:
    """Whether a line ends in an odd run of `\\`, backticks or `^`, which a shell may continue."""
    if not line or line[-1] not in _CONTINUE:
        return False
    return (len(line) - len(line.rstrip(line[-1]))) % 2 == 1


def _segments(text: str):
    """Every line alone, and joined to each number of the lines after it that it can continue
    onto; a join leaves nothing in place of the character and the line end."""
    lines = text.split("\n")
    can = [_continues(line) for line in lines]
    total = 0
    for i, line in enumerate(lines):
        yield line
        j, joined = i, line
        while j + 1 < len(lines) and can[j]:
            joined = joined[:-1] + lines[j + 1]
            total += len(joined)
            if total > _JOINED_LIMIT:
                raise OverflowError
            yield joined
            j += 1


def _plain(line: str) -> str:
    """A line with every quote, `\\`, backtick and `^` removed from its words, and a `$` before a
    quote with them."""
    return re.sub(r"[\"'`\\^]", "", re.sub(r"\$(?=[\"'])", "", line))


def _heredoc_word(text: str, i: int) -> tuple[str, int] | None:
    """The word after a `<<` that ends at `i`, as the shell reads it, and where it ends; None when
    it does not fit: a quote that does not close on its line, or `\\`, `$` or a backtick in it."""
    while i < len(text) and text[i] in " \t":
        i += 1
    raw, word = [], []
    while i < len(text) and text[i] not in _WORD_ENDS:
        if text[i] in "'\"":
            close = text.find(text[i], i + 1)
            line_end = text.find("\n", i + 1)
            if close < 0 or 0 <= line_end < close:
                return None
            raw.append(text[i:close + 1])
            word.append(text[i + 1:close])
            i = close + 1
        else:
            raw.append(text[i])
            word.append(text[i])
            i += 1
    written = "".join(raw)
    if not written or any(c in written for c in "\\$`"):
        return None
    return "".join(word), i


def _heredocs(text: str) -> list:
    """Each `<<` body as the shell matches it: (start, word end, body start, after the end line, body).
    The body starts on the line after the `<<`, after the bodies of any earlier `<<` on that line,
    and ends at the first line that is the word alone, tabs before it allowed after `<<-`; with no
    such line it runs to the end of the text."""
    found: list = []
    taken: list = []                          # the lines each body holds
    after_line: dict = {}                     # a line's end -> where its next body starts
    for m in _HEREDOC_AT.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        got = _heredoc_word(text, m.end())
        if got is None:
            continue
        word, word_end = got
        line_end = text.find("\n", word_end)
        if line_end < 0:
            continue
        body_start = after_line.get(line_end, line_end + 1)
        k, end_start, after = body_start, len(text), len(text)
        while k < len(text):
            nl = text.find("\n", k)
            line = text[k:nl if nl >= 0 else len(text)]
            if (line.lstrip("\t") if m.group(1) else line) == word:
                end_start, after = k, (nl + 1 if nl >= 0 else len(text))
                break
            if nl < 0:
                break
            k = nl + 1
        body = text[body_start:max(body_start, end_start - 1)] if end_start < len(text) else text[body_start:]
        found.append((m.start(), word_end, body_start, after, body))
        taken.append((body_start, after))
        after_line[line_end] = after
    return found


def _edit(text: str, edits: list) -> str:
    """The text with each (start, end, new) span replaced; the spans do not overlap."""
    for start, end, new in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        text = text[:start] + new + text[end:]
    return text


def _written_at(edits: list, at: int) -> int:
    """Where an offset of the edited text, outside every replacement, stands in the text as written."""
    shift = 0                                  # written offset minus edited offset
    for start, end, new in sorted(edits, key=lambda e: (e[0], e[1])):
        if at < start - shift:
            break
        shift += (end - start) - len(new)
    return at + shift


def _after_starts(words: list) -> list:
    """The words split at each start word: the first group, then each command that starts after one."""
    groups: list = [[]]
    for w in words:
        if w.lower() in _START_WORDS:
            groups.append([])
        else:
            groups[-1].append(w)
    return [groups[0]] + [g for g in groups[1:] if g]


def _has_extension(path: str) -> bool:
    return posixpath.splitext(posixpath.basename(path))[1] != ""


@dataclass(frozen=True)
class File:
    mode: str
    data: bytes


@dataclass
class Closure:
    files: dict = field(default_factory=dict)       # {path: via}
    edges: dict = field(default_factory=dict)       # {path: [path]}
    refused: list = field(default_factory=list)     # [(path, reason)]


def _name(word: str) -> str:
    """A command word by its last path segment, lower case, with `.exe` and a version dropped."""
    last = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    last = last.removesuffix(".exe")
    return re.sub(r"(?<=[a-z])[0-9.]+$", "", last) if last not in ("python3",) else last


def _interpreter(word: str, first: bool) -> str | None:
    if word is None or ("/" in word.replace("\\", "/") and not first):
        return None
    name = _name(word)
    if name == "python" and word.lower().replace("\\", "/").rsplit("/", 1)[-1].startswith("python3"):
        name = "python3"
    return name if name in _INTERPRETERS else None


def _runner(words: list) -> str | None:
    """A runner anywhere in a command, after a leading `@` is dropped; a two-word runner's second
    word may be any later word of the command."""
    names = [_name(w.lstrip("@")) for w in words if w]
    for j, name in enumerate(names):
        if name in _RUNNERS:
            return name
        if name in _RUNNER_HEADS:
            later = next((n for n in names[j + 1:] if (name, n) in _RUNNERS2), None)
            if later:
                return f"{name} {later}"
    return None


def _dialect(shell: str) -> str | None:
    """The dialect of a step's `shell` value, by its first word, when the step's text goes to that
    shell itself: past its options, the only other words may be `.` or `call`, which run the text
    in the same shell. A shell that hands the text to a file has no dialect."""
    words = [w for w in _SPLIT.split(shell.replace("{0}", " ")) if w]
    if not words:
        return None
    dialect = _DIALECTS.get(_name(words[0]))
    rest, skip = [], False
    for w in words[1:]:
        if skip:
            skip = False
        elif w.startswith("-") or (w.startswith("/") and dialect == "cmd"):
            skip = dialect == "sh" and w.endswith("o")         # -o and -eo take the next word in sh
        elif w.lower() not in (".", "call"):
            rest.append(w)
    return None if rest else dialect


def _file_dialect(path: str) -> str:
    """By its extension, in its case, as every extension of the closure is matched."""
    return "pwsh" if path.endswith((".ps1", ".psm1")) else "cmd" if path.endswith((".bat", ".cmd")) else "sh"


def _unquote(text: str) -> str:
    if text.startswith("'"):
        return text[1:-1]
    return re.sub(r"\\(.)", r"\1", text[1:-1])


class _Walk:
    def __init__(self, files: dict, workflows: dict, python: str):
        self.files, self.workflows, self.pin = files, workflows, python
        self.out = Closure()
        self._edges: dict[str, set] = {}
        self._seen: set = set()
        self._shadowed: set = set()
        self._shell_folder: dict[str, str] = {}
        self._shell_named: dict[str, bool] = {}
        self._py = False
        self._dialect: str | None = "sh"
        self._queue: list = []
        self._marks: list = []
        self._inlined: set = set()         # (mark, dialect) of each body already read
        self._kept: frozenset | set = frozenset()
        self.lower: dict[str, list] = {}
        self.dirs: set = {""}
        self.children: dict[str, set] = {}
        for path in files:
            self.lower.setdefault(path.lower(), []).append(path)
            parts = path.split("/")
            for k in range(len(parts)):
                folder = "/".join(parts[:k])
                self.children.setdefault(folder, set()).add(parts[k])
                if k:
                    self.dirs.add(folder)
        for same in self.lower.values():
            if len(same) > 1:
                for path in same:
                    self.refuse(path, "two paths are equal but for case, and a Windows or macOS runner holds one")

    # -- bookkeeping ------------------------------------------------------------------------------

    def refuse(self, path: str, why: str) -> None:
        if (path, why) not in self.out.refused:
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
            return self.files[path].data.decode("utf-8")
        except UnicodeDecodeError:
            self.refuse(path, "not UTF-8")
            return None

    def kind(self, path: str) -> str:
        data = self.files[path].data
        first = data.split(b"\n", 1)[0] if data.startswith(b"#!") else b""
        if path.endswith(".py") or (first and b"python" in first):
            return "python"
        if path.endswith(_SHELL_EXT) or (first and re.search(rb"\b(sh|bash|zsh)\b", first)):
            return "shell"
        return "other"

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
                    if text is not None:
                        self.python(path, text, ctx, path)
                elif what == "shell":
                    self.reach_shell(path, ctx)
            except Exception as exc:          # an input of a shape no rule expects is refused, never raised
                self.refuse(path, f"cannot be read by any rule: {exc.__class__.__name__}")
        self.out.edges = {k: sorted(v) for k, v in self._edges.items()}
        return self.out

    def reach(self, path: str, via: str, folder: str) -> None:
        """A file the script rule names as a script: read it by its kind."""
        if not self.join(path, via):
            return
        kind = self.kind(path)
        if kind == "python":
            self._py = True
            entry = posixpath.dirname(path)
            self._queue.append(("python", path, (entry, "") if entry else ("",)))
        elif kind == "shell":
            held = self._shell_folder.setdefault(path, folder)
            if held != folder:
                self.refuse(path, "reached from two working folders")
            else:
                self._py |= self.reach_shell(path, folder)
        else:
            self.refuse(path, "not followed: its imports are not read")

    def reach_shell(self, path: str, folder: str) -> bool:
        """Read a shell file once, now; True when it runs Python, so the step that reached it does."""
        if path in self._shell_named:
            return self._shell_named[path]
        self._shell_named[path] = False          # a file that reaches itself stops here
        text = self.text_of(path)
        if text is not None:
            self._shell_named[path] = self.text(path, text, folder, dialect=_file_dialect(path))
        return self._shell_named[path]

    # -- the workflow rule ------------------------------------------------------------------------

    def env(self, path: str, env) -> None:
        if isinstance(env, dict):
            for key in env:
                if str(key) in _ENV_KEYS:
                    self.refuse(path, f"env {key}: dynamic, it changes what runs")

    def folder(self, path: str, value) -> str | None:
        if value is None:
            return ""
        value = str(value)
        if "${{" in value:
            self.refuse(path, f"working-directory {value}: a working folder that holds an expression")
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
        if isinstance(top.get("shell"), str):
            # Read even where every job sets its own: listing too much costs a review, never a miss.
            top_folder = self.folder(path, top.get("working-directory"))
            if top_folder is not None:
                self.shell_value(path, top["shell"], top_folder)
        for jid, job in jobs.items():
            if not isinstance(job, dict):
                self.refuse(path, f"job {jid}: an unexpected shape")
                continue
            uses = job.get("uses")
            if isinstance(uses, str) and uses.startswith("./"):
                self.refuse(path, f"job {jid}: a local reusable workflow, refused until a set one file needs one")
                continue
            self.env(path, job.get("env"))
            mine = self.run_defaults(path, job, f"job {jid}: ")
            steps = job.get("steps") or []
            if mine is None or not isinstance(steps, list):
                if isinstance(mine, dict):
                    self.refuse(path, f"job {jid}: steps: an unexpected shape")
                continue
            job_folder = mine.get("working-directory", top.get("working-directory"))
            job_shell = mine.get("shell", top.get("shell"))
            runs_on = job.get("runs-on")
            runner_shell = (None if not isinstance(runs_on, str) or "${{" in runs_on
                            else "pwsh" if runs_on.startswith("windows-")
                            else "bash" if runs_on.startswith(("ubuntu-", "macos-")) else None)
            ready = False
            for s in steps:
                if not isinstance(s, dict):
                    self.refuse(path, f"job {jid}: a step of an unexpected shape")
                    continue
                self.env(path, s.get("env"))
                uses = s.get("uses")
                if isinstance(uses, str):
                    if uses.startswith("./"):
                        self.refuse(path, f"job {jid}: a local action, refused until a set one file needs one")
                    elif uses.split("@")[0] == "actions/setup-python":
                        given = s.get("with") if isinstance(s.get("with"), dict) else {}
                        ready = given.get("python-version") == self.pin      # the last one decides
                folder = self.folder(path, s.get("working-directory", job_folder))
                if folder is None:
                    continue
                named = False
                shell = s.get("shell", job_shell)
                if isinstance(s.get("run"), str):
                    given = shell if isinstance(shell, str) and shell.replace("{0}", " ").strip() else None
                    if shell is not None and given is None:
                        self.refuse(path, f"job {jid}: a shell that is not a command")
                    elif given is None and runner_shell is None:
                        self.refuse(path, f"job {jid}: a run step with no shell on a runner whose shell is not known")
                    named |= self.text(path, s["run"], folder, dialect=_dialect(given or runner_shell or ""))
                if isinstance(shell, str):
                    named |= self.shell_value(path, shell, folder)
                script = (s.get("with") or {}).get("script") if isinstance(s.get("with"), dict) else None
                if isinstance(script, str):
                    self.text(path, script, folder, dialect=None)    # JavaScript: no shell continues it
                if named and not ready:
                    self.refuse(path, f"job {jid}: runs Python without actions/setup-python at {self.pin} before it")

    def shell_value(self, path: str, value: str, folder: str) -> bool:
        words = [w for w in _SPLIT.split(value.replace("{0}", " ")) if w]
        if not words:
            return False
        name = _interpreter(words[0], True)
        if name in _PYTHONS:
            self.refuse(path, f"shell {value}: names Python, whose text no rule parses")
            return False
        if name is not None:
            rest, skip = [], False
            for w in words[1:]:
                if skip:
                    skip = False
                elif w.startswith("-"):
                    skip = _DIALECTS.get(name) == "sh" and w.endswith("o")    # -o pipefail, in sh only
                else:
                    rest.append(w)
            if not rest:
                return False
        return self.text(path, value.replace("{0}", " "), folder)

    # -- the script rule --------------------------------------------------------------------------

    def text(self, label: str, text: str, folder: str, process: bool = False, dialect: str | None = "sh",
             body: bool = False) -> bool:
        """Read executable text by the script rule, every way the shell could read it, with `dialect`
        the shell that reads it, or None when that is not known, and `body` for a text cut out of
        another; True when it names a Python interpreter or reaches a file that runs Python."""
        outer, self._py = self._py, False
        outer_dialect, self._dialect = self._dialect, dialect
        text = text.replace("\r\n", "\n").replace("\r", "\n")       # a lone carriage return ends a line too
        if not body and dialect not in (None, "cmd") and text.startswith("#!"):
            text = text.partition("\n")[2]
        if dialect == "pwsh" and "<#" in text:
            self.refuse(label, "<#: a block comment can end on a later line with a command after it, unresolved")

        def mark(kind: str, inner: str, flag: str | None) -> str:
            self._marks.append((kind, inner, _flag_dialect(flag) if flag else None))
            return f" \x00{len(self._marks) - 1}\x00 "

        bodies = _heredocs(text)
        edits = [e for b in bodies for e in ((b[0], b[1], mark("body", b[4], None)), (b[2], b[3], ""))]
        cut = _edit(text, edits)
        # The -c, /c and -Command texts the cut-out reading matches, where they start in the text as
        # written; one inside a << body is no longer in the cut text, so it is not among them.
        inline_starts = [_written_at(edits, m.start(2)) for m in _INLINE_C.finditer(cut)]
        cut = _INLINE_C.sub(lambda m: m.group(1) + mark(
            "expanded" if m.group(2).startswith('"') and re.search(r"[$`]", m.group(2)) else "quoted",
            _unquote(m.group(2)), m.group(1)), cut)
        # In place, a body the cut-out reading matched starts after a word of its own, so a Python
        # interpreter before it knows its text follows: a << body only right after a `-` word, with
        # nothing but white space between, and a -c text, whose pattern holds it right after its flag.
        starts = [b[0] for b in bodies if _AFTER_DASH.search(text, text.rfind("\n", 0, b[0]) + 1, b[0])]
        starts += inline_starts
        in_place_text = _edit(text, [(s, s, f" {_BODY} ") for s in starts])
        named = False
        try:
            # The bodies cut out and read as their own language, and the whole text with each body
            # in its place, since the rule cannot tell where the shell ends a body.
            for whole, in_place in [(cut, False)] + ([(in_place_text, True)] if cut != text else []):
                for line in _segments(whole):
                    named |= self.line(label, line, folder, process, in_place)
                    plain = _plain(line)
                    if plain != line:
                        # A word whose escapes hid a path keeps the file its written form names.
                        kept = {_plain(w) for w in _SPLIT.split(line) if w and _plain(w) != w
                                and (self.lookup(w, folder) or ("",))[0] == "file"}
                        named |= self.line(label, plain, folder, process, in_place, kept)
        except OverflowError:
            self.refuse(label, "too many continued lines to read every way, unresolved")
        named = named or self._py
        self._py = outer or named
        self._dialect = outer_dialect
        return named

    def line(self, label: str, line: str, folder: str, process: bool, in_place: bool,
             kept: frozenset | set = frozenset()) -> bool:
        """One logical line: its commands, and a runner anywhere in each. `kept`: words of the reading
        without escapes that name no file only because their escapes are gone, which are not refused."""
        outer_kept, self._kept = self._kept, kept
        try:
            return self._line(label, line, folder, process, in_place)
        finally:
            self._kept = outer_kept

    def _line(self, label: str, line: str, folder: str, process: bool, in_place: bool) -> bool:
        named = False
        for part in _BOUNDARY.split(line.replace("$(", "(")):
            words = [w for w in _SPLIT.split(part) if w]
            runner = _runner(words)
            if runner:
                self.refuse(label, f"{runner}: runs repository files")
            prefix = _ASSIGNMENTS.match(part).group(0)
            start = len([w for w in _SPLIT.split(prefix) if w])
            # The command as written, then each command that starts after a start word or after `=`.
            commands = [(words, start)] + [(c, 0) for c in _after_starts(words[start:])[1:]]
            for piece in part.split("=")[1:]:
                commands += [(c, 0) for c in _after_starts([w for w in _SPLIT.split(piece) if w])]
            for found, at in commands:
                if at < len(found) and found[at].startswith("@"):
                    found = found[:at] + [found[at][1:]] + found[at + 1:]
                named |= self.command(label, found, folder, process, start=at, in_place=in_place)
        return named

    def lookup(self, word: str, folder: str):
        w = word.replace("\\", "/")
        while w.startswith("./"):
            w = w[2:]
        if not w or w.startswith("/") or re.match(r"[A-Za-z]:", w) or "\x00" in w or _BODY in w:
            return None
        path = posixpath.normpath(posixpath.join(folder, w)) if folder else posixpath.normpath(w)
        if path == ".." or path.startswith("../"):
            return None
        if path in self.files:
            return ("file", path)
        same = self.lower.get(path.lower())
        return ("case", same[0]) if same else None

    def script(self, label: str, word: str, folder: str, process: bool, strict: bool) -> None:
        """A word in a script's place. `strict`: it must name a file of the tree."""
        found = self.lookup(word, folder)
        if found and found[0] == "case":
            self.refuse(label, f"{word}: differs in case from {found[1]}")
        elif found:
            if process:
                self.refuse(label, f"{found[1]}: runs a repository file")
            else:
                self.reach(found[1], label, folder)
        elif strict and word not in self._kept:
            self.refuse(label, f"{word}: unresolved")

    def inline(self, label: str, n: int, folder: str, python: bool, process: bool, shell: str | None = None) -> None:
        """The text reads as the shell its flag names, `/c` or a PowerShell flag; else as `shell`, the
        dialect of the shell it feeds; else as the enclosing text's own. Each body is read once for
        each way it is read."""
        kind, inner, flagged = self._marks[n]
        dialect = "python" if python else flagged or shell or self._dialect
        if (n, dialect) in self._inlined:
            return
        self._inlined.add((n, dialect))
        if kind == "expanded":
            self.refuse(label, "inline text a shell expands, not a literal: unresolved")
            return
        if python and not process:
            places = (folder, "") if folder else ("",)
            self.python(label, inner, places, None)
        elif python:
            self.refuse(label, "inline Python in a process: unresolved")
        else:
            self.text(label, inner, folder, process, dialect=dialect, body=True)

    def interpreter_at(self, words: list, k: int, first: bool, folder: str) -> str | None:
        """The interpreter a word names: a word with a path as the first word of its command, or
        anywhere when a later word of the command is `-`, a form of `-m` or `-c`, or a file of the
        tree."""
        w = words[k]
        name = _interpreter(w, first)
        if name is not None or w is None or "/" not in w.replace("\\", "/"):
            return name
        name = _interpreter(w, True)
        if name is None:
            return None
        for later in words[k + 1:]:
            if later is not None and (later in ("-", "-c") or _module_flag(later) or
                                      (self.lookup(later, folder) or ("",))[0] == "file"):
                return name
        return None

    def is_script(self, word: str, path: str, first: bool) -> bool:
        """Whether a word that names a file of the tree is a script: by its extension or mode; as the
        first word of a command or written with `./` or `.\\`, whatever they are; a file whose first
        line is `#!`; or a word with a path that names a file with no extension."""
        f = self.files[path]
        return (path.lower().endswith(_SCRIPT_EXT) or f.mode == _EXECUTABLE or first
                or word.startswith(("./", ".\\")) or f.data.startswith(b"#!")
                or (("/" in word or "\\" in word) and not _has_extension(path)))

    def module(self, label: str, name: str, folder: str, process: bool) -> None:
        if name.split(".")[0] in _RUNNER_MODULES:
            self.refuse(label, f"-m {name}: runs repository files")
            return
        places = (folder, "") if folder else ("",)
        if not any(self.candidates(p, name.split(".")[0]) for p in places):
            return                                  # a tool
        if process:
            self.refuse(label, f"-m {name}: runs a repository file")
            return
        found = self.resolve(label, name, places)
        if found and found[0] == "package":
            main = found[1] + "/__main__.py"
            if main in self.files:
                if self.join(main, label):
                    self._queue.append(("python", main, places))
            else:
                self.refuse(label, f"-m {name}: a package with no __main__.py")

    def command(self, label: str, words: list, folder: str, process: bool, start: int = 0,
                in_place: bool = False) -> bool:
        """`start`: the words of the command's `NAME=value` prefix, which are read but are not its
        first word. `in_place`: the text is read with its bodies in place, so a body is words."""
        named = False
        i = start
        while i < len(words) and words[i] is not None and words[i].lower() in _START_WORDS:
            i += 1
        if i < len(words) and words[i] is not None and _name(words[i]) in ("pwsh", "powershell"):
            flag = next((w for w in words[i + 1:] if w is not None and _encoded(w.lower())), None)
            if flag:
                self.refuse(label, f"{words[i]} {flag}: an encoded command, unresolved")
        k = 0
        while k < len(words):
            w = words[k]
            if w is None or w == _BODY:
                k += 1
                continue
            bare = w.lstrip("$")
            if bare.lower().startswith("env:"):
                bare = bare[4:]
            if w.lower() in _FOLDER or bare in _JOB_ENV or bare in _ENV_KEYS:
                self.refuse(label, f"{w}: changes the folder or the job's environment")
            mark = _MARK.fullmatch(w)
            if mark:
                self.inline(label, int(mark.group(1)), folder, False, process)
                k += 1
                continue
            first = k == i
            name = self.interpreter_at(words, k, first, folder)
            if name is not None:
                named |= name in _PYTHONS
                k = self.arguments(label, words, k, name, folder, process, in_place)
                continue
            nxt = words[k + 1] if k + 1 < len(words) else None
            if nxt is not None and w in ("source", ".") and (first or self.lookup(nxt, folder)):
                self.script(label, nxt, folder, process, True)
                k += 2
                continue
            if w.lower() in ("-file", "import-module") and k + 1 < len(words) and words[k + 1] is not None:
                self.script(label, words[k + 1], folder, process, True)
                k += 2
                continue
            found = self.lookup(w, folder)
            if found and found[0] == "file":
                if self.is_script(w, found[1], first):
                    self.script(label, w, folder, process, True)
            elif found:
                if w.lower().endswith(_SCRIPT_EXT) or self.is_script(w, found[1], first):
                    self.refuse(label, f"{w}: differs in case from {found[1]}")
            elif w.lower().endswith(_SCRIPT_EXT) and w not in self._kept:
                self.refuse(label, f"{w}: unresolved")
            if first or w.startswith(("./", ".\\")):
                # cmd and PowerShell look a command up with these extensions first.
                for ext in _WINDOWS_EXT:
                    also = self.lookup(w + ext, folder)
                    if also and also[0] == "file":
                        self.script(label, w + ext, folder, process, True)
            k += 1
        return named

    def arguments(self, label: str, words: list, k: int, name: str, folder: str, process: bool,
                  in_place: bool = False) -> int:
        """The words after an interpreter at `k`; returns the index after them."""
        m = k + 1
        while m < len(words):
            w = words[m]
            if w is None:
                self.refuse(label, f"{words[k]}: an argument that is not a literal, unresolved")
                return m + 1
            low = w.lower()
            if name in _PYTHONS and _module_flag(w):
                if w.startswith("-m") and w != "-m":
                    self.module(label, w[2:], folder, process)          # -mNAME
                    return m + 1
                if m + 1 < len(words) and words[m + 1] is not None:
                    self.module(label, words[m + 1], folder, process)
                    return m + 2
            if name in _PYTHONS and w in ("-c", "-"):
                nxt = words[m + 1] if m + 1 < len(words) else None
                mark = _MARK.fullmatch(nxt) if nxt else None
                if mark:
                    self.inline(label, int(mark.group(1)), folder, True, process)
                elif in_place and nxt == _BODY:
                    return m + 2                   # its body follows, in its place, read as words
                else:
                    self.refuse(label, f"{words[k]} {w}: inline Python that is not a literal, unresolved")
                return m + 2
            if name in _SHELLS and _text_flag(low):
                nxt = words[m + 1] if m + 1 < len(words) else None
                mark = _MARK.fullmatch(nxt) if nxt else None
                if mark:
                    self.inline(label, int(mark.group(1)), folder, False, process, shell=_DIALECTS.get(name))
                    return m + 2
                if process and nxt is not None:
                    self.text(label, nxt, folder, process, dialect=_flag_dialect(w) or _DIALECTS.get(name), body=True)
                    return m + 2
                return m + 1                       # the rest of the command is read by the rule
            if low == "-file" and m + 1 < len(words) and words[m + 1] is not None:
                self.script(label, words[m + 1], folder, process, True)
                return m + 2
            if w.startswith("-"):
                m += 1
                continue
            mark = _MARK.fullmatch(w)
            if mark:
                self.inline(label, int(mark.group(1)), folder, name in _PYTHONS, process, shell=_DIALECTS.get(name))
            else:
                self.script(label, w, folder, process, True)
            return m + 1
        self.refuse(label, f"{words[k]}: reads standard input, unresolved")
        return m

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
            elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
                for t in targets:
                    base = t.value if isinstance(t, ast.Subscript) else t
                    if _qualify(base, aliases) == "sys.path":
                        self.refuse(label, "a write to sys.path: dynamic")

    def call(self, label: str, node: ast.Call, aliases: dict, places: tuple) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in _DYNAMIC_CALLS:
            self.refuse(label, f"{node.func.id}(): dynamic")
            return
        qual = _qualify(node.func, aliases)
        if qual is None:
            return
        if qual.startswith("sys.path."):
            self.refuse(label, f"{qual}(): a write to sys.path, dynamic")
        elif qual in _CHDIR:
            self.refuse(label, f"{qual}(): a change of folder, unresolved")
        elif qual in _PROCESS:
            self.process(label, node, qual)

    def process(self, label: str, node: ast.Call, qual: str) -> None:
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        for key in ("cwd", "executable"):
            if key in keywords:
                self.refuse(label, f"{qual}({key}=...): unresolved")
                return
        shell = keywords.get("shell")
        shelled = qual in _SHELL_CALLS or (shell is not None and not (isinstance(shell, ast.Constant) and shell.value is False))
        args = list(node.args)
        if qual in _SPAWN:
            args = args[1:]
        if qual in _EXEC | _SPAWN | {"os.posix_spawn", "os.posix_spawnp"}:
            if not args:
                self.refuse(label, f"{qual}(): a program that is not a literal, unresolved")
                return
            form = qual.rsplit(".", 1)[1].removeprefix("exec").removeprefix("spawn")
            if "v" in form or qual in ("os.posix_spawn", "os.posix_spawnp"):
                listed = args[1] if len(args) > 1 else None
                rest = list(listed.elts)[1:] if isinstance(listed, (ast.List, ast.Tuple)) else [ast.Name(id="_")]
            else:
                rest = args[2:]                       # every argument after the program's own name
            return self.items(label, [args[0], *rest], qual)
        if qual == "asyncio.create_subprocess_exec":
            return self.items(label, args, qual)
        first = args[0] if args else keywords.get("args", keywords.get("cmd"))
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            self.text(label, first.value, "", True)
        elif isinstance(first, (ast.List, ast.Tuple)) and not shelled:
            self.items(label, list(first.elts), qual)
        else:
            self.refuse(label, f"{qual}(): a program that is not a literal, unresolved")

    def items(self, label: str, items: list, qual: str) -> None:
        if not items or not (isinstance(items[0], ast.Constant) and isinstance(items[0].value, str)):
            self.refuse(label, f"{qual}(): a program that is not a literal, unresolved")
            return
        words = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None for e in items]
        if _name(words[0]) in _WRAPPERS and any(w is None for w in words[1:]):
            self.refuse(label, f"{qual}(): an argument that is not a literal after {words[0]}, unresolved")
            return
        k = 0
        while k < len(words) and words[k] is not None and _name(words[k]) in ("env", "sudo", "xargs"):
            k += 1
            while k < len(words) and words[k] is not None and (words[k].startswith("-") or "=" in words[k]):
                k += 1
        if k < len(words) and words[k] is not None and _name(words[k]) == "cmd":
            if k + 2 < len(words) and words[k + 1] is not None and words[k + 1].lower() == "/c":
                if words[k + 2] is None:
                    self.refuse(label, f"{qual}(): an argument that is not a literal, unresolved")
                else:
                    self.text(label, " ".join(w for w in words[k + 2:] if w), "", True)
                return
        self.command(label, words[k:], "", True)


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


def closure(files: dict, roots_: dict, workflows: dict, python: str) -> Closure:
    return _Walk(files, workflows, python).run(roots_)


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
        out[name] = File(mode, data)
    return out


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
        rules = Rules.of(constants)
        code = constants.get("set_one_code") or {}
        if not isinstance(code, dict) or not isinstance(code.get(args.repo, []), list):
            raise ValueError("set_one_code is neither a mapping of repositories nor of lists")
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
    folder = ".github/workflows/"
    texts = {p: f.data for p, f in head.items() if p.startswith(folder) and p.endswith((".yml", ".yaml"))}
    bases = {p: f.data for p, f in base.items() if p.startswith(folder) and p.endswith((".yml", ".yaml"))}
    workflows = workflow_tree(args.repo, texts, bases, rules)
    docs = {}
    for w in workflows:
        if w.set == 1:
            try:
                docs[w.path] = load(texts[w.path].decode("utf-8"))
            except (Refused, UnicodeDecodeError):
                pass
    code = code.get(args.repo, [])
    found_roots, refused = roots(head, workflows, code)
    found = closure(head, found_roots, docs, pin)
    paths = [*found.files, *(w.path for w in workflows if w.set == 1)]
    refusals = refused
    for side, files, side_errors in (("base", base, errors), ("head", head, None)):
        kept = {}
        for p in PLACES:
            if p in files and files[p].mode in (_LINK, _SUBMODULE):
                refusals.append((p, f"a link or a submodule on the {side}"))
            elif p in files:
                kept[p] = files[p].data
        refusals += covered(paths, Owners.read(kept), side_errors, args.login, side)
    for line in lines(found, refusals):
        print(line)
    return 1 if found.refused or refusals else 0


if __name__ == "__main__":
    sys.exit(main())
