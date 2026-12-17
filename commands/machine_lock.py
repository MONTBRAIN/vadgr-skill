"""The machine lock: one heavy cell at a time on one machine."""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from commands import windows_lock

LOCK_FILE = "machine.lock"
HOLDER_FILE = "machine.holder"
_PLATFORMS = {"windows", "wsl", "linux", "macos"}
_FILE_RETRY_S = 2.0


def _platform_of(system: str, kernel: str) -> str:
    if system == "win32":
        return "windows"
    if system == "darwin":
        return "macos"
    if system.startswith("linux"):
        return "wsl" if "microsoft" in kernel.lower() else "linux"
    raise ValueError(f"{system} is not a supported system")


def host_platform() -> str:
    kernel = os.uname().release if hasattr(os, "uname") else ""
    return _platform_of(sys.platform, kernel)


@dataclass(frozen=True)
class Holder:
    host_id: str
    session: str
    cell: str
    started_at: str
    pid: int


def read_holder(home: Path, platform: str | None = None) -> Holder | None:
    try:
        if (platform or host_platform()) == "wsl":
            text = windows_lock.holder()
        else:
            text = (Path(home) / HOLDER_FILE).read_text(encoding="utf-8")
        obj = json.loads(text)
    except (OSError, ValueError):
        return None
    if not isinstance(obj, dict) or type(obj.get("pid")) is not int:
        return None
    texts = ("host_id", "session", "cell", "started_at")
    if not all(isinstance(obj.get(k), str) for k in texts):
        return None
    return Holder(pid=obj["pid"], **{k: obj[k] for k in texts})


# -- the operating-system lock ----------------------------------------------

def open_exclusive(path: Path, platform: str, shared: bool = False) -> Any:
    """The open lock handle, or None while another handle holds it. `shared`: on POSIX another account
    opens it too, which a lock needs no write for; any other lock is this account's alone."""
    if platform == "windows":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        read_write, open_always, normal = 0xC0000000, 4, 0x80
        # Share mode 0 is the lock. No security attributes means no child
        # process inherits the handle.
        handle = create(str(path), read_write, 0, None, open_always, normal, None)
        if handle != wintypes.HANDLE(-1).value:
            return handle
        error = ctypes.get_last_error()
        if error == 32:  # ERROR_SHARING_VIOLATION
            return None
        raise ctypes.WinError(error)

    import fcntl

    fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644) if shared else os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if shared and os.fstat(fd).st_uid == os.getuid():
            os.fchmod(fd, 0o644)                 # whatever the umask: the other account reads it
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def close_handle(handle: Any, platform: str) -> None:
    if platform == "windows":
        import ctypes
        from ctypes import wintypes

        close = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
        close.argtypes = [wintypes.HANDLE]
        if not close(handle):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.close(handle)


# -- the holder file ---------------------------------------------------------

def _retried(action: Callable[[], None]) -> None:
    """On Windows a reader that has the file open makes a replace or a delete
    fail, and the reader closes it at once."""
    deadline = time.monotonic() + _FILE_RETRY_S
    while True:
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _text(holder: Holder) -> str:
    return json.dumps(asdict(holder))


def _write_holder(home: Path, holder: Holder) -> None:
    tmp = home / (HOLDER_FILE + ".tmp")
    tmp.write_text(_text(holder) + "\n", encoding="utf-8", newline="\n")
    _retried(lambda: os.replace(tmp, home / HOLDER_FILE))


def _remove_holder(home: Path) -> None:
    _retried(lambda: (home / HOLDER_FILE).unlink(missing_ok=True))


class MachineLock:
    """On a WSL host it is the lock of its Windows machine, and `home` is not used."""

    def __init__(
        self,
        home: Path,
        holder: Holder,
        *,
        platform: str | None = None,
        poll_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.platform = platform or host_platform()
        if self.platform not in _PLATFORMS:
            raise ValueError(f"{self.platform} is not a known platform")
        self.home = Path(home)
        self.holder = holder
        self.poll_s = poll_s
        self._sleep = sleep
        self._monotonic = monotonic
        self._handle: Any = None

    def _take(self) -> Any:
        if self.platform == "wsl":
            return windows_lock.take(_text(self.holder))
        self.home.mkdir(parents=True, exist_ok=True)
        handle = open_exclusive(self.home / LOCK_FILE, self.platform)
        if handle is not None:
            try:
                _write_holder(self.home, self.holder)
            except BaseException:
                close_handle(handle, self.platform)
                raise
        return handle

    def acquire(self, timeout_s: float | None = None) -> bool:
        if self._handle is not None:
            raise RuntimeError("this lock is already held")
        start = self._monotonic()
        while True:
            self._handle = self._take()
            if self._handle is not None:
                return True
            wait = self.poll_s
            if timeout_s is not None:
                left = timeout_s - (self._monotonic() - start)
                if left <= 0:
                    return False
                wait = min(wait, left)
            self._sleep(wait)

    def held(self) -> bool:
        """A native lock stays until its release. The process that keeps that of Windows can end."""
        return self._handle is not None and (self.platform != "wsl" or windows_lock.held(self._handle))

    def release(self) -> None:
        if self._handle is None:
            raise RuntimeError("this lock is not held")
        handle, self._handle = self._handle, None
        if self.platform == "wsl":
            return windows_lock.release(handle)
        try:
            _remove_holder(self.home)
        except OSError:
            # The file is advice; keeping the lock for it would stop the machine.
            pass
        finally:
            close_handle(handle, self.platform)

    def __enter__(self) -> "MachineLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
