"""Whether this session has the screen. One screen serves one Windows account at
a time, so a session of another account can run and still have no screen."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable

ACTIVE, LOCKED, UNLOCKED = 0, 0, 1
_INFO_EX, _INFO_EX_LEVEL, _READ_OBJECTS, _NAME = 25, 1, 0x1, 2


@dataclass(frozen=True)
class Raw:
    session: int
    state: int
    flags: int
    console: int
    input_desktop: str | None       # None when it does not open
    connected: int
    disconnected: int


@dataclass(frozen=True)
class Seen:
    why: str | None                 # why this session has no screen
    mark: str                       # changes when the screen went and came back


def read() -> Raw:
    """What Windows says of the session of this process."""
    import ctypes
    from ctypes import wintypes

    class Level1(ctypes.Structure):     # WTSINFOEX_LEVEL1_W, up to the times that are read
        _fields_ = [("SessionId", ctypes.c_uint32), ("State", ctypes.c_int32), ("Flags", ctypes.c_int32),
                    ("Station", wintypes.WCHAR * 33), ("User", wintypes.WCHAR * 21), ("Domain", wintypes.WCHAR * 18),
                    ("Logon", ctypes.c_int64), ("Connect", ctypes.c_int64), ("Disconnect", ctypes.c_int64)]

    class Info(ctypes.Structure):       # WTSINFOEXW
        _fields_ = [("Level", wintypes.DWORD), ("Data", Level1)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    wts.WTSQuerySessionInformationW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                                                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    mine = wintypes.DWORD()
    if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(mine)):
        raise ctypes.WinError(ctypes.get_last_error())
    buffer, size = ctypes.c_void_p(), wintypes.DWORD()
    if not wts.WTSQuerySessionInformationW(None, mine.value, _INFO_EX, ctypes.byref(buffer), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if size.value < ctypes.sizeof(Info):
            raise OSError(f"the session information has {size.value} bytes")
        info = Info.from_buffer_copy(ctypes.string_at(buffer, ctypes.sizeof(Info)))
    finally:
        wts.WTSFreeMemory(buffer)
    data = info.Data
    if info.Level != _INFO_EX_LEVEL or data.SessionId != mine.value:
        raise OSError("the session information is of another level or session")
    return Raw(mine.value, data.State, data.Flags, kernel32.WTSGetActiveConsoleSessionId(), _input_desktop(),
               data.Connect, data.Disconnect)


def _input_desktop(named: str | None = None) -> str | None:
    """The name of the desktop that takes the input, or of the one named, when it opens."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD)]
    user32.OpenDesktopW.restype = wintypes.HANDLE
    user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = user32.OpenInputDesktop(0, False, _READ_OBJECTS) if named is None else \
        user32.OpenDesktopW(named, 0, False, _READ_OBJECTS)
    if not handle:
        return None
    try:
        name, needed = ctypes.create_unicode_buffer(256), wintypes.DWORD()
        found = user32.GetUserObjectInformationW(handle, _NAME, name, ctypes.sizeof(name), ctypes.byref(needed))
        return name.value if found else None
    finally:
        user32.CloseDesktop(handle)


def seen(platform: str, *, read: Callable[[], Raw] = read) -> Seen:
    if platform != "windows":
        return Seen(None, "")
    try:
        raw = read()
    except OSError as exc:
        return Seen(f"the session of this host cannot be read: {exc}", "")
    mark = f"{raw.connected}-{raw.disconnected}"
    if raw.state != ACTIVE:
        return Seen("this account does not have the screen: another account uses it, or nobody is signed in there", mark)
    if raw.console != raw.session:
        return Seen("the session of this account is not on the console", mark)
    if raw.flags != UNLOCKED:
        return Seen("the session of this account is locked", mark)
    if raw.input_desktop != "Default":
        return Seen("another desktop takes the input, such as a system prompt", mark)
    return Seen(None, mark)
