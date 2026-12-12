import unittest
from dataclasses import replace

from tests import support  # noqa: F401  puts the skill on the path

from commands import desktop
from commands.desktop import ACTIVE, LOCKED, UNLOCKED, Raw
from commands.machine_lock import host_platform

HERE = Raw(session=1, state=ACTIVE, flags=UNLOCKED, console=1, input_desktop="Default", connected=10, disconnected=5)


class SeenTests(unittest.TestCase):
    def seen(self, raw):
        return desktop.seen("windows", read=lambda: raw)

    def test_a_session_that_has_the_screen(self):
        self.assertIsNone(self.seen(HERE).why)

    def test_each_state_but_active_is_a_reason(self):
        for state in (-1, *range(1, 10)):
            self.assertIn("does not have the screen", self.seen(replace(HERE, state=state)).why, state)

    def test_a_session_that_is_not_proved_unlocked_is_a_reason(self):
        for flags in (LOCKED, -1, 2, 7):
            self.assertIn("locked", self.seen(replace(HERE, flags=flags)).why, flags)

    def test_another_session_on_the_console_is_a_reason(self):
        for console in (2, 0, 0xFFFFFFFF):
            self.assertIn("console", self.seen(replace(HERE, console=console)).why, console)

    def test_an_input_desktop_that_is_not_the_users_is_a_reason(self):
        for name in (None, "", "Winlogon", "Screen-saver", "default2"):
            self.assertIn("desktop", self.seen(replace(HERE, input_desktop=name)).why, name)

    def test_the_input_desktop_alone_proves_nothing(self):
        self.assertIsNotNone(self.seen(replace(HERE, state=4, flags=LOCKED, console=2)).why)

    def test_an_answer_that_cannot_be_read_is_a_reason(self):
        def broken():
            raise OSError("no answer")
        got = desktop.seen("windows", read=broken)
        self.assertIn("cannot be read", got.why)

    def test_the_mark_moves_with_each_time_and_with_nothing_else(self):
        mark = self.seen(HERE).mark
        self.assertTrue(mark)
        self.assertNotEqual(self.seen(replace(HERE, connected=11)).mark, mark)
        self.assertNotEqual(self.seen(replace(HERE, disconnected=6)).mark, mark)
        self.assertEqual(self.seen(replace(HERE, flags=LOCKED)).mark, mark)

    def test_another_platform_reads_nothing(self):
        def never():
            raise AssertionError("read")
        for platform in ("linux", "macos"):
            self.assertEqual(desktop.seen(platform, read=never), desktop.Seen(None, ""))


@unittest.skipUnless(host_platform() == "windows", "the calls are of Windows")
class RealTests(unittest.TestCase):
    def test_the_real_answer_is_of_this_session(self):
        import ctypes
        from ctypes import wintypes
        import os
        mine = wintypes.DWORD()
        self.assertTrue(ctypes.WinDLL("kernel32").ProcessIdToSessionId(os.getpid(), ctypes.byref(mine)))
        raw = desktop.read()
        self.assertEqual(raw.session, mine.value)
        self.assertIn(raw.state, range(10))
        self.assertIn(raw.flags, (LOCKED, UNLOCKED, -1))

    def test_the_real_calls_keep_no_handle(self):
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

        def handles():
            n = wintypes.DWORD()
            self.assertTrue(kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(n)))
            return n.value
        user32 = ctypes.WinDLL("user32")
        user32.OpenDesktopW.restype = wintypes.HANDLE
        user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]

        def own():
            """The desktop of this session opens whoever has the screen."""
            return desktop._name_and_close(user32.OpenDesktopW("Default", 0, False, 1))
        self.assertEqual(own(), "Default")
        desktop.read()
        before = handles()
        for _ in range(200):
            desktop.read()
            own()
        self.assertLess(handles() - before, 20)


if __name__ == "__main__":
    unittest.main()
