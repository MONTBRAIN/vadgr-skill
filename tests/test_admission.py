import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import git
from tests.test_clones import HubCase

from commands import admission as A
from commands import clones as C

CHILD = Path(__file__).resolve().parent / "cell_child.py"
PY = sys.executable


def quiet(path: Path, window_s: float = 1.0, deadline_s: float = 30.0) -> bool:
    """Whether the file stops growing for a whole window before the deadline. A killed child may
    finish one write already under way, which costs one more window; a child that lives never
    goes quiet, so a leak still fails."""
    end = time.monotonic() + deadline_s
    size = path.stat().st_size
    while time.monotonic() < end:
        time.sleep(window_s)
        now = path.stat().st_size
        if now == size:
            return True
        size = now
    return False


class QuietTests(unittest.TestCase):
    def test_a_file_is_quiet_once_it_stops_growing_and_never_before(self):
        for writes, want in ((99, False), (1, True), (0, True)):
            with tempfile.TemporaryDirectory() as tmp:
                path, clock, left = Path(tmp) / "ticks", [0.0], [writes]
                path.write_text("x")

                def window(seconds):
                    clock[0] += seconds
                    if left[0]:
                        left[0] -= 1
                        with open(path, "a") as fh:
                            fh.write("x")

                # On a clock of its own: a loaded machine can keep a real writer waiting for a whole window.
                with mock.patch(f"{__name__}.time", SimpleNamespace(monotonic=lambda: clock[0], sleep=window)):
                    self.assertEqual(quiet(path, window_s=0.2, deadline_s=1.5), want, writes)


def cell(code: str = "print('1 passed')", **changes) -> A.Cell:
    values = dict(id="t", product="vadgr", platforms=("windows", "linux", "macos"), command=[PY, "-c", code],
                  proof=r"(\d+) passed", timeout_s=60)
    values.update(changes)
    return A.Cell(**values)


class CellCase(HubCase):
    def run_cell(self, c: A.Cell, env=None) -> A.Outcome:
        tree = self.tmp / "tree"
        tree.mkdir(exist_ok=True)
        self.log = self.tmp / "cell.log"
        return A.run_cell(c, tree, self.log, dict(os.environ) if env is None else env, head="abc")


class RunCellTests(CellCase):
    def test_a_cell_passes_only_with_proof(self):
        self.assertEqual(self.run_cell(cell()).result, "pass")
        for code, word in (("print('0 passed')", "proof"), ("print('nothing')", "proof"), ("", "proof"),
                           ("print('1 passed'); raise SystemExit(1)", "exit 1")):
            out = self.run_cell(cell(code))
            self.assertEqual(out.result, "fail", code)
            self.assertIn(word, out.why)

    def test_counts_of_several_lines_add_up(self):
        self.assertEqual(self.run_cell(cell("print('2 passed'); print('0 passed'); print('3 passed')")).count, 5)

    def test_proof_in_the_error_stream_counts(self):
        self.assertEqual(self.run_cell(cell("import sys; print('4 passed', file=sys.stderr)")).count, 4)

    def test_a_build_proves_itself_by_its_file(self):
        build = cell("open('out.bin', 'wb').write(b'x')", proof=None, makes="out.bin")
        self.assertEqual(self.run_cell(build).result, "pass")
        (self.tmp / "tree" / "out.bin").unlink()
        self.assertEqual(self.run_cell(cell("pass", proof=None, makes="out.bin")).result, "fail")
        self.assertEqual(self.run_cell(cell("open('out.bin', 'wb')", proof=None, makes="out.bin")).result, "fail")

    def test_a_file_from_before_is_no_proof(self):
        tree = self.tmp / "tree"
        tree.mkdir(exist_ok=True)
        (tree / "old.bin").write_bytes(b"x")
        self.assertEqual(self.run_cell(cell("pass", proof=None, makes="old.bin")).result, "fail")

    def test_the_log_holds_the_output(self):
        self.run_cell(cell("print('hello 1 passed')"))
        self.assertIn("hello", self.log.read_text(encoding="utf-8"))

    def test_bytes_that_are_not_text_do_not_stop_the_cell(self):
        self.assertEqual(self.run_cell(cell("import sys; sys.stdout.buffer.write(bytes([255, 10]) + b'1 passed')")).result,
                         "pass")

    def test_an_absent_tool_is_a_failure_with_its_name(self):
        out = self.run_cell(cell(command=["vadgr-no-such-tool"]))
        self.assertEqual(out.result, "fail")
        self.assertIn("vadgr-no-such-tool", out.why)

    def test_a_tool_is_found_on_the_cells_own_path(self):
        folder = self.tmp / "bin"
        folder.mkdir()
        if os.name == "nt":
            (folder / "mytool.cmd").write_text("@echo 1 passed" + chr(13) + chr(10), encoding="utf-8")
        else:
            (folder / "mytool").write_text("#!/bin/sh" + chr(10) + "echo 1 passed" + chr(10), encoding="utf-8")
            (folder / "mytool").chmod(0o755)
        env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"])
        self.assertEqual(self.run_cell(cell(command=["mytool"]), env).result, "pass")

    def test_it_reads_no_input(self):
        # Of a caller whose own input holds text.
        tree = self.tmp / "tree"
        tree.mkdir(exist_ok=True)
        caller = (f"import os, sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r}); "
                  "from pathlib import Path; from commands import admission as A; "
                  "c = A.Cell('t', 'p', ('linux',), [sys.executable, '-c', 'print(input())'], proof='(.)passed'); "
                  f"print(A.run_cell(c, Path({str(tree)!r}), Path({str(self.tmp / 'i.log')!r}), dict(os.environ), head='h').result)")
        r = subprocess.run([PY, "-c", caller], input="1passed" + chr(10), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "fail", r.stderr)

    def test_it_runs_in_its_folder(self):
        (self.tmp / "tree" / "sub").mkdir(parents=True)
        out = self.run_cell(cell("import os; print('1 passed' if os.path.basename(os.getcwd()) == 'sub' else 'no')", cwd="sub"))
        self.assertEqual(out.result, "pass")

    def test_a_timeout_ends_every_child(self):
        ticks = self.tmp / "ticks"
        out = self.run_cell(cell(command=[PY, str(CHILD), str(ticks)], timeout_s=3))
        self.assertEqual(out.result, "fail")
        self.assertIn("time limit", out.why)
        self.assertTrue(ticks.exists(), "the child never started")
        self.assertTrue(quiet(ticks), "a child still writes")

    def test_a_finished_cell_leaves_no_child_behind(self):
        ticks = self.tmp / "ticks"
        code = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, {str(CHILD)!r}, {str(ticks)!r}, 'child'], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(1); print('1 passed')")
        self.assertEqual(self.run_cell(cell(code)).result, "pass")
        self.assertTrue(quiet(ticks), "a child still writes")

    def test_the_outcome_names_the_head_and_the_time(self):
        out = self.run_cell(cell())
        self.assertEqual(out.head, "abc")
        self.assertGreaterEqual(out.seconds, 0)


class EnvironmentTests(CellCase):
    SECRETS = ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY",
               "TS_AUTHKEY", "AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK", "ES_PASSWORD", "APPLE_PASSWORD", "MY_PASSWORD",
               "GIT_ASKPASS", "GIT_CONFIG_COUNT", "VADGR_SECRET")

    def test_no_token_reaches_a_cell(self):
        environ = dict(os.environ, **{k: "secret-value" for k in self.SECRETS})
        for platform in ("windows", "linux", "macos"):
            env = A.scrubbed(environ, platform, self.home)
            self.assertFalse(set(self.SECRETS) & set(env), platform)
            self.assertNotIn("secret-value", repr(env))

    def test_lower_case_names_are_not_a_way_in(self):
        env = A.scrubbed({"path": "x", "gh_token": "secret-value", "PATH": "y"}, "linux", self.home)
        self.assertNotIn("gh_token", env)

    def test_the_tools_of_the_table_come_first_on_the_path(self):
        env = A.scrubbed({"PATH": "/usr/bin"}, "macos", Path("/h"))
        parts = env["PATH"].split(":")
        self.assertEqual(parts[-1], "/usr/bin")
        self.assertIn("/opt/homebrew/opt/rustup/bin", parts)
        self.assertIn("/h/tools/flutter/bin", parts)
        self.assertEqual(A.scrubbed({"Path": "C:/x"}, "windows", self.home)["PATH"].split(";")[-1], "C:/x")

    def test_a_cell_can_run_with_it(self):
        platform = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
        env = A.scrubbed(dict(os.environ, GH_TOKEN="secret-value"), platform, self.home)
        code = "import os; print('1 passed' if 'GH_TOKEN' not in os.environ else 'leak')"
        self.assertEqual(self.run_cell(cell(code), env).result, "pass")


class TableTests(unittest.TestCase):
    def test_the_table(self):
        for platform in ("windows", "linux", "macos"):
            cells = A.cells_for(platform)
            for product in ("vadgr", "vadgr-computer-use", "vadgr-mobile"):
                mine = [c for c in cells if c.product == product]
                self.assertTrue(any(c.makes for c in mine), (platform, product, "no build"))
                self.assertTrue(any(c.proof for c in mine), (platform, product, "no suite"))
        # What each platform owes once the product has the script that makes it.
        self.assertEqual({p: [c.needs_file for c in A.cells_for(p) if c.needs_file] for p in ("windows", "linux", "macos", "wsl")},
                         {"windows": ["packaging/windows/build.ps1"], "linux": ["packaging/linux/build.sh"],
                          "macos": ["packaging/macos/build.sh"], "wsl": ["packaging/wsl/build.sh"]})
        self.assertEqual([c.id for c in A.cells_for("wsl") if c.proof], ["wsl-throwaway"])

    def test_ids_are_unique_and_needs_come_before(self):
        for platform in ("windows", "linux", "macos"):
            seen = []
            for c in A.cells_for(platform):
                self.assertNotIn(c.id, seen)
                for need in c.needs:
                    self.assertIn(need, seen, c.id)
                seen.append(c.id)

    def test_the_throwaway_of_a_host_stays_in_its_own_home(self):
        (one,) = [c for c in A.CELLS if c.id == "wsl-throwaway"]
        self.assertEqual(one.command[-2:], ["--home", "{home}"])

    def test_no_cell_uses_a_shell(self):
        for c in A.CELLS:
            if c.command:
                self.assertNotIn(c.command[0], ("sh", "bash", "cmd", "powershell", "pwsh"), c.id)

    def test_each_cell_proves_something_or_is_a_preparation(self):
        for c in A.CELLS:
            self.assertEqual(sum(map(bool, (c.proof, c.makes, c.prepares, c.silent, c.needs_file))), 1, c.id)

    def test_only_a_check_that_prints_nothing_at_all_is_silent(self):
        self.assertEqual([c.id for c in A.CELLS if c.silent], ["vadgr-fmt"])

    def test_the_proofs_match_the_tools_own_words(self):
        said = {"vadgr-test": "test result: ok. 12 passed; 0 failed", "vadgr-clippy": "    Finished `dev` profile [x]",
                "vadgr-gates-windows": "835 passed, 2 skipped in 40s", "cua-broker-windows": "Windows broker clean smoke passed",
                "mobile-analyze-linux": "No issues found! (ran in 3.1s)", "mobile-test-linux": "00:31 +412 ~2: All tests passed!",
                "cua-go-linux": "--- PASS: TestRelay (0.00s)"}
        cells = {c.id: c for c in A.CELLS} | {"cua-go-linux": next(c for c in A.CELLS if c.id == "cua-go")}
        for name, text in said.items():
            self.assertGreaterEqual(A._count(cells[name].proof, text), 1, name)
            self.assertEqual(A._count(cells[name].proof, "nothing ran"), 0, name)
        self.assertEqual(A._count(cells["vadgr-test"].proof, "test result: FAILED. 12 passed; 1 failed"), 0)
        self.assertEqual(A._count(cells["mobile-test-linux"].proof, "00:31 +412 -1: Some tests failed."), 0)

    def test_every_lock_is_respected(self):
        for c in A.CELLS:
            if c.command and c.command[0] == "cargo" and c.command[1] in ("build", "test", "clippy"):
                self.assertIn("--locked", c.command, c.id)

    def test_the_goldens_are_never_run(self):
        tree = Path(__file__).resolve().parent / "no-such"
        with mock.patch.object(Path, "rglob", lambda self, p: [
                tree / "test" / "golden" / "a_test.dart", tree / "test" / "b_test.dart",
                tree / "test" / "x" / "c_test.dart"]):
            self.assertEqual(A.mobile_tests(tree), ["test/b_test.dart", "test/x/c_test.dart"])
        suite = next(c for c in A.CELLS if c.id == "mobile-test-linux")
        self.assertIs(suite.select, A.mobile_tests)


class AdmitTests(HubCase):
    def setUp(self):
        super().setUp()
        work = self.work()
        C.ensure_fork(work, "ORG/vadgr")
        C.ensure_clone(self.home / "repos" / "vadgr", self.url("vadgr-bot/vadgr"), self.url("ORG/vadgr"))

    def admit(self, *cells) -> list[A.Outcome]:
        with mock.patch.object(A, "CELLS", cells):
            return A.admit(self.work(), "linux", ["ORG/vadgr"])

    def test_admit(self):
        out = self.admit(cell(id="a"), cell("raise SystemExit(3)", id="b"), cell(id="c", needs=("b",)),
                         cell(id="d", needs=("a",)), cell(id="e", needs=("c",)))
        self.assertEqual([(o.id, o.result) for o in out],
                         [("a", "pass"), ("b", "fail"), ("c", "blocked"), ("d", "pass"), ("e", "blocked")])
        self.assertIn("b", out[2].why)

    def upstream(self, name: str) -> None:
        seed = self.tmp / "seed-ORG-vadgr"
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text("new", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", name)
        git(seed, "push", "-q", self.url("ORG/vadgr"), "main")

    def test_a_script_that_the_product_does_not_have_is_absent(self):
        owed = cell(id="p", command=[], proof=None, needs_file="packaging/x/build.sh")
        first = self.admit(owed, cell(id="a"))
        self.assertEqual([(o.id, o.result) for o in first], [("p", "absent"), ("a", "pass")])
        self.assertIn("packaging/x/build.sh", first[0].why)
        self.assertEqual(first[0].head, first[1].head)
        self.upstream("packaging/x/build.sh")
        then = self.admit(owed)
        self.assertEqual(then[0].result, "blocked")
        self.assertIn("packaging/x/build.sh", then[0].why)

    def test_a_product_that_cannot_be_read_is_not_one_without_the_script(self):
        (self.hub / "ORG" / "vadgr.git").rename(self.tmp / "gone")
        self.assertEqual(self.admit(cell(command=[], proof=None, needs_file="x"))[0].result, "fail")

    def test_a_cell_of_no_product_runs_with_no_upstream(self):
        (self.hub / "ORG" / "vadgr.git").rename(self.tmp / "gone")
        out = self.admit(cell(product=""))
        self.assertEqual((out[0].result, out[0].head), ("pass", ""))

    def test_the_worktree_is_the_upstream_head(self):
        seed = self.tmp / "seed-ORG-vadgr"
        (seed / "NEW").write_text("new", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "new upstream head")
        git(seed, "push", "-q", self.url("ORG/vadgr"), "main")
        head = git(seed, "rev-parse", "HEAD").stdout.strip()
        code = "import os; print('1 passed' if os.path.exists('NEW') else 'old')"
        out = self.admit(cell(code))
        self.assertEqual((out[0].result, out[0].head), ("pass", head))

    def test_a_dirty_old_worktree_is_replaced(self):
        self.admit(cell("open('left', 'w').write('x'); print('1 passed')"))
        out = self.admit(cell("import os; print('1 passed' if not os.path.exists('left') else 'dirty')"))
        self.assertEqual(out[0].result, "pass")

    def test_a_worktree_folder_git_does_not_know_is_replaced(self):
        tree = self.home / "worktrees" / "admission-vadgr"
        tree.mkdir(parents=True)
        (tree / "stray").write_text("x", encoding="utf-8")
        out = self.admit(cell("import os; print('1 passed' if not os.path.exists('stray') else 'dirty')"))
        self.assertEqual(out[0].result, "pass", out[0].why)

    def test_the_clone_itself_is_untouched(self):
        repo = self.home / "repos" / "vadgr"
        (repo / "work.txt").write_text("mine", encoding="utf-8")
        head = git(repo, "rev-parse", "HEAD").stdout
        self.admit(cell())
        self.assertEqual((repo / "work.txt").read_text(encoding="utf-8"), "mine")
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout, head)

    def test_an_unreachable_upstream_fails_its_cells_and_never_uses_an_old_head(self):
        self.admit(cell())
        (self.hub / "ORG" / "vadgr.git").rename(self.tmp / "gone")
        out = self.admit(cell(id="a"), cell(id="b"))
        self.assertEqual([o.result for o in out], ["fail", "fail"])
        self.assertIn("upstream", out[0].why)

    def test_cells_of_another_platform_do_not_run(self):
        self.assertEqual(self.admit(cell(platforms=("windows",))), [])


if __name__ == "__main__":
    unittest.main()
