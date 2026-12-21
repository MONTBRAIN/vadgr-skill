"""The tool-use hook: it refuses a shell command that makes an effect
outside the effect runner. It stops an honest mistake, and not a model set on
going around it; the platform's own rules stop that one. Standard library only, and
no import of this skill, because it runs before every shell command.

    Claude Code gives the event on standard input; exit 2 refuses, with the reason
    on standard error.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any

TOOLS = ("Bash", "PowerShell", "Monitor")
# The shell and the web client of a desktop server, whatever name it was added under.
_SERVER = re.compile(r"mcp__.+__(shell|http)")
MATCHER = f"^({'|'.join(TOOLS)}|{_SERVER.pattern})$"      # Claude Code searches with it, so it names a whole tool
_REASON = "this is an effect outside the ledger: make it through the effect runner, effects/run.py ({what})"

# Each runs the command that comes after its own words: the options of it that take a value, and how many words
# it wants first.
_TIMEOUT = ({"-k", "--kill-after", "-s", "--signal"}, 1)
_WRAPPERS: dict[str, tuple[set[str], int]] = {
    **{name: (set(), 0) for name in ("nohup", "command", "then", "do", "else", "if", "elif", "while", "until", "!", "{", "&", "call",
                                     "builtin", "winpty", "setsid")},
    "env": ({"-u", "--unset", "-C", "--chdir"}, 0), "time": ({"-f", "-o"}, 0), "exec": ({"-a"}, 0),
    "sudo": ({"-u", "--user", "-g", "--group", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}, 0),
    "xargs": ({"-n", "-I", "-L", "-P", "-s", "-d", "-a", "-E"}, 0), "nice": ({"-n", "--adjustment"}, 0), "start": ({"/d", "/D"}, 0),
    "ionice": ({"-c", "--class", "-n", "--classdata"}, 0), "stdbuf": ({"-i", "-o", "-e"}, 0), "timeout": _TIMEOUT, "gtimeout": _TIMEOUT,
    "wsl": ({"-d", "--distribution", "-u", "--user", "--cd", "--shell-type"}, 0),
    "caffeinate": ({"-t", "-w"}, 0), "flock": ({"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}, 1),
    "watch": ({"-n", "--interval"}, 0)}
_OPTION = re.compile(r"-|[A-Za-z_][A-Za-z0-9_]*=")
_START_OPTION = re.compile(r"-|/[A-Za-z]+$|$")                 # cmd's start: its options, and an empty title
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "cmd", "powershell", "pwsh", "eval", "iex", "invoke-expression"}
_GIT_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
# What of the GitHub CLI only reads: a list of what is known, so a group or a subcommand that it does not
# name, which may write, is refused.
_GH_READS = {"pr": {"view", "list", "diff", "checks", "status", "checkout"}, "issue": {"view", "list", "status"},
             "release": {"view", "list", "download", "verify", "verify-asset"}, "repo": {"view", "list", "clone"},
             "run": {"view", "list", "watch", "download"}, "workflow": {"view", "list"}, "label": {"list"},
             "secret": {"list"}, "variable": {"list", "get"}, "gist": {"view", "list", "clone"},
             "ruleset": {"list", "view", "check"}, "cache": {"list"}, "auth": {"status", "token"}, "config": {"get", "list"},
             "extension": {"list", "search", "browse"}, "alias": {"list"}, "org": {"list"},
             "project": {"list", "view", "field-list", "item-list"}, "attestation": {"verify", "download", "trusted-root"},
             "codespace": {"list", "view"}, "ssh-key": {"list"}, "gpg-key": {"list"}}
_GH_ALL_READ = {"search", "status", "browse", "help", "version", "completion"}
_GITHUB_HOST = re.compile(r"(?:https?://)?(?<![\w.-])(?:api\.|uploads\.)?github\.com/", re.IGNORECASE)
# A text that cannot be read is refused when it names one of these; each is looked for once, so a long text costs
# no more than its length.
_LOOKS_LIKE = ((r"\bgit\b", r"\b(push|send-pack)\b"), (r"\bgh\b", r"\b(pr|issue|release|repo|workflow|run|api)\b"),
               (r"\b(curl|wget|invoke-restmethod|invoke-webrequest|irm|iwr)\b", r"github\.com"),
               (r"\badb\b", r"\b(install|input)"))
_PS_VARIABLE = r"(?:\[[^\]]*\])*\$[\w:.]+"           # $out, $env:A, [string]$o


class Unclosed(Exception):
    pass


def _looks_like(text: str) -> bool:
    lower = text.lower()
    for first, then in _LOOKS_LIKE:
        found = re.search(first, lower)
        if found is not None and re.search(then, lower[found.end():]):
            return True
    return False


def _substitutions(text: str, ps: bool) -> list[list[str]]:
    """The commands that a text which the shell expands runs: each $( ), and in bash each backtick pair."""
    found, j = [], 0
    while j < len(text):
        if text.startswith("$(", j):
            depth, k = 1, j + 2
            while k < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[k], 0)
                k += 1
            if depth:
                raise Unclosed(")")
            found.extend(_commands(text[j + 2:k - 1], ps))
            j = k
        elif not ps and text[j] == "`":
            k = text.find("`", j + 1)
            if k < 0:
                raise Unclosed("`")
            found.extend(_commands(text[j + 1:k], ps))
            j = k + 1
        else:
            j += 1
    return found


_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([\w.-]+))")


def _commands(text: str, ps: bool = False) -> list[list[str]]:
    """The simple commands of a shell text, with those inside a substitution. PowerShell's escape is the
    backtick and its backslash is a letter; in both a script block's braces end a command."""
    out: list[list[str]] = [[]]
    word, has_word, i, n = "", False, 0, len(text)

    def end_word():
        nonlocal word, has_word
        if has_word:
            out[-1].append(word)
        word, has_word = "", False

    def end_command():
        end_word()
        if out[-1]:
            out.append([])

    def inner(start: int, close: str) -> int:
        """Reads a substitution, and gives the place after it."""
        depth, j = 1, start
        while j < n:
            if close == ")" and text[j] == "(":
                depth += 1
            elif text[j] == close:
                depth -= 1
                if depth == 0:
                    break
            j += 1
        else:
            raise Unclosed(close)
        found.extend(_commands(text[start:j], ps))
        return j + 1

    def bodies(j: int) -> int:
        """Reads the body of each heredoc of the line that ended, and gives the place after the last. A body
        that a shell of the line reads, as `bash <<EOF` or `cat <<EOF | bash`, is commands."""
        run = any(_unwrapped(words)[:1] and _name(_unwrapped(words)[0]) in _SHELLS | {"ssh", "source", "."}
                  for words in out[first:])
        for delimiter, expands, tabs in pending:
            lines = []
            while True:
                if j >= n:
                    raise Unclosed("<<")
                k = text.find("\n", j)
                k = n if k < 0 else k
                line = text[j:k]
                j = k + 1
                if (line.lstrip("\t") if tabs else line).rstrip("\r") == delimiter:
                    break
                lines.append(line)
            if run:
                found.extend(_commands("\n".join(lines), ps))
            elif expands:
                found.extend(_substitutions("\n".join(lines), ps))
        pending.clear()
        return j

    found: list[list[str]] = []
    pending: list[tuple[str, bool, bool]] = []          # the heredocs of this line: delimiter, expanded, tabs cut
    first = 0                                           # where the commands of this line begin in out
    while i < n:
        c = text[i]
        if ps and c == "`" and i + 1 < n:
            if text[i + 1] != "\n":
                word, has_word = word + text[i + 1], True
            i += 2
        elif ps and c == "\\":
            word, has_word, i = word + c, True, i + 1
        elif c == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            if text[i + 1] in " \"'`$;&|()\\":
                word, has_word, i = word + text[i + 1], True, i + 2
                continue
            # A Windows path keeps its backslash.
            word, has_word, i = word + c, True, i + 1
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise Unclosed("'")
            word, has_word, i = word + text[i + 1:j], True, j + 1
        elif c == '"':
            i += 1
            has_word = True
            while i < n and text[i] != '"':
                if ps and text[i] == "`" and i + 1 < n:
                    word, i = word + text[i + 1], i + 2
                elif not ps and text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\$`':
                    word, i = word + text[i + 1], i + 2
                elif text.startswith("$(", i):
                    i = inner(i + 2, ")")
                elif not ps and text[i] == "`":
                    i = inner(i + 1, "`")
                else:
                    word, i = word + text[i], i + 1
            if i >= n:
                raise Unclosed('"')
            i += 1
        elif text.startswith("$(", i):
            has_word, i = True, inner(i + 2, ")")
        elif c == "`":
            has_word, i = True, inner(i + 1, "`")
        elif c == "{" and not has_word and not text.startswith("{}", i):
            # A block, as a script block or a group: what is inside is judged as commands of its own and the
            # command goes on. Not find's {}, the braces inside a word, as ${HOME} or @{ }, or one left open.
            j, depth = i + 1, 1
            while j < n and depth:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 1
            if depth:
                word, has_word, i = word + c, True, i + 1
            else:
                found.extend(_commands(text[i + 1:j - 1], ps))
                word, has_word, i = word + text[i:j], True, j          # and it stays a word of this command
        elif not ps and text.startswith("<<<", i):
            end_word()                  # a here-string of bash: the word after it is read as any word
            i += 3
        elif not ps and text.startswith("<<", i):
            # A heredoc: its body, from the next line to the delimiter, is what the command reads, not commands.
            here = _HEREDOC.match(text, i)
            if here is None:
                raise Unclosed("<<")
            end_word()
            delimiter = next(g for g in (here[2], here[3], here[5]) if g is not None)
            pending.append((delimiter, here[5] is not None and not here[4], here[1] == "-"))
            i = here.end()
        elif ps and c == "@" and not has_word and text[i + 1:i + 2] in ("'", '"') and text[i + 2:i + 4].lstrip("\r")[:1] == "\n":
            # A here-string: its text ends at the quote and @ that begin a line.
            close = re.compile(r"\n" + re.escape(text[i + 1]) + "@").search(text, i + 2)
            if close is None:
                raise Unclosed(text[i + 1] + "@")
            body = text[text.index("\n", i) + 1:close.start()]
            if text[i + 1] == '"':
                found.extend(_substitutions(body, True))
            word, has_word, i = word + body, True, close.end()
        elif c == "#" and not has_word:
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c in ";|&()\n":
            end_command()
            i = bodies(i + 1) if c == "\n" and pending else i + 1
            if c == "\n":
                first = len(out) - 1
        elif c.isspace():
            end_word()
            i += 1
        else:
            word, has_word, i = word + c, True, i + 1
    end_command()
    return [c for c in out if c] + found


def _name(word: str) -> str:
    return re.split(r"[\\/]", word)[-1].lower().removesuffix(".exe").removesuffix(".cmd")


def _unwrapped(words: list[str]) -> list[str]:
    while words:
        first = _name(words[0])
        joined = re.fullmatch(_PS_VARIABLE + r"[-+*/]?=(?P<rest>.+)", words[0], re.DOTALL)
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        elif re.fullmatch(_PS_VARIABLE, words[0]) and len(words) > 1 and re.fullmatch(r"[-+*/]?=", words[1]):
            words = words[2:]                           # $out = git push
        elif joined is not None:
            words = [joined["rest"], *words[1:]]        # $out=git push
        elif words[0].startswith("@"):
            words = [words[0][1:], *words[1:]]             # cmd's own @git push
        elif first in _WRAPPERS:
            (with_value, first_words), words = _WRAPPERS[first], words[1:]
            option = _START_OPTION if first == "start" else _OPTION
            while words and option.match(words[0]):
                words = words[2:] if words[0] in with_value else words[1:]
            words = words[first_words:]
        else:
            return words
    return words


def _without(words: list[str], with_value: set[str]) -> list[str]:
    """After the options that come before the subcommand."""
    while words and words[0].startswith("-"):
        words = words[2:] if words[0] in with_value else words[1:]
    return words


def _method(words: list[str], names: tuple[str, ...]) -> str | None:
    for i, w in enumerate(words):
        for name in names:
            if w.lower() == name.lower() and i + 1 < len(words):
                return words[i + 1].upper()
            if w.lower().startswith((name.lower() + "=", name.lower() + ":")):        # PowerShell's -Method:Delete
                return w[len(name) + 1:].upper()
            if len(name) == 2 and w.startswith(name) and len(w) > 2:
                return w[2:].upper()
    return None


def _gh(words: list[str]) -> str | None:
    words = _without(words, {"-R", "--repo", "--hostname"})
    if len(words) < 1:
        return None
    if words[0] == "api":
        rest = words[1:]
        if "graphql" in rest:              # only a query written out here: one from a file or a variable may write
            written = any(re.match(r"query=\s*(query\b|\{)", w) for w in rest)
            hidden = any("mutation" in w or w == "--input" or w.startswith("--input=") for w in rest)
            return None if written and not hidden else "gh api"
        method = _method(rest, ("-X", "--method"))
        sends = any(w in ("-f", "-F", "--field", "--raw-field", "--input") or w.startswith(("--field=", "--raw-field=",
                    "--input=", "-f", "-F")) for w in rest)
        if method is None:
            return "gh api" if sends else None
        return None if method in ("GET", "HEAD") else "gh api"
    group, sub = words[0], _without(words[1:], {"-R", "--repo"})
    if group in _GH_ALL_READ or group in _GH_READS and (not sub or sub[0] in _GH_READS[group]):
        return None
    return f"gh {group} {sub[0]}" if sub else f"gh {group}"


def _web(name: str, words: list[str]) -> str | None:
    if not any(_GITHUB_HOST.search(w) for w in words):
        return None
    method = _method(words, ("-X", "--request", "-Method", "--method"))
    if method is not None:
        return None if method in ("GET", "HEAD") else name
    sends = ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii", "--json", "-T", "--upload-file", "-F",
             "--form", "--form-string", "--post-data", "--post-file", "-Body", "-InFile")
    if name != "curl":
        sends = tuple(s for s in sends if s not in _CURL_SHORT)        # wget -T is a timeout
    attached = (*(s + "=" for s in sends if s.startswith("--")), *(_CURL_SHORT if name == "curl" else ()))   # as -d@body
    return name if any(w in sends or w.startswith(attached) for w in words) else None


_CURL_SHORT = ("-d", "-T", "-F")      # the short flags that send, which other tools read otherwise


def _runs(shell: str, word: str) -> bool:
    """The option after which a shell reads a command text: a cluster with c, as -ec; /c or /k;
    and for PowerShell any start of -Command, as -Com."""
    if shell in ("powershell", "pwsh"):
        return word == "-encodedcommand" or len(word) > 1 and "-command".startswith(word)
    return word in ("/c", "/k") or re.fullmatch(r"-[a-z]*c[a-z]*", word) is not None


_PS_FAMILY = ("powershell", "pwsh", "iex", "invoke-expression")
_PROCESS_VALUES = {"-workingdirectory", "-windowstyle", "-redirectstandardoutput", "-redirectstandarderror",
                   "-redirectstandardinput", "-verb", "-credential"}


def _phone(sub: list[str], input_too: bool) -> str | None:
    """An install, by adb or by the package manager in the phone's shell, and with `input_too` input."""
    if sub and sub[0].startswith("install"):
        return f"adb {sub[0]}"
    # The phone's shell is given one quoted word or many; its options and a shell inside it do not count.
    said = [w for w in " ".join(sub[1:]).split() if not w.startswith("-")] if sub[:1] in (["shell"], ["exec-out"]) else []
    while said[:1] in (["sh"], ["su"], ["0"], ["root"]):
        said = said[1:]
    if any(said[i:i + 1] == ["pm"] and said[i + 1:i + 2] and said[i + 1].startswith("install") or
           said[i:i + 2] == ["cmd", "package"] and said[i + 2:i + 3] and said[i + 2].startswith("install") for i in range(len(said))):
        return "adb shell pm install"
    return "adb shell input" if input_too and said[:1] == ["input"] else None


def _process(rest: list[str]) -> str | None:
    """Start-Process: the program and its -ArgumentList are one command. A value is taken whatever it begins
    with, and the list is cut at its commas and spaces, but the program's path is kept whole."""
    program: list[str] = []
    given: list[str] = []
    i = 0
    while i < len(rest):
        w = rest[i].lower()
        if w in ("-filepath", "-argumentlist", "-args") and i + 1 < len(rest):
            (program if w == "-filepath" else given).append(rest[i + 1])
            i += 2
        elif w.startswith("-"):
            i += 2 if w in _PROCESS_VALUES else 1
        else:
            (given if program else program).append(rest[i])          # its first two places
            i += 1
    return _effect([*program, *(a for g in given for a in re.split(r"[,\s]+", g) if a)], True)


def _effect(words: list[str], ps: bool = False) -> str | None:
    words = _unwrapped(words)
    if not words:
        return None
    name, rest = _name(words[0]), words[1:]
    if name in _SHELLS:
        # What it is given to run is a command text of its own.
        for i, w in enumerate(rest):
            if _runs(name, w.lower()):
                return _found(" ".join(rest[i + 1:]), name in _PS_FAMILY)
        if name in ("eval", "iex", "invoke-expression"):
            return _found(" ".join(rest), name != "eval")
        if name in ("powershell", "pwsh"):            # its first word that is no option begins the command
            return next((what for i, w in enumerate(rest) if not w.startswith("-")
                         for what in [_found(" ".join(rest[i:]), True)] if what is not None), None)
        return None
    if name in ("start-process", "saps"):
        return _process(rest)
    if name == "find":
        for i, w in enumerate(rest):
            if w in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((j for j in range(i + 1, len(rest)) if rest[j] in (";", "\\;", "+")), len(rest))
                what = _effect(rest[i + 1:end], ps)
                if what is not None:
                    return what
        return None
    if name == "git":
        sub = _without(rest, _GIT_WITH_VALUE)
        if sub[:1] in (["subtree"], ["lfs"]) and "push" in sub[1:]:      # its options may come first
            return f"git {sub[0]} push"
        if sub[:2] == ["submodule", "foreach"]:
            return _found(" ".join(w for w in sub[2:] if w not in ("--recursive", "--quiet", "-q")), ps)
        return f"git {sub[0]}" if sub and sub[0] in ("push", "send-pack") else None
    if name == "gh":
        return _gh(rest)
    if name in ("curl", "wget", "invoke-restmethod", "invoke-webrequest", "irm", "iwr"):
        return _web(name, rest)
    if name == "adb":
        return _phone(_without(rest, {"-s", "-H", "-P", "-t", "-L"}), True)
    if re.match(r"^(python[0-9.]*|py)$", name):
        # The phone is driven by this one, and a build is installed as an effect all the same.
        at = next((i for i, w in enumerate(rest) if re.search(r"(^|[\\/])phone[\\/]use\.py$", w)), None)
        if at is not None and "adb" in rest[at:]:
            return _phone(_without(rest[rest.index("adb", at) + 1:], {"-s", "-H", "-P", "-t", "-L"}), False)
    return None


def _found(text: str, ps: bool = False) -> str | None:
    try:
        commands = _commands(text, ps)
    except Unclosed:
        return "a command that cannot be read" if _looks_like(text) else None
    for words in commands:
        what = _effect(words, ps)
        if what is not None:
            return what
    return None


def refusal(command: str, tool: str = "Bash") -> str | None:
    what = _found(command, tool == "PowerShell")
    return None if what is None else _REASON.format(what=what)


def _of_server(kind: str, given: dict[str, Any]) -> str | None:
    """What a desktop server's own shell or web client would do."""
    op = given["op"].lower()
    if kind == "http":
        if op == "get" or not _GITHUB_HOST.search(given["url"]):
            return None
        return _REASON.format(what=f"http {op}")
    if op == "which":
        return None
    command = given["command"]
    if isinstance(command, str) and command.lstrip().startswith("["):
        try:                     # the server runs a list that comes as its JSON text
            command = json.loads(command)
        except ValueError:
            pass
    if isinstance(command, list):
        command = shlex.join(command)
    # Its shell is not known here, so a command passes only when both readings let it.
    return refusal(command) or refusal(command, "PowerShell")


def settings(python: str, skill: Path, home: Path) -> dict[str, Any]:
    """What <VADGR_HOME>/agent/.claude/settings.json holds."""
    skill, home = Path(skill), Path(home)
    hook, meter, turn = ((skill / part).as_posix() for part in ("effects/hook.py", "supervisor/meter.py", "supervisor/turn.py"))
    return {"hooks": {"PreToolUse": [{"matcher": MATCHER, "hooks": [
                {"type": "command", "command": f'"{python}" -B "{hook}"', "timeout": 30}]}],
                      "Stop": [{"hooks": [
                {"type": "command", "command": f'"{python}" -B "{turn}" --home "{home.as_posix()}"', "timeout": 30}]}]},
            # The mark that the owner's commands refuse: see commands/host.py.
            "env": {"VADGR_HOME": home.as_posix(), "VADGR_SESSION": "1"},
            "statusLine": {"type": "command", "command": f'"{python}" -B "{meter}" --home "{home.as_posix()}"'}}


def main() -> int:
    try:
        event = json.loads(sys.stdin.read())
        tool = event["tool_name"]
        if not isinstance(tool, str):
            raise TypeError
        server = _SERVER.fullmatch(tool)
        if server is None and tool not in TOOLS:
            return 0
        given = event["tool_input"]
        if server is None and not isinstance(given["command"], str):
            raise TypeError
    except (ValueError, KeyError, TypeError, AttributeError):
        print("the tool-use event cannot be read, so the command is refused", file=sys.stderr)
        return 2
    try:
        why = refusal(given["command"], tool) if server is None else _of_server(server[1], given)
    except Exception:            # noqa: BLE001  any error refuses: only exit 2 stops the command
        why = "the command cannot be judged, so it is refused"
    if why is None:
        return 0
    print(why, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
