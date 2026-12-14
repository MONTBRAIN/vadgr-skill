import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from commands import throwaway as W
from commands.probes import Call


class Wsl:
    """`wsl.exe` of one Windows account, as far as the proof asks it."""
    def __init__(self, names=("Ubuntu-24.04",), **broken):
        self.names, self.broken, self.calls = list(names), broken, []

    def __call__(self, args, timeout_s):
        tool, *args = args
        assert tool == "wsl.exe", tool
        self.calls.append(args[0])
        bad = self.broken.get(args[0].strip("-"))
        if bad is not None and args[0] != "-d":
            return Call(1, "", bad)
        if args[0] == "--import":
            assert args[1] not in self.names, "a name that is there"
            assert args[4:] == ["--version", "2"], args
            assert all(a.startswith("C:\\vadgr\\throwaway\\") for a in args[2:4]), args
            self.names.append(args[1])
            return Call(0, "", "")
        if args[0] == "--unregister":
            if args[1] not in self.names:
                return Call(255, "", "no such distribution")
            self.names.remove(args[1])
            return Call(0, "", "")
        assert args[0] == "-d" and args[1] in self.names, args
        return Call(self.broken.get("ends", 0), self.broken.get("says", args[-1]), "")


class ThrowawayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vadgr-throwaway-"))
        self.folder = self.tmp / "vadgr" / "throwaway"
        self.folder.parent.mkdir()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def prove(self, wsl, fetched=True):
        def fetch(item, home):
            self.assertRegex(item.sha256, r"\A[0-9a-f]{64}\Z")
            if fetched:
                path = Path(item.path.replace("{home}", str(home)))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"root")
            return fetched
        return W.prove(wsl, fetch, self.tmp / "home", self.folder)

    def test_it_is_made_used_and_gone(self):
        wsl = Wsl()
        self.assertIsNone(self.prove(wsl))
        self.assertEqual(wsl.calls, ["--unregister", "--import", "-d", "--unregister"])
        self.assertEqual(wsl.names, ["Ubuntu-24.04"])
        self.assertFalse(self.folder.exists())

    def test_one_of_a_run_that_was_cut_is_removed_first_and_no_other(self):
        self.folder.mkdir()
        (self.folder / "ext4.vhdx").write_bytes(b"old")
        wsl = Wsl(["Ubuntu-24.04", W.NAME, W.NAME + "-2"])
        self.assertIsNone(self.prove(wsl))
        self.assertEqual(wsl.names, ["Ubuntu-24.04", W.NAME + "-2"])

    def test_each_fault_is_said_and_leaves_nothing(self):
        for broken, why in (({"import": "no room"}, "no room"), ({"says": "another word"}, "did not"), ({"ends": 7}, "exit 7")):
            with self.subTest(broken):
                wsl = Wsl(**broken)
                self.assertIn(why, self.prove(wsl) or "")
                self.assertEqual(wsl.names, ["Ubuntu-24.04"])
                self.assertFalse(self.folder.exists())

    def test_one_that_stays_is_a_fault(self):
        self.assertEqual(self.prove(Wsl(unregister="busy")), f"{W.NAME} is not removed: busy")

    def test_a_file_that_is_not_the_pinned_one_makes_nothing(self):
        wsl = Wsl()
        self.assertIn("root file system", self.prove(wsl, fetched=False) or "")
        self.assertNotIn("--import", wsl.calls)

    def test_the_command_keeps_its_file_in_the_home_it_is_given(self):
        said, homes = io.StringIO(), []
        def prove(run, fetch, home, folder):
            homes.append((home, folder))
            return self.why
        def main(answer):
            with mock.patch.object(W, "prove", prove), contextlib.redirect_stdout(said), \
                    mock.patch.object(W, "run_tool", lambda args, limit: answer):
                return W.main(["--home", str(self.tmp)])
        self.why = None
        self.assertEqual(main(Call(0, "/mnt/c/vadgr/throwaway\n", "")), 0)
        self.assertEqual(homes, [(self.tmp, Path("/mnt/c/vadgr/throwaway"))])
        self.why = "no room"
        self.assertEqual(main(Call(0, "/mnt/c/vadgr/throwaway\n", "")), 1)
        # What it names is removed, so no other folder will do: `Path("")` is the one it runs in.
        for answer in (Call(0, "", ""), Call(0, "c/vadgr/throwaway", ""), Call(0, "/mnt/c", ""), Call(1, "/mnt/c/vadgr/throwaway", "no")):
            self.assertEqual(main(answer), 1, answer)
        self.assertEqual(len(homes), 2)
        none = r"no folder for C:\vadgr\throwaway"
        self.assertEqual(said.getvalue().splitlines(), ["a distribution ran and is gone", "no room", none, none, none, "no"])


if __name__ == "__main__":
    unittest.main()
