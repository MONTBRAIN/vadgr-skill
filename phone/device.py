"""What the two phone effects read and make."""

from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
import sys
from pathlib import Path
from typing import Callable

from supervisor.state import State

_DEVICE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,99}\Z")
_PACKAGE = re.compile(r"\A[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\Z")
_SHA, _REQUEST = re.compile(r"\A[0-9a-f]{64}\Z"), re.compile(r"\A[0-9a-f]{32}\Z")
_CODE = re.compile(r"\A[0-9A-Z]{6,12}\Z")
USE = Path(__file__).resolve().parent / "use.py"


class Unknown(Exception):
    pass


class Device:
    def __init__(self, home: Path, adb: Callable[..., tuple[int, str] | None], credentials: list[str] | None = None):
        self._home, self._adb, self._credentials = Path(home), adb, credentials or []

    @staticmethod
    def checked(device: str, package: str | None = None) -> None:
        if not _DEVICE.match(device) or (package is not None and not _PACKAGE.match(package)):
            raise ValueError("that is no device or no package")

    def _read(self, device: str, *args: str) -> str:
        got = self._adb("-s", device, "shell", *args)
        if got is None or got[0] != 0:
            raise Unknown(f"{' '.join(args[:2])} gave no answer")
        return got[1]

    def installed(self, device: str, package: str) -> str | None:
        """The hash of the installed file, None when the package is not there."""
        got = self._adb("-s", device, "shell", "pm", "path", package)
        # Android's pm path says nothing and ends 1 for a package that is not there; a phone that
        # is not reached ends 1 too, so it is asked whether it answers.
        if got is not None and got[0] == 1 and not got[1].strip() and self._reached(device):
            return None
        if got is None or got[0] != 0:
            raise Unknown("pm path gave no answer")
        said = got[1].strip()
        if not said:
            return None
        path = said.splitlines()[0].removeprefix("package:")
        found = self._read(device, "sha256sum", path).split()
        if not found or not _SHA.match(found[0]):
            raise Unknown("the installed file cannot be read back")
        return found[0]

    def _reached(self, device: str) -> bool:
        got = self._adb("-s", device, "shell", "echo", "reached")
        return got is not None and got[0] == 0 and got[1].strip() == "reached"

    def apk(self, sha: str) -> Path:
        path = self._home / "artifacts" / "phone" / f"{sha}.apk"
        if not _SHA.match(sha) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            raise ValueError("there is no build of that hash here")
        return path

    def _asked(self, request: str) -> dict:
        obj = State(self._home).read(f"pairing/{request}") if _REQUEST.match(request) else None
        if obj is None or not isinstance(obj.get("code"), str) or not isinstance(obj.get("database"), str) or type(obj.get("before")) is not int:
            raise Unknown("the pairing request cannot be read")
        return obj

    def consumed(self, request: str) -> bool:
        """By the daemon's own record: a phone more than there was."""
        asked = self._asked(request)
        try:
            with contextlib.closing(sqlite3.connect(Path(asked["database"]).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
                return db.execute("SELECT count(*) FROM devices").fetchone()[0] > asked["before"]
        except sqlite3.Error as exc:
            raise Unknown(f"the daemon's record cannot be read: {exc}") from exc

    def code(self, request: str) -> str:
        try:
            code = self._asked(request)["code"]
        except Unknown as exc:
            raise ValueError(str(exc)) from exc
        if not _CODE.match(code):
            raise ValueError("that is no pairing code")
        return code

    def command(self, device: str, *args: str) -> list[str]:
        return [sys.executable, "-B", str(USE), *self._credentials, "adb", "-s", device, *args]
