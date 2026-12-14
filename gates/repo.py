"""The gates that a script decides from a repository, for the exact head of one worktree
. Each result is recorded; one JSON answer on standard output.

    repo.py <gate> --key <worktree key> [--red <commit>] --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import tempfile
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.admission import CELLS, Cell, cells_for, run_cell, scrubbed  # noqa: E402
from commands.clones import remove_tree  # noqa: E402
from commands import machine_lock  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.view import LedgerView  # noqa: E402
from gates.desk import Desk, Refused, Unjudged  # noqa: E402
from ledger import gitcmd  # noqa: E402
from scripts.check_style import is_captured_artifact  # noqa: E402
from supervisor.scan import tailnet  # noqa: E402
from supervisor.snapshot import Worktree  # noqa: E402
from supervisor.worktrees import Registry  # noqa: E402

_TIMEOUT_S, _SCRIPT_S = 600, 900
_BASE = "refs/vadgr-work/base"
_FILES = 100                                     # of one command, whose length Windows limits
PUBLIC = {"vadgr", "vadgr-computer-use"}
# The cells of each gate and repository, by the names of the cells, without the platform that some
# of them end with. This and the registries below are plain literals, which the verifying job reads.
CELL_GATES: dict[tuple[str, str], tuple[str, ...]] = {
    ("suites", "vadgr"): ("vadgr-test", "vadgr-gates"),
    ("suites", "vadgr-computer-use"): ("cua-test", "cua-scientific", "cua-broker", "cua-go"),
    ("suites", "vadgr-mobile"): ("mobile-test",),
    ("lint", "vadgr"): ("vadgr-clippy",),
    ("lint", "vadgr-computer-use"): ("cua-ruff",),
    ("lint", "vadgr-mobile"): ("mobile-analyze",),
    ("format", "vadgr"): ("vadgr-fmt",)}
NONE = {("format", "vadgr-computer-use"): "this repository has no formatter check",
        ("format", "vadgr-mobile"): "this repository has no formatter check"}
_SUBJECT = re.compile(r"\A(feat|fix|docs|test|refactor|perf|build|ci|chore|style|revert)(\([a-z0-9][a-z0-9-]*\))?!?: \S.{0,90}\Z")
_PRIVATE = re.compile(r"vadgr-docs|\bD-\d{1,3}\b|e2e_evidence|\bPLANS\.md\b|\bPROGRESS\.md\b|\bENGINEERING\.md\b|\bphase \d", re.IGNORECASE)
_NO_CODE = re.compile(r"(^|/)(tests?|E2E|docs)/|(^|/)[^/]*\.md$|^\.github/|(^|/)(test_[^/]*|[^/]*_test\.[a-z]+)$")
_TESTS = re.compile(r"(^|/)(tests?|E2E|integration_test)/|(^|/)(test_[^/]*|[^/]*_test\.[a-z]+)$")


@dataclass(frozen=True)
class Context:
    home: Path
    worktree: Worktree
    base: str
    head: str
    red: str | None

    @property
    def tree(self) -> Path:
        return Path(self.worktree.path)

    def git(self, *args: str, check: bool = True) -> str:
        return gitcmd.run(self.tree, *args, timeout=_TIMEOUT_S, check=check).stdout.strip()

    def changed(self, old: str | None = None, new: str | None = None) -> list[str]:
        return [n for n in self.git("diff", "--name-only", "-z", "--no-renames", old or self.base, new or self.head).split("\0") if n]


# -- the gates ----------------------------------------------------------------------

def subject_problem(subject: str) -> str | None:
    if not subject.isascii() or not _SUBJECT.match(subject):
        return f"{subject!r} is not a conventional subject"
    return None


def _commits(c: Context) -> str:
    for line in c.git("log", "--format=%H%x00%P%x00%s", f"{c.base}..{c.head}").split("\n"):
        commit, parents, subject = line.split("\0")
        if len(parents.split()) != 1:
            raise Refused(f"{commit[:8]} is a merge")
        why = subject_problem(subject)
        if why is not None:
            raise Refused(why)
    return ""


# Isolated, with the judge's own folder after the standard library: a module of
# that folder still imports, and a scripts/json.py of the head replaces nothing.
_BOOT = ("import runpy, sys; folder, judge = sys.argv[1], sys.argv[2]; sys.path.append(folder); "
         "sys.argv = sys.argv[2:]; runpy.run_path(judge, run_name='__main__')")


def script(path: Path, tree: Path, *args: str) -> tuple[int | None, str]:
    """Its exit code, which is none when it gave no answer. One that is not there is the
    interpreter's own refusal."""
    if not Path(path).is_file():
        return 2, f"can't open file {path}: no such file"
    # Bytecode is read only from a fresh empty folder, so no __pycache__ the head commits
    # beside a module is ever read; -B writes none. This process removes it, however the judge ends.
    with tempfile.TemporaryDirectory(prefix="vadgr-bytecode-") as cache:
        call = run_tool([sys.executable, "-I", "-B", "-X", f"pycache_prefix={cache}", "-c", _BOOT, str(Path(path).parent),
                         str(path), *args], _SCRIPT_S, cwd=str(tree))
    return call.code, (call.out.strip() or call.why)[-600:]


def judged_by(tree: Path, judge: str) -> set[str]:
    """The judge and every file that can stand for a module it imports from its own
    folder: the source, a compiled or native file of that name, a package, and the
    folder's __pycache__. A head that changes any of them changes what judges it."""
    folder = judge.rpartition("/")[0]
    found = {judge, f"{folder}/__pycache__/"}
    try:
        source = ast.parse((tree / judge).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return found
    for node in ast.walk(source):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] \
            if isinstance(node, ast.ImportFrom) else []
        for name in names:
            top = name.removeprefix(f"{folder}.").split(".")[0] if name else ""
            if top:
                found.update({f"{folder}/{top}.*", f"{folder}/{top}/"})
    return found


def changes_its_judge(changed: list[str], judges: set[str]) -> str | None:
    def covers(judge: str, name: str) -> bool:
        # A file system that ignores case checks out Scripts/x.py over scripts/x.py.
        judge, name = judge.casefold(), name.casefold()
        if judge.endswith("/"):
            return name.startswith(judge)
        if judge.endswith(".*"):
            return name.startswith(judge[:-1])
        return name == judge

    hit = next((n for n in changed for j in judges if covers(j, n)), None)
    return hit


def _prose(c: Context) -> list[str]:
    """The changed files that a person wrote. A picture has no words, and a capture stays as it was, in a private repository."""
    public = c.worktree.repo in PUBLIC
    return [n for n in c.changed() if (c.tree / n).is_file() and (public or not is_captured_artifact(Path(n))) and b"\0" not in (c.tree / n).read_bytes()]


def _passes(c: Context, judge: Path, names: list[str], *first: str) -> None:
    for at in range(0, len(names) or 1, _FILES):
        code, said = script(judge, c.tree, *first, *names[at:at + _FILES])
        if code != 0:
            raise Refused(said)


def _own_script(name: str, files: bool = False) -> Callable[[Context], str]:
    def gate(c: Context) -> str:
        judge = f"scripts/{name}.py"
        hit = changes_its_judge(c.changed(), judged_by(c.tree, judge))
        if hit is not None:
            raise Refused(f"the head changes {hit}, which judges it")
        _passes(c, c.tree / judge, _prose(c) if files else [], "--git-range", f"{c.base}..{c.head}")
        return ""
    return gate


def _style(c: Context) -> str:
    judge = c.home / "skill" / "scripts" / "check_style.py"
    names = _prose(c)
    if names:
        _passes(c, judge, names)
    return ""


def _changelog(c: Context) -> str:
    changed = c.changed()
    code = [n for n in changed if not _NO_CODE.search(n)]
    if code and "CHANGELOG.md" not in changed:
        raise Refused(f"{code[0]} changed and CHANGELOG.md did not")
    return ""


def held(*places: tuple[Path, str]) -> Callable[[str], bool]:
    """Whether a commit of one of those clones holds that word."""
    return lambda one: any(gitcmd.run(clone, "grep", "-q", "-w", "-F", "-e", one, commit, timeout=_TIMEOUT_S, check=False).returncode == 0
                           for clone, commit in places)


def _no_machine(c: Context) -> None:
    """A machine of a tailnet is not named, in a private repository too, unless it was there before.
    A private one may also quote what a product holds, as the output of its tests does."""
    places = [(c.tree, c.base)]
    if c.worktree.repo not in PUBLIC:
        places += [(clone, _BASE) for clone in (c.home / "repos" / name for name in {name for _, name in CELL_GATES}) if clone.is_dir()]
    texts = [(n, (c.tree / n).read_bytes()) for n in c.changed() if (c.tree / n).is_file()]
    for name, data in [("a file name", "\n".join(n for n, _ in texts).encode()), *texts, ("a commit message", c.git("log", "--format=%B", f"{c.base}..{c.head}").encode())]:
        if tailnet(data, held(*places)) is not None:
            raise Refused(f"{name} names a machine of a tailnet: write <tailnet address>")


def _public_text(c: Context) -> str:
    _no_machine(c)
    if c.worktree.repo not in PUBLIC:
        return "a private repository"
    wide = next((n for n in c.changed() if (c.tree / n).is_file() and (c.tree / n).read_bytes()[:2] in (BOM_UTF16_LE, BOM_UTF16_BE)), None)
    if wide is not None:
        raise Refused(f"{wide} is UTF-16, which no check reads: write UTF-8")
    name, in_header = "", False
    for line in c.git("diff", "--unified=0", "--no-color", "--no-renames", c.base, c.head).split("\n"):
        # A file's header lines come between "diff --git" and its first "@@"; after that a
        # line that starts with "+++" or "---" is an added or a removed line.
        if line.startswith("diff --git "):
            in_header = True
        elif line.startswith("@@"):
            in_header = False
        elif in_header:
            if line.startswith("+++ "):
                name = line[6:]
        elif line.startswith("+") and _PRIVATE.search(line[1:]):
            raise Refused(f"{name} names what is private: {line[1:].strip()[:120]}")
    for line in c.git("log", "--format=%B", f"{c.base}..{c.head}").splitlines():
        if _PRIVATE.search(line):
            raise Refused(f"a commit message names what is private: {line.strip()[:120]}")
    return ""


# What a build keeps between two runs. It is ignored by every judgement of a commit.
_CACHES = ("target", ".admission", "build", ".dart_tool", ".gradle")


def judged(c: Context, commit: str) -> Path:
    return exact_tree(c.home / "repos" / c.worktree.repo, c.home / "judged" / c.worktree.repo, commit)


def exact_tree(clone: Path, tree: Path, commit: str) -> Path:
    """A tree of the gates' own at exactly that commit, so that what a cell leaves is
    never in the item's worktree, nor in its snapshots."""
    def git(where: Path, *args: str, check: bool = True):
        return gitcmd.run(where, *args, timeout=_TIMEOUT_S, check=check)

    # A tree whose .git names no worktree of the clone, as after the clone was made
    # again, is made again too.
    if not (tree / ".git").exists() or git(tree, "rev-parse", "--git-dir", check=False).returncode != 0:
        if tree.exists():
            remove_tree(tree)
        git(clone, "worktree", "prune")
        tree.parent.mkdir(parents=True, exist_ok=True)
        git(clone, "worktree", "add", "-q", "--detach", str(tree), commit)
    git(tree, "checkout", "-q", "-f", "--detach", commit)
    git(tree, "clean", "-q", "-ffdx", *(part for name in _CACHES for part in ("-e", f"/{name}")))
    return tree


def cell_platform() -> str:
    return host_platform()


def _selected(names: tuple[str, ...], platform: str) -> list[Cell]:
    found = [cell for cell in cells_for(platform) if cell.id in names or cell.id.removesuffix(f"-{platform}") in names]
    if not found:
        # Nothing that ran is not the same as nothing wrong.
        raise Refused(f"no cell of this gate runs on {platform}")
    return found


def _run(c: Context, names: tuple[str, ...], head: str) -> list[tuple[str, str]]:
    """Each cell that did not pass, with the needs of every cell run first. Under the
    machine lock: the cells build, and two gates at once would check out and clean the
    one judged tree under each other. A held lock is an unread answer, never a wait."""
    platform = cell_platform()
    selected = _selected(names, platform)
    lock = machine_lock.MachineLock(c.home, machine_lock.Holder(
        host_id="", session="gates", cell=",".join(names),
        started_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), pid=os.getpid()))
    if not lock.acquire(timeout_s=0):
        holder = machine_lock.read_holder(c.home)
        # No answer about the head, so nothing is recorded for it.
        raise Unjudged("another heavy cell holds the machine lock" + (f": {holder.cell}" if holder else ""))
    try:
        return _run_held(c, names, head, selected, platform)
    finally:
        lock.release()


def _run_held(c: Context, names: tuple[str, ...], head: str, selected: list[Cell], platform: str) -> list[tuple[str, str]]:
    tree = judged(c, head)
    by_id, env = {cell.id: cell for cell in CELLS}, scrubbed(os.environ, platform, c.home)
    done: dict[str, str] = {}

    def one(cell: Cell) -> str:
        if cell.id not in done:
            waits = [n for n in cell.needs if one(by_id[n]) != "pass"]
            if waits:
                done[cell.id] = f"needs {waits[0]}"
            else:
                log = c.home / "logs" / "gates" / f"{cell.id}.log"
                got = run_cell(cell, tree, log, env, head=head, home=c.home)
                done[cell.id] = "pass" if got.result == "pass" else f"{got.result} {got.why}".strip()
        return done[cell.id]

    return [(cell.id, said) for cell in selected for said in [one(cell)] if said != "pass"]


def _cells(gate: str) -> Callable[[Context], str]:
    def run(c: Context) -> str:
        names = CELL_GATES.get((gate, c.worktree.repo))
        if names is None:
            none = NONE.get((gate, c.worktree.repo))
            if none is None:
                raise Refused(f"{c.worktree.repo} has no {gate} and none is stated")
            return none
        failed = _run(c, names, c.head)
        if failed:
            raise Refused("; ".join(f"{name}: {said}" for name, said in failed))
        return ""
    return run


_SUITE_FAILED = re.compile(r"fail exit [1-9][0-9]*$")


def _negative_proof(c: Context) -> str:
    if not [n for n in c.changed() if not _NO_CODE.search(n)]:
        return "no code changed"
    names = CELL_GATES.get(("suites", c.worktree.repo), ())
    of_this = c.git("rev-list", f"{c.base}..{c.head}").split()
    if c.red is None or c.red not in of_this:
        raise Refused("name a commit of this change that only the rest of the change makes green")
    if not [n for n in c.changed(f"{c.red}^", c.red) if _TESTS.search(n)]:
        raise Refused(f"{c.red[:8]} changes no test")
    failed = _run(c, names, c.head)
    if failed:
        raise Refused("the head is red: " + "; ".join(f"{name}: {said}" for name, said in failed))
    red = _run(c, names, c.red)
    # Red means a suite ran and failed. A timeout, a missing tool or a run that never began
    # proves nothing either way.
    if not any(_SUITE_FAILED.match(said) for _, said in red):
        if not red:
            raise Refused(f"the suite passes at {c.red[:8]}, so it proves nothing")
        raise Refused(f"no suite ran and failed at {c.red[:8]}, so it proves nothing")
    return ""


GATES: dict[str, Callable[[Context], str]] = {
    "suites": _cells("suites"), "lint": _cells("lint"), "format": _cells("format"),
    "secrets": _own_script("check_no_secrets"), "attribution": _own_script("check_no_ai_attribution", files=True),
    "readme": _own_script("check_readme_touched"), "style": _style, "commits": _commits, "changelog": _changelog,
    "public-text": _public_text, "negative-proof": _negative_proof}


# -- what is judged, and the record ----------------------------------------------------

def context(desk: Desk, key: str, red: str | None, merged: bool = False) -> Context:
    found = [w for w in Registry(desk.home).read() if w.key == key]
    if not found:
        raise Unjudged(f"{key} is not a worktree of this host")
    worktree, tree = found[0], Path(found[0].path)
    desk.refresh()
    desk.mine(worktree.item, worktree.epoch)

    def git(*args: str) -> str:
        return gitcmd.run(tree, *args, timeout=_TIMEOUT_S).stdout.strip()

    if git("status", "--porcelain"):
        raise Unjudged("the worktree is not exactly a commit")
    # git status says nothing of a file flagged assume-unchanged or skip-worktree.
    flagged = [line[2:] for line in git("ls-files", "-v").splitlines() if not line.startswith("H ")]
    if flagged:
        raise Unjudged(f"the worktree is not exactly a commit: git is told to ignore {flagged[0]}")
    remote = "upstream" if "upstream" in git("remote").split() else "origin"
    git("fetch", "-q", "--no-tags", "--refmap=", remote, f"+HEAD:{_BASE}")
    head, base = git("rev-parse", "HEAD"), git("merge-base", "HEAD", _BASE)
    if head == base and not merged:
        raise Unjudged("there is nothing new to judge")
    return Context(desk.home, worktree, base, head, red)


def judge(argv: list[str], prog: str, gates_of: Callable[[LedgerView], dict[str, Callable[[Context], str]]], names: list[str],
          merged: bool = False) -> int:
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("gate", choices=names)
    parser.add_argument("--home", type=Path, default=H.default_home())
    for name in ("key", "nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--red")
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        c = context(desk, args.key, args.red, merged)
        got = desk.judged(c.worktree.item, c.worktree.epoch, args.gate, c.head, lambda: gates_of(desk.view)[args.gate](c))
    except (Unjudged, ValueError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] == "pass" else 1


def main(argv: list[str]) -> int:
    return judge(argv, "gates/repo.py", lambda view: GATES, sorted(GATES))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
