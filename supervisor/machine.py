"""The boot id, and the identity of a process that a recycled id cannot fake."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from commands import probes

_TIMEOUT_S = 20
_PROC_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def boot_id(platform: str, *, run: probes.Run = probes.run_tool, proc: Path = _PROC_BOOT_ID) -> str | None:
    """The system's own, never a computed time, which a clock step moves."""
    if platform in ("linux", "wsl"):
        try:
            return proc.read_text(encoding="ascii").strip() or None
        except (OSError, UnicodeDecodeError):
            return None
    if platform == "macos":
        call = run(["sysctl", "-n", "kern.bootsessionuuid"], _TIMEOUT_S)
        return (call.out.strip() or None) if call.code == 0 else None
    if platform == "windows":
        import winreg
        path = r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                return str(winreg.QueryValueEx(key, "BootId")[0])
        except OSError:
            return None
    raise ValueError(f"{platform} is not a known platform")


def _windows_started(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    query_and_wait, still_running = 0x1000 | 0x100000, 258
    handle = kernel32.OpenProcess(query_and_wait, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: no such process
            return None
        raise ctypes.WinError(error)
    try:
        # An ended process keeps its object while anybody holds a handle.
        if kernel32.WaitForSingleObject(handle, 0) != still_running:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def _linux_started(pid: int) -> str | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    # The name is in brackets and may hold any character, so read after the last.
    fields = text.rpartition(")")[2].split()
    return None if fields[0] in ("Z", "X", "x") else fields[19]


def _macos_started(pid: int) -> str | None:
    # ps writes the time in the language and the time zone of who asks, and launchd has others than a terminal.
    call = probes.run_tool(["/usr/bin/env", "LC_ALL=C", "TZ=UTC", "ps", "-o", "stat=,lstart=", "-p", str(pid)], _TIMEOUT_S)
    if call.code is None:
        raise OSError(call.why)
    state, _, started = call.out.strip().partition(" ")
    return None if not state or state.startswith("Z") else started.strip() or None


def started(pid: int, platform: str) -> str | None:
    """When the process started, as a text to compare for equality only; None
    when no such process runs. It raises when it cannot be told, because not
    knowing is never proof that a process ended."""
    if pid <= 0:
        return None
    return {"windows": _windows_started, "macos": _macos_started}.get(platform, _linux_started)(pid)


def _windows_kill(process: "Process") -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    terminate_and_query = 0x1 | 0x1000
    handle = kernel32.OpenProcess(terminate_and_query, False, process.pid)
    if not handle:
        return
    try:
        # While this handle is open the id cannot pass to another process, so
        # the start time read now is of the process that is about to end.
        if _windows_started(process.pid) == process.started:
            kernel32.TerminateProcess(handle, 1)
    finally:
        kernel32.CloseHandle(handle)


def _posix_kill(process: "Process", platform: str) -> None:
    def by_id() -> None:
        # The start time is read just before, which leaves the smallest window.
        if started(process.pid, platform) == process.started:
            os.kill(process.pid, signal.SIGKILL)

    if platform == "macos":
        return by_id()
    # The descriptor names this one process, whatever happens to its id.
    try:
        fd = os.pidfd_open(process.pid)
    except ProcessLookupError:
        raise
    except (OSError, AttributeError):
        return by_id()                    # a kernel before 5.3, or WSL 1, has none
    try:
        if started(process.pid, platform) == process.started:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


def _kill(process: "Process", platform: str) -> None:
    try:
        _windows_kill(process) if platform == "windows" else _posix_kill(process, platform)
    except ProcessLookupError:
        pass


def end(process: "Process", platform: str, wait_s: float = 20) -> bool:
    """End exactly this process, by its id and its start time together. True
    when it is ended, False when it still runs."""
    if process.pid == os.getpid() and process.alive(platform):
        raise ValueError("a process does not end itself this way")
    if not process.alive(platform):
        return True
    _kill(process, platform)
    deadline = time.monotonic() + wait_s
    while process.alive(platform):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _table(platform: str, run: probes.Run) -> list[tuple[int, list[str] | None, str]] | None:
    """Each process with its arguments where the system keeps them apart (Linux), and its command line; None
    when the table cannot be read. Read here, so no command line of the reading itself holds what is looked for."""
    if platform in ("linux", "wsl"):
        rows = []
        try:
            folders = [p for p in Path("/proc").iterdir() if p.name.isdigit()]
        except OSError:
            return None
        for folder in folders:
            try:
                raw = (folder / "cmdline").read_bytes()
            except OSError:
                continue  # it ended while the table was read
            argv = raw.decode("utf-8", "replace").split("\0")
            rows.append((int(folder.name), argv, " ".join(argv)))
        return rows
    if platform == "windows":
        call = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "[Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-CimInstance Win32_Process | "
                    "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"], 60)
        if call.code != 0:
            return None
        try:
            found = json.loads(call.out)
            return [(r["ProcessId"], None, r["CommandLine"] or "") for r in (found if isinstance(found, list) else [found])]
        except (ValueError, KeyError, TypeError):
            return None
    call = run(["ps", "-axww", "-o", "pid=,command="], 60)
    if call.code != 0 or not call.out.strip():
        return None
    return [(int(cut[0]), None, cut[1] if len(cut) > 1 else "") for cut in (line.split(None, 1) for line in call.out.splitlines())]


def holders(text: str, platform: str, *, run: probes.Run = probes.run_tool) -> list[int] | None:
    """The processes whose command line holds the text; None when the table
    cannot be read."""
    table = _table(platform, run)
    return None if table is None else [pid for pid, _, line in table if text in line]


_SCRIPT = "/supervisor/process.py"
_SCRIPT_AT_END = re.compile(r'(?:^|[ /"])supervisor/process\.py$')


def runs_supervisor(argv: list[str] | None, line: str, home: str, platform: str) -> bool:
    """Whether a process runs the supervisor of this home: its arguments hold `<copy>/supervisor/process.py
    --home <home>`, each whole and in that order. Where only the line is kept, it is read as the system wrote it:
    quoted as Windows quotes, and joined by spaces on macOS."""
    if argv is not None:
        return any(("/" + arg.replace("\\", "/")).endswith(_SCRIPT) and argv[i + 1:i + 3] == ["--home", home]
                   for i, arg in enumerate(argv))
    said = subprocess.list2cmdline(["--home", home]) if platform == "windows" else f"--home {home}"
    return any(_SCRIPT_AT_END.search(line[:m.start()].rstrip('"').replace("\\", "/"))
               for m in re.finditer(" " + re.escape(said) + "(?= |$)", line))


def supervisors(home: str, platform: str, *, run: probes.Run = probes.run_tool) -> list[int] | None:
    """The processes that run the supervisor of this home; None when the table cannot be read."""
    table = _table(platform, run)
    return None if table is None else [pid for pid, argv, line in table if runs_supervisor(argv, line, home, platform)]


def git_running(platform: str, *, run: probes.Run = probes.run_tool) -> bool | None:
    """Whether any git process runs; None when the table cannot be read."""
    if platform in ("linux", "wsl"):
        try:
            names = [p / "comm" for p in Path("/proc").iterdir() if p.name.isdigit()]
        except OSError:
            return None
        for name in names:
            try:
                if name.read_text(encoding="utf-8", errors="replace").strip() == "git":
                    return True
            except OSError:
                continue  # it ended while the table was read
        return False
    if platform == "windows":
        call = run(["tasklist", "/FI", "IMAGENAME eq git.exe", "/FO", "CSV", "/NH"], 60)
        # Only a row is an answer: the sentence for none is translated.
        return None if call.code != 0 else any(line.lower().startswith('"git.exe"') for line in call.out.splitlines())
    call = run(["ps", "-axco", "comm="], 60)
    return None if call.code != 0 else any(line.strip() == "git" for line in call.out.splitlines())


@dataclass(frozen=True)
class Process:
    pid: int
    started: str
    boot: str

    @classmethod
    def me(cls, platform: str) -> "Process | None":
        boot, at = boot_id(platform), started(os.getpid(), platform)
        return cls(os.getpid(), at, boot) if boot and at else None

    def alive(self, platform: str) -> bool:
        now = boot_id(platform)
        if now is None:
            # Unread is no proof of death: whoever asks would close a session,
            # release a key or sweep a worktree that may still be in use.
            return True
        if now != self.boot:
            return False
        return started(self.pid, platform) == self.started

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, obj: Any) -> "Process | None":
        if not isinstance(obj, dict) or type(obj.get("pid")) is not int:
            return None
        texts = (obj.get("started"), obj.get("boot"))
        return cls(obj["pid"], *texts) if all(isinstance(t, str) and t for t in texts) else None
