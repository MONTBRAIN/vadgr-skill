"""Setup step 10 on a WSL host: it can make a distribution, run a command in it and remove it. Each cell
of WSL needs one of its own, since this one holds the host's token."""

from __future__ import annotations

import argparse
import shutil
import sys
import uuid
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands.host import owners  # noqa: E402
from commands.clones import remove_tree  # noqa: E402
from commands.probes import Run, run_tool  # noqa: E402
from commands.toolchain import Fetch, download  # noqa: E402
from commands.windows_lock import HOME  # noqa: E402

NAME = "vadgr-admission"             # the one name that is ever removed
ROOT = Fetch("https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/x86_64/alpine-minirootfs-3.25.0-x86_64.tar.gz",
             "{home}/tools/throwaway/root.tar.gz", "2ca566adec81d9e0002c2a50366c3a139236bfc9b5763165fd02809613bab568")
_WHERE = rf"{HOME}\throwaway"          # on the disk of Windows, which `wsl.exe` needs
_CALL_S = 300


def prove(run: Run, fetch: Callable[[Fetch, Path | None], bool], home: Path, folder: Path) -> str | None:
    """Why this host cannot, or nothing. `folder` is `_WHERE` as this distribution names it."""
    def wsl(*args: str) -> tuple[str, str | None]:
        got = run(["wsl.exe", *args], _CALL_S)
        return got.out, None if got.code == 0 else got.why or f"exit {got.code}"

    def removed() -> str | None:
        _, why = wsl("--unregister", NAME)
        if folder.exists():
            remove_tree(folder)
        return why

    if not fetch(ROOT, home):
        return f"the root file system cannot be downloaded: {ROOT.url}"
    removed()                        # one that a run left when it was cut, and most often there is none
    try:
        folder.mkdir(parents=True)
        packed = folder / "root.tar.gz"
        shutil.copyfile(ROOT.path.replace("{home}", str(home)), packed)
        _, why = wsl("--import", NAME, rf"{_WHERE}\disk", rf"{_WHERE}\{packed.name}", "--version", "2")
        if why is None:
            word = uuid.uuid4().hex
            said, why = wsl("-d", NAME, "-u", "root", "--cd", "/", "--", "echo", word)
            why = why or (None if said.strip() == word else "a command in it did not answer")
    finally:
        left = removed()
    return why or (f"{NAME} is not removed: {left}" if left else None)


def main(argv: list[str]) -> int:
    owners("commands/throwaway.py")
    parser = argparse.ArgumentParser(prog="commands/throwaway.py")
    parser.add_argument("--home", required=True, type=Path)
    home, folder = parser.parse_args(argv).home, run_tool(["wslpath", "-u", _WHERE], _CALL_S)
    here = folder.out.strip()
    try:
        # The folder is removed, so nothing but this one will do.
        why = prove(run_tool, download, home, Path(here)) if folder.code == 0 and here.startswith("/") and here.endswith("/vadgr/throwaway") \
            else folder.why or f"no folder for {_WHERE}"
    except OSError as exc:
        why = f"{type(exc).__name__}: {exc.strerror}"
    print(why or "a distribution ran and is gone")
    return 0 if why is None else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
