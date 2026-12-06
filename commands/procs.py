"""A process and everything it starts, ended together. On Windows a job object
holds the whole tree; elsewhere a session of its own does."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any, Callable

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _CREATE_SUSPENDED = 0x4
    _KILL_ON_CLOSE = 0x2000
    _EXTENDED_LIMITS = 9

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("Basic", _Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    def _job() -> Any:
        job = _kernel32.CreateJobObjectW(None, None)
        limits = _Extended()
        limits.Basic.LimitFlags = _KILL_ON_CLOSE
        if not job or not _kernel32.SetInformationJobObject(job, _EXTENDED_LIMITS, ctypes.byref(limits),
                                                            ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        return job


# Waits for one byte, and then becomes the command, with the same id. When the
# one who started it is gone, the byte never comes and the command never runs.
_HELD = ("import os, sys; fd = int(sys.argv[1]); go = os.read(fd, 1); os.close(fd); "
         "go == b'g' and os.execvp(sys.argv[2], sys.argv[2:]); sys.exit(126)")


class Tree:
    """Started at construction. `on_start` is called with its id before it may
    run. `end` kills whatever of it still runs."""

    def __init__(self, args: list[str], *, on_start: Callable[[int], None] | None = None, **popen: Any):
        self._job: Any = None
        if os.name != "nt":
            if on_start is None:
                self.process = subprocess.Popen(args, start_new_session=True, **popen)
                return
            inner, outer = os.pipe()
            try:
                self.process = subprocess.Popen([sys.executable, "-c", _HELD, str(inner), *args],
                                                start_new_session=True, pass_fds=(inner,), **popen)
                os.close(inner)
                inner = -1
                on_start(self.process.pid)
                os.write(outer, b"g")
            finally:
                for fd in (inner, outer):
                    if fd >= 0:
                        os.close(fd)
            return
        self._job = _job()
        try:
            # Suspended until it is in the job, so no child can start outside it.
            flags = popen.pop("creationflags", 0)
            self.process = subprocess.Popen(args, creationflags=_CREATE_SUSPENDED | flags, **popen)
        except BaseException:
            _kernel32.CloseHandle(self._job)
            raise
        handle = int(self.process._handle)
        if not _kernel32.AssignProcessToJobObject(self._job, handle):
            error = ctypes.WinError(ctypes.get_last_error())
            self.process.kill()
            _kernel32.CloseHandle(self._job)
            raise error
        if on_start is not None:
            try:
                on_start(self.process.pid)
            except BaseException:
                self.end()
                raise
        _ntdll.NtResumeProcess(handle)

    def end(self) -> None:
        if os.name == "nt":
            job, self._job = self._job, None
            if job is not None:
                _kernel32.CloseHandle(job)
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            # Only a process its user may not kill, such as a sudo child on
            # POSIX; end runs from a finally, where a raise would crash the caller.
            pass
