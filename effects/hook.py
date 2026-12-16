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
import sys
from pathlib import Path
from typing import Any

TOOLS = ("Bash", "PowerShell", "Monitor")
_REASON = "this is an effect outside the ledger: make it through the effect runner, effects/run.py ({what})"

# Each runs the command that comes after its own words: the options of it that take a value, and how many words
# it wants first.
_TIMEOUT = ({"-k", "--kill-after", "-s", "--signal"}, 1)
_WRAPPERS: dict[str, tuple[set[str], int]] = {
    **{name: (set(), 0) for name in ("nohup", "command", "then", "do", "else", "if", "elif", "while", "until", "!", "{", "&", "start",
                                     "builtin", "winpty", "setsid")},
    "env": ({"-u", "--unset", "-C", "--chdir"}, 0), "time": ({"-f", "-o"}, 0), "exec": ({"-a"}, 0),
    "sudo": ({"-u", "--user", "-g", "--group", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}, 0),
    "xargs": ({"-n", "-I", "-L", "-P", "-s", "-d", "-a", "-E"}, 0), "nice": ({"-n", "--adjustment"}, 0),
    "ionice": ({"-c", "--class", "-n", "--classdata"}, 0), "stdbuf": ({"-i", "-o", "-e"}, 0), "timeout": _TIMEOUT, "gtimeout": _TIMEOUT,
    "wsl": ({"-d", "--distribution", "-u", "--user", "--cd", "--shell-type"}, 0)}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "cmd", "powershell", "pwsh", "eval", "iex", "invoke-expression"}
_GIT_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_GH = {"pr": {"create", "merge", "close", "edit", "review", "comment", "reopen", "ready", "lock", "unlock", "update-branch"},
       "issue": {"create", "close", "comment", "edit", "reopen", "delete", "transfer", "pin", "unpin", "lock", "unlock",
                 "develop"},
       "release": {"create", "upload", "edit", "delete", "delete-asset"},
       "repo": {"create", "delete", "fork", "edit", "rename", "archive", "unarchive", "sync", "deploy-key"},
       "workflow": {"run", "enable", "disable"}, "run": {"rerun", "cancel", "delete"},
       "label": {"create", "edit", "delete", "clone"}, "secret": {"set", "delete"}, "variable": {"set", "delete"},
       "gist": {"create", "edit", "delete"}, "ruleset": set(), "cache": {"delete"}}
_GITHUB_HOST = re.compile(r"https?://(api\.|uploads\.)?github\.com/", re.IGNORECASE)
_LOOKS_LIKE = re.compile(r"\bgit\b.*\b(push|send-pack)\b|\bgh\b.*\b(pr|issue|release|repo|workflow|run|api)\b",
                         re.IGNORECASE | re.DOTALL)


class Unclosed(Exception):
    pass


def _commands(text: str) -> list[list[str]]:
    """The simple commands of a shell text, with those inside a substitution."""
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
        found.extend(_commands(text[start:j]))
        return j + 1

    found: list[list[str]] = []
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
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
                if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\$`':
                    word, i = word + text[i + 1], i + 2
                elif text.startswith("$(", i):
                    i = inner(i + 2, ")")
                elif text[i] == "`":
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
        elif c == "#" and not has_word:
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c in ";|&()\n":
            end_command()
            i += 1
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
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        elif first in _WRAPPERS:
            (with_value, first_words), words = _WRAPPERS[first], words[1:]
            while words and (words[0].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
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
        if "graphql" in rest:
            return "gh api" if any("mutation" in w for w in rest) else None
        method = _method(rest, ("-X", "--method"))
        sends = any(w in ("-f", "-F", "--field", "--raw-field", "--input") or w.startswith(("--field=", "--raw-field=",
                    "--input=", "-f", "-F")) for w in rest)
        if method is None:
            return "gh api" if sends else None
        return None if method in ("GET", "HEAD") else "gh api"
    sub = _without(words[1:], {"-R", "--repo"})
    return f"gh {words[0]} {sub[0]}" if sub and sub[0] in _GH.get(words[0], set()) else None


def _web(name: str, words: list[str]) -> str | None:
    if not any(_GITHUB_HOST.search(w) for w in words):
        return None
    method = _method(words, ("-X", "--request", "-Method", "--method"))
    if method is not None:
        return None if method in ("GET", "HEAD") else name
    sends = ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json", "-T", "--upload-file", "-F",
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


def _effect(words: list[str]) -> str | None:
    words = _unwrapped(words)
    if not words:
        return None
    name, rest = _name(words[0]), words[1:]
    if name in _SHELLS:
        # What it is given to run is a command text of its own.
        for i, w in enumerate(rest):
            if _runs(name, w.lower()):
                return _found(" ".join(rest[i + 1:]))
        return _found(" ".join(rest)) if name in ("eval", "iex", "invoke-expression") else None
    if name == "git":
        sub = _without(rest, _GIT_WITH_VALUE)
        if sub[:1] in (["subtree"], ["lfs"]) and "push" in sub[1:]:      # its options may come first
            return f"git {sub[0]} push"
        return f"git {sub[0]}" if sub and sub[0] in ("push", "send-pack") else None
    if name == "gh":
        return _gh(rest)
    if name in ("curl", "wget", "invoke-restmethod", "invoke-webrequest", "irm", "iwr"):
        return _web(name, rest)
    if name == "adb":
        sub = _without(rest, {"-s", "-H", "-P", "-t", "-L"})
        if sub and (sub[0].startswith("install") or sub[:2] == ["shell", "input"]):
            return f"adb {sub[0]}"
    if re.match(r"^(python[0-9.]*|py)$", name):
        # The phone is driven by this one, and a build is installed as an effect all the same.
        at = next((i for i, w in enumerate(rest) if re.search(r"(^|[\\/])phone[\\/]use\.py$", w)), None)
        if at is not None and "adb" in rest[at:]:
            sub = _without(rest[rest.index("adb", at) + 1:], {"-s", "-H", "-P", "-t", "-L"})
            return f"adb {sub[0]}" if sub and sub[0].startswith("install") else None
    return None


def _found(text: str) -> str | None:
    try:
        commands = _commands(text)
    except Unclosed:
        return "a command that cannot be read" if _LOOKS_LIKE.search(text) else None
    for words in commands:
        what = _effect(words)
        if what is not None:
            return what
    return None


def refusal(command: str) -> str | None:
    what = _found(command)
    return None if what is None else _REASON.format(what=what)


def settings(python: str, skill: Path, home: Path) -> dict[str, Any]:
    """What <VADGR_HOME>/agent/.claude/settings.json holds."""
    skill, home = Path(skill), Path(home)
    hook, meter, turn = ((skill / part).as_posix() for part in ("effects/hook.py", "supervisor/meter.py", "supervisor/turn.py"))
    return {"hooks": {"PreToolUse": [{"matcher": "|".join(TOOLS), "hooks": [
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
        if tool not in TOOLS:
            return 0
        command = event["tool_input"]["command"]
        if not isinstance(command, str):
            raise TypeError
    except (ValueError, KeyError, TypeError, AttributeError):
        print("the tool-use event cannot be read, so the command is refused", file=sys.stderr)
        return 2
    why = refusal(command)
    if why is None:
        return 0
    print(why, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
