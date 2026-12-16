"""What every command of the skill shares: its record, its view of the control branch and who may run it."""

import ast
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from commands import host as H
from effects import hook
from ledger.gitcmd import GitError
from ledger.store import LedgerConflict

ROOT = Path(__file__).resolve().parents[1]


class FailingLedger:
    def __init__(self, exc):
        self.exc = exc

    def append(self, kind, body):
        raise self.exc

    def push(self):
        raise AssertionError("no push after a failed append")


class AddTests(unittest.TestCase):
    def test_a_record_the_ledger_cannot_take_is_one_line_and_exit_seven(self):
        for exc in (GitError(("x",), None, "broken"), LedgerConflict("two writers"), OSError("full")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                got = H.Host(Path("."), "vadgr-win-01", FailingLedger(exc)).add("halt-requested", {"set": True})
            self.assertEqual(got, H.UNREADABLE, exc)
            self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())


class ControlBranchTests(unittest.TestCase):
    def test_a_command_reads_the_control_branch_that_setup_recorded(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(H.control_branch(Path(home)), "control")
            with mock.patch.object(H, "read_config", lambda home: mock.Mock(control_branch="ctl")):
                self.assertEqual(H.control_branch(Path(home)), "ctl")

    def test_every_view_of_a_command_names_its_control_branch(self):
        for path in sorted((ROOT / "commands").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "LedgerView":
                    self.assertIn("control_branch", [k.arg for k in node.keywords], f"{path.name}:{node.lineno}")


class SessionTests(unittest.TestCase):
    """A session may run resume, heavy, status and network; every other command is the owner's."""

    def test_the_settings_of_a_session_mark_it(self):
        self.assertEqual(hook.settings("py", Path("s"), Path("h"))["env"].get(H.SESSION), "1")

    def test_an_owners_command_refuses_in_a_session_and_does_nothing(self):
        # Only those that stop before they write when the refusal is not there: no throwaway, no setup here.
        from commands import auto_implement, halt, level, retire, retry, stop
        runs = ((halt, ["--clear"]), (level, ["L1"]), (retire, ["vadgr-x-01", "why"]), (retry, ["item-1"]), (stop, []), (auto_implement, []))
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {H.SESSION: "1"}):
            for module, argv in runs:
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit) as raised:
                    module.main([*argv, "--home", home])
                code = raised.exception.code
                self.assertEqual(code, H.IN_SESSION, module.__name__)
                self.assertIn("owner", out.getvalue(), module.__name__)
                self.assertEqual(os.listdir(home), [], module.__name__)

    def test_every_main_but_a_sessions_four_asks_first(self):
        session = {"resume.py", "heavy.py", "status.py", "network.py"}
        for path in sorted([*(ROOT / "commands").glob("*.py"), *(ROOT / "owner").glob("*.py")]):
            text = path.read_text(encoding="utf-8")
            if "def main(" not in text:
                continue
            tree = ast.parse(text)
            main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
            calls = {getattr(n.func, "attr", getattr(n.func, "id", None)) for n in ast.walk(main) if isinstance(n, ast.Call)}
            asks = "owners" in calls or ("parser" in calls and "session=True" not in ast.unparse(main))
            self.assertEqual(asks, path.name not in session or path.parent.name == "owner", path.name)


if __name__ == "__main__":
    unittest.main()
