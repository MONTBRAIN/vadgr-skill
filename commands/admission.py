"""Setup step 10: the suites and builds of the products, as one table, run in a
worktree of each upstream's own head."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from commands import clones, toolchain
from commands.procs import Tree
from ledger import gitcmd

_GIT_TIMEOUT_S = 600
NATIVE = ("windows", "linux", "macos")


@dataclass(frozen=True)
class Cell:
    id: str
    product: str
    platforms: tuple[str, ...]
    command: list[str]
    proof: str | None = None        # what shows that something ran, counted
    makes: str | None = None        # a file the cell must create, as a pattern
    prepares: bool = False          # its exit code is the whole result
    silent: bool = False            # a check that says nothing when it is right
    needs_file: str | None = None   # the product's script that it waits for
    cwd: str = "."
    timeout_s: int = 3600
    needs: tuple[str, ...] = ()
    select: Callable[[Path], list[str]] | None = None


@dataclass(frozen=True)
class Outcome:
    id: str
    result: str                     # pass, fail, blocked, or absent: the product does not have it yet
    why: str = ""
    head: str = ""
    seconds: int = 0
    count: int = 0


def mobile_tests(tree: Path) -> list[str]:
    """Every test but the golden comparisons, which only Linux CI judges."""
    files = [p.relative_to(tree).as_posix() for p in (tree / "test").rglob("*_test.dart")]
    return sorted(f for f in files if not f.startswith("test/golden/"))


def _python_cells(product: str, prefix: str, install: list[str]) -> tuple[Cell, ...]:
    """A virtual environment of the product's own."""
    cells = []
    for platform, base, inside in (("windows", "python", "Scripts/python.exe"), ("linux", "python3", "bin/python"),
                                   ("macos", "/opt/homebrew/bin/python3.12", "bin/python")):
        python = "{tree}/.admission/" + inside
        cells.append(Cell(f"{prefix}-venv-{platform}", product, (platform,), [base, "-m", "venv", "{tree}/.admission"],
                          prepares=True, timeout_s=600))
        cells.append(Cell(f"{prefix}-install-{platform}", product, (platform,),
                          [python, "-m", "pip", "install", "-q", *install], prepares=True, timeout_s=3600,
                          needs=(f"{prefix}-venv-{platform}",)))
    return tuple(cells)


def _python(prefix: str, product: str, name: str, platforms: tuple[str, ...], args: list[str], **kwargs) -> tuple[Cell, ...]:
    inside = {"windows": "Scripts/python.exe", "linux": "bin/python", "macos": "bin/python"}
    return tuple(Cell(f"{name}-{p}", product, (p,), ["{tree}/.admission/" + inside[p], *args],
                      needs=(f"{prefix}-install-{p}",), **kwargs) for p in platforms)


_PYTEST = r"\b(\d+) passed"
_CUA, _MOBILE = "vadgr-computer-use", "vadgr-mobile"
_FLUTTER = {"windows": "{home}/tools/flutter/bin/flutter.bat", "linux": "{home}/tools/flutter/bin/flutter",
            "macos": "{home}/tools/flutter/bin/flutter"}


def _flutter(name: str, args: list[str], **kwargs) -> tuple[Cell, ...]:
    return tuple(Cell(f"{name}-{p}", _MOBILE, (p,), [_FLUTTER[p], *args],
                      **{**kwargs, "needs": tuple(f"{n}-{p}" for n in kwargs.get("needs", ()))}) for p in NATIVE)


CELLS: tuple[Cell, ...] = (
    Cell("vadgr-build", "vadgr", NATIVE, ["cargo", "build", "--locked", "--release", "--bin", "vadgr"],
         makes="target/release/vadgr*", timeout_s=7200),
    Cell("vadgr-test", "vadgr", NATIVE, ["cargo", "test", "--locked"], proof=r"test result: ok\. (\d+) passed",
         timeout_s=7200),
    Cell("vadgr-clippy", "vadgr", NATIVE, ["cargo", "clippy", "--locked", "--all-targets", "--all-features", "--",
                                           "-D", "warnings"], proof=r"Finished `dev`", timeout_s=7200),
    Cell("vadgr-fmt", "vadgr", NATIVE, ["cargo", "fmt", "--all", "--", "--check"], silent=True, timeout_s=600),
    *_python_cells("vadgr", "vadgr", ["pytest"]),
    *_python("vadgr", "vadgr", "vadgr-gates", NATIVE, ["-m", "pytest", "scripts/tests", "-q"], proof=_PYTEST),
    *(Cell(f"vadgr-package-{p}", "vadgr", (p,), [], needs_file=f"packaging/{p}/build.{'ps1' if p == 'windows' else 'sh'}") for p in NATIVE),
    Cell("wsl-archive", "vadgr", ("wsl",), [], needs_file="packaging/wsl/build.sh"),
    Cell("wsl-throwaway", "", ("wsl",), ["python3", "-B", str(Path(__file__).with_name("throwaway.py")), "--home", "{home}"],
         proof="^a distribution ran and is gone$"),
    *_python_cells(_CUA, "cua", [".[dev]", "build"]),
    *_python("cua", _CUA, "cua-wheel", NATIVE, ["-m", "build", "--wheel", "--outdir", "{tree}/dist"], makes="dist/*.whl"),
    *_python("cua", _CUA, "cua-scientific", ("windows", "linux"), ["-m", "pytest", "scripts/scientific_tests", "-q"],
             proof=_PYTEST),
    # The version that its CI pins, so that both judge alike.
    *_python("cua", _CUA, "cua-ruff-install", NATIVE, ["-m", "pip", "install", "-q", "ruff==0.16.0"], prepares=True, timeout_s=600),
    *(Cell(f"cua-ruff-{p}", _CUA, (p,), ["{tree}/.admission/" + inside, "-m", "ruff", "check", "computer_use"],
           proof=r"All checks passed!", needs=(f"cua-ruff-install-{p}",), timeout_s=600)
      for p, inside in (("windows", "Scripts/python.exe"), ("linux", "bin/python"), ("macos", "bin/python"))),
    *_python("cua", _CUA, "cua-test", ("linux", "macos"), ["-m", "pytest", "computer_use/tests", "-q"], proof=_PYTEST),
    *_python("cua", _CUA, "cua-broker", ("windows",), ["scripts/smoke_windows_broker.py"],
             proof=r"Windows broker clean smoke passed"),
    Cell("cua-go", _CUA, ("linux",), ["go", "test", "-count=1", "-v", "./..."], proof=r"--- PASS",
         cwd="computer_use/browser/winhost"),
    *_flutter("mobile-get", ["pub", "get"], prepares=True),
    *_flutter("mobile-analyze", ["analyze"], proof=r"No issues found!", needs=("mobile-get",)),
    *_flutter("mobile-test", ["test"], proof=r"\+(\d+)(?: ~\d+)?: All tests passed!", needs=("mobile-get",),
              select=mobile_tests),
    *_flutter("mobile-apk", ["build", "apk", "--debug"], makes="build/app/outputs/flutter-apk/app-debug.apk",
              needs=("mobile-get",), timeout_s=7200),
)


def cells_for(platform: str) -> list[Cell]:
    return [c for c in CELLS if platform in c.platforms]


# -- the environment -----------------------------------------------------------

# An allow list: a deny list misses the next token somebody adds.
_ALLOWED = {
    "windows": ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE",
                "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "ALLUSERSPROFILE", "PUBLIC",
                "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "USERNAME", "USERDOMAIN", "COMPUTERNAME",
                "JAVA_HOME", "RUSTUP_HOME", "CARGO_HOME"),
    "posix": ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TMPDIR", "DISPLAY", "WAYLAND_DISPLAY",
              "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE", "DBUS_SESSION_BUS_ADDRESS", "JAVA_HOME", "RUSTUP_HOME",
              "CARGO_HOME"),
}


def scrubbed(environ: Mapping[str, str], platform: str, home: Path) -> dict[str, str]:
    windows = platform == "windows"
    given = {k.upper() if windows else k: v for k, v in environ.items()}
    env = {k: given[k] for k in _ALLOWED["windows" if windows else "posix"] if k in given}
    folders = [*toolchain.bin_folders(platform, home), *([given["PATH"]] if given.get("PATH") else [])]
    env["PATH"] = (";" if windows else ":").join(folders)
    env["RUSTUP_TOOLCHAIN"] = toolchain.RUST
    env["ANDROID_HOME"] = f"{home.as_posix()}/tools/android-sdk"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONUTF8"] = "1"
    return env


# -- one cell --------------------------------------------------------------------

def _made(tree: Path, pattern: str) -> dict[Path, tuple[int, int]]:
    return {p: (s.st_mtime_ns, s.st_size) for p in tree.glob(pattern) if p.is_file() and (s := p.stat()).st_size}


def _count(pattern: str, text: str) -> int:
    found = re.findall(pattern, text, re.MULTILINE)
    return sum(int(f) for f in found) if re.compile(pattern).groups else len(found)


def run_cell(cell: Cell, tree: Path, log: Path, env: dict[str, str], *, head: str, home: Path | None = None) -> Outcome:
    start = time.monotonic()

    def outcome(result: str, why: str = "", count: int = 0) -> Outcome:
        return Outcome(cell.id, result, why, head, int(time.monotonic() - start), count)

    command = [p.replace("{tree}", tree.as_posix()).replace("{home}", (home or tree).as_posix()) for p in cell.command]
    if cell.select is not None:
        command += cell.select(tree)
    tool = shutil.which(command[0], path=env.get("PATH"))
    if tool is None:
        return outcome("fail", f"{command[0]} is not installed")
    before = _made(tree, cell.makes) if cell.makes else {}
    log.parent.mkdir(parents=True, exist_ok=True)
    late = False
    with open(log, "wb") as out:
        try:
            running = Tree([tool, *command[1:]], cwd=tree / cell.cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                           stderr=subprocess.STDOUT)
        except OSError as exc:
            return outcome("fail", f"{command[0]} did not start: {exc.strerror}")
        try:
            code = running.process.wait(timeout=cell.timeout_s)
        except subprocess.TimeoutExpired:
            late, code = True, -1
        finally:
            running.end()
    if late:
        return outcome("fail", f"past its time limit of {cell.timeout_s} s")
    if code != 0:
        return outcome("fail", f"exit {code}")
    if cell.makes:
        after = _made(tree, cell.makes)
        if not any(before.get(p) != s for p, s in after.items()):
            return outcome("fail", f"made no {cell.makes}")
    if cell.proof:
        count = _count(cell.proof, log.read_bytes().decode("utf-8", "replace"))
        if count < 1:
            return outcome("fail", "exit 0 with no proof that anything ran")
        return outcome("pass", count=count)
    return outcome("pass")


# -- the worktrees and the whole test ---------------------------------------------

def _worktree(work: clones.Work, product: str) -> tuple[Path, str]:
    """A detached worktree of the upstream's own head, fetched now."""
    repo, tree = work.home / "repos" / product, work.home / "worktrees" / f"admission-{product}"

    def git(*args: str, check: bool = True) -> str:
        return gitcmd.run(repo, *args, timeout=_GIT_TIMEOUT_S, check=check).stdout.strip()

    git("fetch", "-q", "--no-write-fetch-head", "--no-tags", "--refmap=", "upstream", "+HEAD:refs/vadgr/admission")
    head = git("rev-parse", "refs/vadgr/admission")
    git("worktree", "remove", "--force", "--force", str(tree), check=False)
    if tree.exists():
        clones.remove_tree(tree)
    git("worktree", "prune")
    tree.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-q", "--detach", str(tree), head)
    return tree, head


def admit(work: clones.Work, platform: str, products: list[str]) -> list[Outcome]:
    env = scrubbed(os.environ, platform, work.home)
    trees: dict[str, tuple[Path, str] | str] = {}
    results: dict[str, Outcome] = {}
    names = {clones.name_of(p) for p in products}
    for cell in cells_for(platform):
        waits = [n for n in cell.needs if results[n].result != "pass"]
        if waits:
            results[cell.id] = Outcome(cell.id, "blocked", f"needs {waits[0]}")
            continue
        if cell.product not in trees:
            if not cell.product:
                trees[cell.product] = work.home, ""
            elif cell.product not in names:
                trees[cell.product] = f"{cell.product} is not a product of the settings record"
            else:
                try:
                    trees[cell.product] = _worktree(work, cell.product)
                except (gitcmd.GitError, OSError) as exc:
                    trees[cell.product] = f"the upstream of {cell.product} cannot be checked out: {exc}"
        tree = trees[cell.product]
        if isinstance(tree, str):
            results[cell.id] = Outcome(cell.id, "fail", tree)
            continue
        if cell.needs_file:
            there = (tree[0] / cell.needs_file).is_file()
            results[cell.id] = Outcome(cell.id, "blocked" if there else "absent", f"the default branch has {cell.needs_file}, and no row here runs it"
                                       if there else f"the default branch has no {cell.needs_file} yet", tree[1])
            continue
        log = work.home / "logs" / "admission" / f"{cell.id}.log"
        results[cell.id] = run_cell(cell, tree[0], log, env, head=tree[1], home=work.home)
    return list(results.values())
