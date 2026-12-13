"""The review job over a stand-in download and a stand-in call: what stops a call, the install, the
one list, and the answer file. No test starts the real tool or opens a connection."""

import ast
import contextlib
import hashlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import SKILL_ROOT, discard
from tests.test_verify_api import StandIn
from tests.test_verify_closure import ToolRuleTests as Rule
from tests.test_verify_review import Store, digest_of, manifest
from verify import ask as A
from verify import review

TOOL = b"#!/bin/sh\necho the tool\n"
PIN = {"version": "2.1.346", "sha256": hashlib.sha256(TOOL).hexdigest()}


class AskCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.tmp)
        self.home, self.work, self.store = self.tmp / "home", self.tmp / "work" / "repo", self.tmp / "store"
        for folder in (self.home, self.work, self.store):
            folder.mkdir(parents=True)
        self.bin = self.home / ".local" / "bin"
        self.path = os.pathsep.join([str(self.tmp / "none"), str(self.bin)])
        net = mock.patch.object(socket.socket, "connect", side_effect=AssertionError("a connection was opened"))
        net.start()
        self.addCleanup(net.stop)
        # The folders above the test's own may hold a real user's files, which are not this test's.
        real = os.path.lexists
        seen = mock.patch.object(A.os.path, "lexists", lambda p: str(p).startswith(str(self.tmp)) and real(p))
        seen.start()
        self.addCleanup(seen.stop)
        self.calls = []
        run = mock.patch.object(A.subprocess, "run", self.ran)
        run.start()
        self.addCleanup(run.stop)
        self.gives = subprocess.CompletedProcess([], 0, b'{"type":"result"}', b"")
        self.downloads = self.answering((200, TOOL, {}))
        s = Store()
        self.m = manifest(s.entry("diff", "a.py", "1\n", "2\n"), tool=PIN)
        for name, data in s.held.items():
            (self.store / name).write_bytes(data)

    def ran(self, *args, **kw):
        self.calls.append((args, kw))
        if isinstance(self.gives, BaseException):
            raise self.gives
        return self.gives

    def answering(self, *answers):
        stand = StandIn(*answers)
        seam = mock.patch.object(A, "transport", lambda: stand)
        seam.start()
        self.addCleanup(seam.stop)
        return stand

    def asked(self, m=None, path=None):
        m = m or self.m
        with contextlib.redirect_stderr(io.StringIO()) as err:
            got = A.ask(m, digest_of(m), self.store, self.work, self.home, self.path if path is None else path)
        self.err = err.getvalue()
        return got


class CallTests(AskCase):
    def test_the_one_list_gets_the_prompt_on_standard_input_and_gives_its_output(self):
        self.assertEqual(self.asked(), (None, '{"type":"result"}'))
        (args, kw), = self.calls
        self.assertEqual(args, (Rule.LIST,))
        prompt = review.prompt(self.m, digest_of(self.m), lambda sha: (self.store / sha).read_bytes())
        self.assertEqual(kw, {"input": prompt, "capture_output": True, "timeout": 1500})

    def test_a_failed_exit_gives_its_output_and_a_time_out_or_no_start_a_cause(self):
        self.gives = subprocess.CompletedProcess([], 1, b"\xff{}", b"")
        self.assertEqual(self.asked(), (None, "\ufffd{}"))
        for given, cause in ((subprocess.TimeoutExpired("claude", 1500), "time"), (FileNotFoundError(), "tool"), (PermissionError(), "tool")):
            with self.subTest(cause=cause):
                self.gives = given
                self.assertEqual(A.call(b"x"), (cause, None))

    def test_a_stopped_or_too_long_input_starts_nothing_and_downloads_nothing(self):
        self.assertEqual(self.asked(self.m._replace(stop="input")), ("input", None))
        self.assertEqual(self.asked(self.m._replace(limit=10)), ("input", None))
        self.assertEqual((self.calls, self.downloads.seen), ([], []))

    def test_a_file_of_the_store_with_other_bytes_ends_the_job(self):
        name = self.m.entries[0].after.sha256
        (self.store / name).write_bytes(b"3\n")
        with self.assertRaises(ValueError):
            self.asked()
        self.assertEqual(self.calls, [])

    def test_a_project_or_user_file_stops_the_call(self):
        for at in (self.work, self.work.parent, self.tmp):
            for name in ("CLAUDE.md", ".claude", ".mcp.json"):
                with self.subTest(at=at.name, name=name):
                    (at / name).write_text("x", encoding="utf-8")
                    self.assertEqual(self.asked(), ("tool", None))
                    self.assertIn(name, self.err)
                    (at / name).unlink()
        (self.home / ".claude").mkdir()
        self.assertEqual(self.asked(), ("tool", None))
        self.assertEqual((self.calls, self.downloads.seen), ([], []))


class InstallTests(AskCase):
    def left(self):
        return sorted(p.name for p in self.bin.iterdir()) if self.bin.is_dir() else []

    def test_the_pinned_file_is_asked_once_and_made_runnable(self):
        self.asked()
        seen, = self.downloads.seen
        self.assertEqual((seen.method, seen.url, seen.data),
                         ("GET", "https://downloads.claude.ai/claude-code-releases/2.1.346/linux-x64/claude", None))
        self.assertEqual({k for k in seen.headers if k not in ("host", "user-agent", "connection", "accept-encoding")}, set())
        self.assertEqual(self.left(), ["claude"])
        self.assertEqual((self.bin / "claude").read_bytes(), TOOL)
        if sys.platform != "win32":
            self.assertTrue((self.bin / "claude").stat().st_mode & stat.S_IXUSR)

    def test_any_other_download_leaves_no_file_and_calls_nothing(self):
        answers = {"other bytes": (200, TOOL + b"x", {}), "a redirect": (302, b"", {"Location": "https://evil.example/claude"}),
                   "not found": (404, TOOL, {}), "no answer": OSError("gone")}
        for name, answer in answers.items():
            with self.subTest(name=name):
                stand = self.answering(answer)
                self.assertEqual(self.asked(), ("tool", None))
                self.assertEqual((self.left(), self.calls, len(stand.seen)), ([], [], 1))

    def test_the_file_is_not_runnable_before_its_hash_is_right(self):
        with mock.patch.object(A.os, "chmod", side_effect=AssertionError("made runnable")):
            self.answering((200, b"other", {}))
            self.assertEqual(self.asked(), ("tool", None))

    def test_a_download_over_the_most_bytes_is_stopped(self):
        with mock.patch.object(A, "MOST", len(TOOL) - 1):
            self.assertEqual(self.asked(), ("tool", None))
        self.assertEqual(self.left(), [])

    def test_no_proxy_of_the_environment_is_used(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example:1", "https_proxy": "http://proxy.example:1"}):
            self.asked()
        self.assertEqual(self.downloads.seen[0].host, "downloads.claude.ai")

    def test_path_must_name_the_folder_and_hold_no_other_claude(self):
        self.assertEqual(self.asked(path=str(self.tmp / "none")), ("tool", None))
        with mock.patch.object(A.shutil, "which", return_value="/usr/bin/claude") as which:
            self.assertEqual(self.asked(), ("tool", None))
        which.assert_called_once_with("claude", path=self.path)
        self.assertEqual((self.calls, self.downloads.seen), ([], []))


class MainTests(AskCase):
    def main(self, digest):
        out = self.tmp / "answer.json"
        with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(A, "ask", side_effect=self.answer) as ask:
            code = A.main(["--store", str(self.store), "--manifest", digest, "--out", str(out)])
        return code, said.getvalue(), out, ask

    def answer(self, *args):
        return None, "é"

    def test_it_writes_the_answer_and_prints_its_hash(self):
        data, digest = review.write(self.m), digest_of(self.m)
        (self.store / digest).write_bytes(data)
        code, said, out, ask = self.main(digest)
        self.assertEqual(code, 0)
        self.assertEqual(said, f"answer={hashlib.sha256(out.read_bytes()).hexdigest()}\n")
        self.assertEqual(json.loads(out.read_bytes()), {"schema": 1, "manifest": digest, "cause": None, "out": "é"})
        self.assertEqual(ask.call_args.args[:3], (self.m, digest, self.store))

    def test_a_manifest_that_is_missing_or_has_another_hash_exits_1(self):
        (self.store / ("0" * 64)).write_bytes(review.write(self.m))
        for digest in ("0" * 64, "1" * 64):
            with self.subTest(digest=digest[0]):
                code, said, out, ask = self.main(digest)
                self.assertEqual((code, said, out.exists(), ask.called), (1, "", False, False))


class ShapeTests(unittest.TestCase):
    def test_it_is_the_one_module_of_set_one_that_starts_the_tool_and_holds_no_api(self):
        starts = []
        for path in sorted(p for folder in ("verify", "oracle") for p in (SKILL_ROOT / folder).glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            lists = [n for n in ast.walk(tree) if isinstance(n, ast.List) and n.elts
                     and isinstance(n.elts[0], ast.Constant) and n.elts[0].value == "claude"]
            starts += [path.name] * len(lists)
        self.assertEqual(starts, ["ask.py"])
        tree = ast.parse((SKILL_ROOT / "verify" / "ask.py").read_text(encoding="utf-8"))
        names = {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertEqual({n for n in names if n.startswith(("verify.api", "verify.fetch", "verify.guard"))}, set())


if __name__ == "__main__":
    unittest.main()
