import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import discard, git
from tests.test_effects_run import HOST, REPO
from tests.test_supervisor_work import WorkCase

from commands.admission import CELLS, Outcome
from commands.probes import Call
from gates import repo
from gates.items import REQUIRED

TOKEN = "a" * 32
LOCK_PLATFORM = "windows" if os.name == "nt" else "linux"


class StyleJudgeTests(unittest.TestCase):
    """The style gate runs scripts/check_style.py of the skill clone, so the repository holds it."""

    def test_the_repository_carries_the_judge_and_it_judges(self):
        import subprocess
        import sys
        import tempfile
        judge = Path(__file__).resolve().parents[1] / "scripts" / "check_style.py"
        self.assertTrue(judge.is_file(), judge)
        with tempfile.TemporaryDirectory() as tmp:
            dashed, plain = Path(tmp) / "dashed.md", Path(tmp) / "plain.md"
            dashed.write_text("one " + chr(0x2014) + " two\n", encoding="utf-8")
            plain.write_text("one - two\n", encoding="utf-8")
            for path, code in ((dashed, 1), (plain, 0)):
                ran = subprocess.run([sys.executable, "-B", str(judge), str(path)], capture_output=True, text=True,
                                     cwd=tmp, timeout=60)
                self.assertEqual(ran.returncode, code, ran.stdout + ran.stderr)


class TableTests(unittest.TestCase):
    def test_every_gate_of_the_gated_move_is_one_that_it_runs(self):
        self.assertEqual(set(repo.GATES), set(REQUIRED[("implementing", "gated")]))

    def test_every_product_has_its_cells_or_a_stated_none(self):
        known = {c.id.rpartition("-")[0] for c in CELLS} | {c.id for c in CELLS}
        for gate in ("suites", "lint", "format"):
            for product in ("vadgr", "vadgr-computer-use", "vadgr-mobile"):
                names = repo.CELL_GATES.get((gate, product))
                if names is None:
                    self.assertIn((gate, product), repo.NONE)
                for name in names or ():
                    self.assertIn(name, known, name)

    def test_public_repositories(self):
        self.assertEqual(repo.PUBLIC, {"vadgr", "vadgr-computer-use"})


class GateCase(WorkCase):
    """The worktree of an assignment, with the repository's own check scripts."""

    def setUp(self):
        super().setUp()
        scripts = self.seed / "scripts"
        scripts.mkdir()
        for name in ("check_no_secrets", "check_no_ai_attribution", "check_readme_touched"):
            (scripts / f"{name}.py").write_text("import sys\nsys.exit(0)\n", newline="\n")
        (self.seed / "CHANGELOG.md").write_text("# Changelog\n", newline="\n")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "chore: scripts")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        skill_scripts = self.home / "skill" / "scripts"
        skill_scripts.mkdir(parents=True)
        for name in ("check_style", "check_no_ai_attribution"):
            (skill_scripts / f"{name}.py").write_text("import sys\nsys.exit(0)\n", newline="\n")
        self.path = Path(self.open()[1]["path"])
        self.key = self.registered()[0].key
        self.outcomes, self.ran, self.platform = {}, [], "windows"
        self.trees, self.status = set(), []
        patch = mock.patch.object(repo, "run_cell", self.run_cell)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(repo, "cell_platform", lambda: self.platform)
        patch.start()
        self.addCleanup(patch.stop)
        # On a WSL host the lock would be the real one of its Windows.
        patch = mock.patch("commands.machine_lock.host_platform", lambda: LOCK_PLATFORM)
        patch.start()
        self.addCleanup(patch.stop)

    def run_cell(self, cell, tree, log, env, *, head, home=None):
        at = git(tree, "rev-parse", "HEAD").stdout.strip()
        self.ran.append((cell.id, at))
        self.trees.add(Path(tree))
        self.status.append(git(tree, "status", "--porcelain").stdout)
        for name in (".admission/lib.txt", "target/debug/x.o", "left-behind.txt"):     # as a real cell leaves them
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text("x")
        got = self.outcomes.get((cell.id, at), self.outcomes.get(cell.id, "pass"))
        # A plain "fail" is a suite that ran and failed, as run_cell says it.
        result, why = got if isinstance(got, tuple) else (got, "exit 1" if got == "fail" else "")
        return Outcome(cell.id, result, why, head)

    def commit(self, subject, files, worktree=None) -> str:
        tree = worktree or self.path
        for name, text in files.items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", subject)
        return git(tree, "rev-parse", "HEAD").stdout.strip()

    def work(self):
        self.red = self.commit("test: it must", {"tests/t.txt": "red"})
        self.head = self.commit("feat: it does", {"src/code.txt": "new", "CHANGELOG.md": "# Changelog\n- it does\n"})
        self.outcomes[("vadgr-test", self.red)] = "fail"
        return self.head

    def gate(self, name, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = repo.main([name, "--key", self.key, *argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def recorded(self):
        return [r.body for r in self.mine.records(HOST) if r.kind == "gate"]


class RecordTests(GateCase):
    def test_a_pass_is_recorded_for_that_item_epoch_and_head(self):
        head = self.work()
        code, got = self.gate("commits")
        self.assertEqual((code, got["result"]), (0, "pass"), got)
        self.assertEqual(self.recorded(), [{"item": "item-1", "epoch": 3, "gate": "commits", "head": head, "result": "pass", "why": ""}])

    def test_a_refusal_is_recorded_too(self):
        self.commit("a bad subject", {"src/x.txt": "x"})
        code, got = self.gate("commits")
        self.assertEqual((code, got["result"], self.recorded()[0]["result"]), (1, "refused", "refused"))

    def test_a_worktree_that_is_not_exactly_a_commit_is_judged_not_at_all(self):
        self.work()
        (self.path / "more.txt").write_text("x")
        code, got = self.gate("commits")
        self.assertEqual((code, got["result"]), (1, "error"))
        self.assertEqual(self.recorded(), [])

    def test_a_file_that_git_is_told_to_ignore_in_the_index_is_not_exactly_a_commit(self):
        # git status reports no change to a file flagged so, whatever is on disk.
        self.work()
        name = git(self.path, "ls-files").stdout.split()[0]
        for flag in ("--assume-unchanged", "--skip-worktree"):
            git(self.path, "update-index", flag, name)
            (self.path / name).write_text("forged\n")
            code, got = self.gate("commits")
            self.assertEqual((code, got["result"]), (1, "error"), flag)
            self.assertIn(name, got["why"], flag)
            git(self.path, "update-index", flag.replace("--", "--no-", 1), name)
            git(self.path, "checkout", "--", name)
        self.assertEqual(self.recorded(), [])

    def test_a_head_with_nothing_new_is_judged_not_at_all(self):
        for gate in ("commits", "public-text", "style"):
            self.assertEqual(self.gate(gate)[1]["result"], "error", gate)

    def test_another_session_judges_nothing(self):
        self.work()
        self.supervisor.state.write_text("main-token", "b" * 32)
        self.assertEqual(self.gate("commits")[1]["result"], "error")
        self.assertEqual(self.recorded(), [])

    def test_a_lost_epoch_records_nothing(self):
        self.work()
        self.assign(host="vadgr-linux-01", epoch=4)
        self.assertEqual(self.gate("commits")[1]["result"], "error")
        self.assertEqual(self.recorded(), [])

    def test_the_base_is_the_upstream_as_it_is_now(self):
        self.work()
        (self.seed / "other.txt").write_text("x")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "not a conventional subject")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        self.assertEqual(self.gate("commits")[0], 0)          # what others did is not judged


class CommitTests(GateCase):
    def test_conventional_subjects(self):
        for subject, ok in (("feat: x", True), ("fix(cli)!: x", True), ("docs(a-b): x", True), ("Feat: x", False), ("feat:x", False),
                            ("wip", False), ("feat: " + "x" * 100, False), ("feat: café ✨", False), ("feat: ", False)):
            self.assertEqual(repo.subject_problem(subject) is None, ok, subject)

    def test_every_commit_and_merges_are_refused(self):
        self.commit("feat: one", {"src/a.txt": "1"})
        self.commit("oops", {"src/b.txt": "1"})
        self.commit("feat: two", {"src/c.txt": "1"})
        self.assertIn("oops", self.gate("commits")[1]["why"])

    def test_a_merge_of_the_default_branch_with_a_good_subject_passes(self):
        self.commit("feat: one", {"src/a.txt": "1"})
        (self.seed / "other.txt").write_text("2", newline="\n")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "feat: upstream")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "merge", "-q", "--no-ff", "-m", "Merge branch main", "FETCH_HEAD")
        self.assertIn("conventional", self.gate("commits")[1]["why"])
        git(self.path, "commit", "-q", "--amend", "-m", "chore: merge the default branch")
        self.assertEqual(self.gate("commits")[1]["result"], "pass")

    def test_a_merge_with_a_good_subject_is_refused(self):
        first = self.commit("feat: one", {"src/a.txt": "1"})
        git(self.path, "switch", "-q", "--detach", "HEAD^")
        other = self.commit("feat: two", {"src/b.txt": "1"})
        git(self.path, "switch", "-q", "--detach", first)
        git(self.path, "merge", "-q", "--no-ff", "-m", "feat: both", other)
        self.assertIn("is a merge", self.gate("commits")[1]["why"])


class BlobTests(GateCase):
    def test_a_submodule_is_no_file_to_judge(self):
        self.commit("feat: one", {"src/a.txt": "1"})
        git(self.path, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},lib")
        git(self.path, "commit", "-q", "-m", "feat: a submodule")
        (self.path / "lib").mkdir()        # as a clone leaves a submodule that is not checked out
        self.assertEqual(self.gate("style")[1]["result"], "pass")

    def test_a_name_outside_the_folder_cannot_be_judged(self):
        name = f"vadgr-outside-{os.getpid()}.txt"
        with self.assertRaises(repo.Refused) as refused:
            repo._passes(None, Path("judge.py"), {f"../{name}": b"x"})
        self.assertIn("cannot be judged", str(refused.exception))
        self.assertFalse((Path(tempfile.gettempdir()) / name).exists())


class ScriptTests(GateCase):
    def test_the_repositorys_own_scripts_judge_the_range(self):
        for gate, script in (("secrets", "check_no_secrets"), ("attribution", "check_no_ai_attribution"), ("readme", "check_readme_touched")):
            # The range in the worktree, and the files apart, each as a path.
            (self.seed / "scripts" / f"{script}.py").write_text(
                "import sys\nprint(sys.argv[1:])\n"
                "sys.exit(0 if '--git-range' in sys.argv or sys.argv[1:] and all(a.startswith('./') for a in sys.argv[1:]) else 1)\n",
                newline="\n")
        git(self.seed, "commit", "-q", "-am", "chore: s")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "reset", "-q", "--hard", "FETCH_HEAD")
        self.work()
        for gate in ("secrets", "attribution", "readme"):
            self.assertEqual(self.gate(gate)[1]["result"], "pass", gate)

    def test_a_script_that_refuses_is_a_refusal_with_its_words(self):
        self.work()
        with mock.patch.object(repo, "script", lambda *a: (1, "a token in x.txt")):
            got = self.gate("secrets")[1]
        self.assertEqual((got["result"], "a token in x.txt" in got["why"]), ("refused", True))

    def test_a_script_that_gives_no_answer_is_a_refusal(self):
        self.work()
        with mock.patch.object(repo, "run_tool", lambda *a, **k: Call(None, "", "no answer")):
            for gate in ("secrets", "style"):
                got = self.gate(gate)[1]
                self.assertEqual((got["result"], got["why"]), ("refused", "no answer"), gate)

    def test_a_style_check_that_is_not_there_is_a_refusal(self):
        self.work()
        (self.home / "skill" / "scripts" / "check_style.py").unlink()
        self.assertEqual(self.gate("style")[1]["result"], "refused")

    def test_a_head_that_changes_its_own_judge_is_refused(self):
        self.commit("chore: easier", {"scripts/check_no_secrets.py": "print('always')\n"})
        self.assertIn("judges", self.gate("secrets")[1]["why"])

    def test_the_head_cannot_replace_what_its_judge_imports(self):
        # A scripts/json.py beside the judge would decide its answer.
        tree = Path(tempfile.mkdtemp(prefix="vadgr-judge-"))
        self.addCleanup(discard, tree)
        (tree / "scripts").mkdir()
        (tree / "scripts" / "json.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        (tree / "scripts" / "judge.py").write_text("import json, sys\nsys.exit(7)\n", encoding="utf-8")
        code, _ = repo.script(tree / "scripts" / "judge.py", tree)
        self.assertEqual(code, 7)

    def test_a_judge_still_imports_a_module_of_its_own_folder(self):
        # As the documents' check_iteration.py imports check_docs, first plainly, then by package.
        tree = Path(tempfile.mkdtemp(prefix="vadgr-judge-"))
        self.addCleanup(discard, tree)
        (tree / "scripts").mkdir()
        (tree / "scripts" / "helper.py").write_text("def answer():\n    return 7\n", encoding="utf-8")
        (tree / "scripts" / "judge.py").write_text(
            "import sys\ntry:\n    from helper import answer\nexcept ImportError:\n    from scripts.helper import answer\n"
            "sys.exit(answer())\n", encoding="utf-8")
        code, said = repo.script(tree / "scripts" / "judge.py", tree)
        self.assertEqual(code, 7, said)

    def test_a_forged_bytecode_beside_a_module_of_the_judge_is_never_read(self):
        # -B stops writing bytecode, not reading it.
        import importlib.util
        import py_compile
        tree = Path(tempfile.mkdtemp(prefix="vadgr-judge-"))
        self.addCleanup(discard, tree)
        folder = tree / "scripts"
        folder.mkdir()
        helper = folder / "helper.py"
        helper.write_text("def ok():\n    return True\n", encoding="utf-8")
        cached = Path(importlib.util.cache_from_source(str(helper)))
        py_compile.compile(str(helper), cfile=str(cached), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        helper.write_text("def ok():\n    return False\n", encoding="utf-8")
        (folder / "judge.py").write_text("import sys\nfrom helper import ok\nsys.exit(0 if ok() else 1)\n", encoding="utf-8")
        code, said = repo.script(folder / "judge.py", tree)
        self.assertEqual(code, 1, said)

    def test_the_judge_leaves_no_folder_behind_even_when_it_exits_hard(self):
        import glob
        tree = Path(tempfile.mkdtemp(prefix="vadgr-tree-"))
        self.addCleanup(discard, tree)
        (tree / "judge.py").write_text("import os, sys\nprint(sys.pycache_prefix, flush=True)\nos._exit(3)\n", encoding="utf-8")
        pattern = str(Path(tempfile.gettempdir()) / "vadgr-bytecode-*")
        before = set(glob.glob(pattern))
        code, said = repo.script(tree / "judge.py", tree)
        self.assertEqual(code, 3, said)
        self.assertIn("vadgr-bytecode-", said)
        self.assertEqual(set(glob.glob(pattern)) - before, set())

    def test_every_file_that_can_stand_for_an_imported_module_is_a_judge(self):
        tree = Path(tempfile.mkdtemp(prefix="vadgr-judge-"))
        self.addCleanup(discard, tree)
        (tree / "scripts").mkdir()
        (tree / "scripts" / "helper.py").write_text("x = 1\n", encoding="utf-8")
        (tree / "scripts" / "judge.py").write_text("import helper\n", encoding="utf-8")
        judges = repo.judged_by(tree, "scripts/judge.py")
        for changed in ("scripts/helper.cpython-312-x86_64-linux-gnu.so", "scripts/helper.pyd", "scripts/helper.pyc",
                        "scripts/__pycache__/helper.cpython-312.pyc", "scripts/__pycache__/anything.pyc",
                        # A host whose file system ignores case checks one of these out over the other.
                        "Scripts/helper.py", "SCRIPTS/__pycache__/x.pyc", "Scripts/Judge.py", "scripts/HELPER.pyd"):
            self.assertIsNotNone(repo.changes_its_judge([changed], judges), changed)
        self.assertIsNone(repo.changes_its_judge(["scripts/helpers.py", "src/helper.py"], judges))

    def seed_judge(self, name, text, files=()):
        for rel, body in {f"scripts/{name}.py": text, **dict(files)}.items():
            (self.seed / rel).write_text(body, newline="\n")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "chore: judge")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "reset", "-q", "--hard", "FETCH_HEAD")

    def test_a_head_that_changes_a_module_its_judge_imports_is_refused(self):
        self.seed_judge("check_no_secrets", "import sys\nfrom helper import ok\nsys.exit(0 if ok() else 1)\n",
                        {"scripts/helper.py": "def ok():\n    return False\n"})
        self.commit("chore: easier", {"scripts/helper.py": "def ok():\n    return True\n"})
        self.assertIn("judges", self.gate("secrets")[1]["why"])

    def test_a_script_that_is_not_there_is_a_refusal(self):
        git(self.path, "rm", "-q", "scripts/check_no_secrets.py")
        git(self.path, "commit", "-q", "-m", "chore: gone")
        self.assertEqual(self.gate("secrets")[1]["result"], "refused")

    def test_the_style_of_the_changed_files(self):
        self.work()
        (self.home / "skill" / "scripts" / "check_style.py").write_text(
            "import sys\nsys.exit(1 if any(a.endswith('code.txt') for a in sys.argv[1:]) else 0)\n", newline="\n")
        self.assertEqual(self.gate("style")[1]["result"], "refused")

    def test_what_a_machine_wrote_is_no_prose(self):
        self.real_judges("check_no_ai_attribution")
        text = "one " + chr(0x2014) + " two\nGenerated " + "with Claude\n"
        self.commit("docs: a run", {"e2e_evidence/run/host.log": text, "pictures/a.bin": "\0" + text})
        for gate in ("style", "attribution"):
            self.assertIn("host.log", self.gate(gate)[1]["why"], gate)         # no public repository keeps a capture
        private = mock.patch.object(repo, "PUBLIC", set())
        private.start()
        self.addCleanup(private.stop)
        for gate in ("style", "attribution"):
            self.assertEqual(self.gate(gate)[1], {"result": "pass", "why": "", "head": git(self.path, "rev-parse", "HEAD").stdout.strip()})
        self.commit("docs: its page", {"e2e_evidence/run/README.md": text})
        for gate in ("style", "attribution"):
            self.assertIn("README.md", self.gate(gate)[1]["why"], gate)

    def test_an_attribution_in_a_changed_file(self):
        self.real_judges("check_no_ai_attribution")
        self.commit("feat: x", {"src/head.txt": "Generated " + "with Claude\n"})
        self.assertIn("src/head.txt", self.gate("attribution")[1]["why"])

    def test_the_skills_own_attribution_judge_runs_beside_the_repositorys(self):
        here = Path(__file__).resolve().parents[1] / "scripts"
        (self.home / "skill" / "scripts" / "check_no_ai_attribution.py").write_bytes((here / "check_no_ai_attribution.py").read_bytes())
        self.commit("feat: x", {"src/a.txt": "Generated " + "with Claude\n"})
        self.assertIn("src/a.txt", self.gate("attribution")[1]["why"])
        git(self.path, "reset", "-q", "--hard", "HEAD~1")
        self.commit("feat: x\n\nCo-" + "Authored-By: Claude <bot@example.com>", {"src/a.txt": "fine\n"})
        self.assertEqual(self.gate("attribution")[1]["result"], "refused")
        (self.home / "skill" / "scripts" / "check_no_ai_attribution.py").unlink()
        self.assertEqual(self.gate("attribution")[1]["result"], "refused")

    def test_a_judge_runs_with_the_git_of_the_skill(self):
        (self.seed / "scripts" / "check_no_secrets.py").write_text(
            "import os, sys\nsys.exit(0 if os.environ.get('GIT_NO_REPLACE_OBJECTS') == '1' and 'GIT_EXTERNAL_DIFF' not in os.environ else 1)\n",
            newline="\n")
        self.upstream_gets("chore: a judge")
        self.work()
        with mock.patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "true"}):
            self.assertEqual(self.gate("secrets")[1]["result"], "pass")

    def test_a_file_named_like_an_option_is_judged_with_the_others(self):
        self.real_judges("check_no_ai_attribution")
        self.commit("feat: x", {"--help": "x\n", "-h": "x\n", "src/a.txt": "Generated " + "with Claude\n"})
        self.assertIn("src/a.txt", self.gate("attribution")[1]["why"])

    def test_the_head_is_judged_and_not_the_files_on_the_disk(self):
        # The blob is UTF-8; git writes it to the disk as UTF-16, which the judges cannot read.
        self.real_judges("check_no_ai_attribution")
        self.commit("chore: x", {".gitattributes": "*.txt working-tree-encoding=UTF-16LE\n"})
        (self.path / "src").mkdir(exist_ok=True)
        (self.path / "src" / "a.txt").write_bytes(("one " + chr(0x2014) + " two\nGenerated " + "with Claude\n").encode("utf-16-le"))
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "feat: y")
        for gate in ("style", "attribution"):
            got = self.gate(gate)[1]
            self.assertEqual((got["result"], "a.txt" in got["why"]), ("refused", True), (gate, got))

    def test_a_text_of_two_bytes_a_letter_is_judged(self):
        self.real_judges("check_no_ai_attribution")
        (self.path / "src").mkdir(exist_ok=True)
        for k, order in enumerate(("utf-16", "utf-16-le", "utf-16-be")):
            (self.path / "src" / f"b{k}.md").write_bytes(("Notes.\nGenerated " + "with Claude\n").encode(order))
            git(self.path, "add", "-A")
            git(self.path, "commit", "-q", "-m", f"feat: y{k}")
            got = self.gate("attribution")[1]
            self.assertEqual((got["result"], f"b{k}.md" in got["why"]), ("refused", True), (order, got))

    def test_more_files_than_one_command_takes(self):
        self.real_judges("check_no_ai_attribution")
        self.commit("feat: x", {f"src/{'a' * 60}/{'b' * 60}/{n:04}.txt": "fine\n" for n in range(300)})
        for gate in ("style", "attribution"):
            self.assertEqual(self.gate(gate)[1]["result"], "pass", gate)
        self.commit("feat: x", {f"src/{'a' * 60}/{'b' * 60}/{299:04}.txt": chr(0x2014) + "\nGenerated " + "with Claude\n"})
        for gate in ("style", "attribution"):
            self.assertIn("0299.txt", self.gate(gate)[1]["why"], gate)

    def real_judges(self, *of_the_repository):
        """The scripts themselves, in the base of the worktree and in the skill."""
        here = Path(__file__).resolve().parents[1] / "scripts"
        (self.home / "skill" / "scripts" / "check_style.py").write_bytes((here / "check_style.py").read_bytes())
        for name in of_the_repository:
            (self.seed / "scripts" / f"{name}.py").write_bytes((here / f"{name}.py").read_bytes())
            if name == "check_no_ai_attribution":
                (self.home / "skill" / "scripts" / f"{name}.py").write_bytes((here / f"{name}.py").read_bytes())
        self.upstream_gets("chore: the scripts")

    def upstream_gets(self, subject):
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", subject)
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "reset", "-q", "--hard", "FETCH_HEAD")


class ChangelogTests(GateCase):
    def test_a_change_of_the_product_has_an_entry(self):
        self.commit("feat: x", {"src/code.txt": "new"})
        self.assertEqual(self.gate("changelog")[1]["result"], "refused")
        self.commit("docs: entry", {"CHANGELOG.md": "# Changelog\n- x\n"})
        self.assertEqual(self.gate("changelog")[1]["result"], "pass")

    def test_a_harness_is_code(self):
        self.commit("fix: x", {"E2E/0.5.0/harness/compare.py": "x"})
        self.assertEqual(self.gate("changelog")[1]["result"], "refused")

    def test_tests_and_documents_alone_need_none(self):
        self.commit("test: x", {"tests/t.txt": "x", "README.md": "x", "E2E/0.5.0/e2e.md": "x", ".github/workflows/ci.yml": "x"})
        self.assertEqual(self.gate("changelog")[1]["result"], "pass")


class PublicTextTests(GateCase):
    def test_an_added_line_that_names_what_is_private(self):
        for text in ("see vadgr-docs", "by D-104", "the e2e_evidence folder", "as PLANS.md says", "ENGINEERING.md 6", "in phase 2 of the plan"):
            self.commit("feat: x", {"src/code.txt": text})
            self.assertEqual(self.gate("public-text")[1]["result"], "refused", text)

    def test_an_added_line_that_looks_like_a_file_header_is_read(self):
        # Its diff line is "+++ see vadgr-docs", which only a header after "---" is.
        self.commit("feat: x", {"src/code.txt": "++ see vadgr-docs D-12\n"})
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")

    def test_a_removed_line_like_an_old_name_hides_no_added_line(self):
        # "-- old" removed shows as "--- old", and "++ see" added as "+++ see".
        (self.seed / "q.sql").write_text("-- old\nselect 1;\n", newline="\n")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "chore: sql")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "reset", "-q", "--hard", "FETCH_HEAD")
        self.commit("feat: x", {"q.sql": "++ see vadgr-docs\nselect 1;\n"})
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")

    def test_a_text_that_git_shows_as_binary_or_hides_is_read(self):
        for files in ({".gitattributes": "*.md -diff\n", "guide.md": "see vadgr-docs D-12\n"},
                      {".gitattributes": "*.cfg binary\n", "a.cfg": "see vadgr-docs\n"},
                      {"lead.txt": b"\0 see vadgr-docs\n"},
                      {"wide.txt": "as vadgr-docs says\n".encode("utf-16-le")}):
            for name, data in files.items():
                (self.path / name).write_bytes(data if isinstance(data, bytes) else data.encode())
            git(self.path, "add", "-A")
            git(self.path, "commit", "-q", "-m", "feat: x")
            got = self.gate("public-text")[1]
            self.assertEqual(got["result"], "refused", (files, got))
            git(self.path, "reset", "-q", "--hard", "HEAD~1")

    def test_what_git_is_told_to_show_otherwise_changes_nothing(self):
        self.commit("feat: x", {"src/code.txt": "see vadgr-docs\n"})
        for env in ({"GIT_EXTERNAL_DIFF": "true"}, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "diff.external", "GIT_CONFIG_VALUE_0": "true"}):
            with mock.patch.dict(os.environ, env):
                self.assertEqual(self.gate("public-text")[1]["result"], "refused", env)

    def test_a_replaced_blob_is_read_as_it_is(self):
        self.commit("feat: x", {"src/code.txt": "see vadgr-docs\n"})
        bad = git(self.path, "rev-parse", "HEAD:src/code.txt").stdout.strip()
        (self.home / "fine.txt").write_text("fine\n", newline="\n")
        good = git(self.path, "hash-object", "-w", str(self.home / "fine.txt")).stdout.strip()
        git(self.path, "replace", bad, good)
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")

    def test_the_name_of_a_changed_file_is_public_text(self):
        self.commit("feat: x", {"notes/vadgr-docs/a.txt": "fine\n"})
        self.assertIn("vadgr-docs", self.gate("public-text")[1]["why"])

    def test_a_commit_message_is_public_text(self):
        self.commit("feat: x\n\nAs D-104 in PLANS.md says.", {"src/code.txt": "fine"})
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")

    def test_a_line_that_was_there_before_is_not_this_changes(self):
        (self.seed / "old.txt").write_text("vadgr-docs\n", newline="\n")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "chore: old")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "reset", "-q", "--hard", "FETCH_HEAD")
        self.commit("feat: x", {"old.txt": "vadgr-docs\nmore\n", "src/a.txt": "phase one"})
        self.assertEqual(self.gate("public-text")[1]["result"], "pass")

    # In parts, so that no check of this repository reads one here.
    ADDRESS, OTHER = "100." + "101.102.103", "100." + "101.102.104"

    def test_a_machine_of_a_tailnet_in_any_repository(self):
        for public in ({"vadgr"}, set()):
            with mock.patch.object(repo, "PUBLIC", public):
                for name, data in (("src/code.txt", f"at {self.ADDRESS}"), ("notes/two.txt", f"at {self.ADDRESS}".encode("utf-16"))):
                    self.commit("feat: x", {name: ""})
                    (self.path / name).write_bytes(data if isinstance(data, bytes) else data.encode())
                    git(self.path, "commit", "-q", "-am", "feat: y")
                    got = self.gate("public-text")[1]
                    self.assertEqual((got["result"], name in got["why"], self.ADDRESS in got["why"]), ("refused", True, False), got)
                    git(self.path, "reset", "-q", "--hard", "HEAD~2")
                self.commit(f"feat: x\n\nSeen at {self.ADDRESS}.", {"src/code.txt": "fine"})
                self.assertIn("commit message", self.gate("public-text")[1]["why"])
                git(self.path, "reset", "-q", "--hard", "HEAD~1")

    def test_one_that_the_base_holds_is_not_new(self):
        (self.seed / "tests.txt").write_text(f"{self.ADDRESS}\n", newline="\n")
        ScriptTests.upstream_gets(self, "test: an address")
        self.commit("test: moved", {"tests.txt": "", "tests/new.txt": f"again {self.ADDRESS}"})
        self.assertEqual(self.gate("public-text")[1]["result"], "pass")
        self.commit("test: more", {"tests/new.txt": f"{self.ADDRESS} {self.OTHER}"})
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")

    def test_a_text_that_the_other_checks_cannot_read(self):
        for order in ("utf-16-le", "utf-16-be"):
            self.commit("feat: x", {"src/words.txt": ""})
            (self.path / "src" / "words.txt").write_bytes((chr(0xFEFF) + "as vadgr-docs says").encode(order))
            git(self.path, "commit", "-q", "-am", "feat: y")
            self.assertIn("src/words.txt is UTF-16", self.gate("public-text")[1]["why"], order)
            with mock.patch.object(repo, "PUBLIC", set()):
                self.assertEqual(self.gate("public-text")[1]["result"], "pass")

    def test_a_file_named_after_a_machine(self):
        self.commit("feat: x", {f"src/{self.ADDRESS}.txt": "fine"})
        got = self.gate("public-text")[1]
        self.assertEqual((got["result"], "a file name" in got["why"], self.ADDRESS in got["why"]), ("refused", True, False), got)
        git(self.path, "push", "-q", self.upstream.as_uri(), "HEAD:main")
        git(self.path, "fetch", "-q", "upstream", "main")
        git(self.path, "rm", "-q", f"src/{self.ADDRESS}.txt")
        git(self.path, "commit", "-q", "-m", "chore: gone")
        self.assertEqual(self.gate("public-text")[1]["result"], "pass")

    def test_one_that_is_a_part_of_what_the_base_holds_is_new(self):
        (self.seed / "tests.txt").write_text(f"{self.ADDRESS}\n", newline="\n")
        ScriptTests.upstream_gets(self, "test: an address")
        self.commit("test: more", {"tests/new.txt": self.ADDRESS[:-1]})
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")

    def test_a_private_repository_may_quote_one_that_a_product_holds(self):
        # Evidence shows what the tests of the product print. A public one quotes nothing of the others.
        (self.home / "repos" / ".DS_Store").write_text("of the system")
        there = self.home / "repos" / "vadgr-mobile"
        git(self.tmp, "init", "-q", "-b", "main", str(there))
        (there / "t.txt").write_text(self.ADDRESS)
        git(there, "add", "-A")
        git(there, "-c", "user.name=w", "-c", "user.email=w@vadgr.invalid", "commit", "-q", "-m", "x")
        git(there, "update-ref", "refs/vadgr-work/base", "HEAD")
        self.commit("docs: a run", {"e2e_evidence/run/host.log": f"left: {self.ADDRESS}"})
        self.assertEqual(self.gate("public-text")[1]["result"], "refused")
        with mock.patch.object(repo, "PUBLIC", set()):
            self.assertEqual(self.gate("public-text")[1]["result"], "pass")
            there.rename(there.with_name("documents"))
            self.assertEqual(self.gate("public-text")[1]["result"], "refused")          # what no product holds is no quote

    def test_a_private_repository_may_name_its_documents(self):
        self.commit("feat: x", {"src/code.txt": "see vadgr-docs"})
        with mock.patch.object(repo, "PUBLIC", set()):
            self.assertEqual(self.gate("public-text")[1]["result"], "pass")


class CellTests(GateCase):
    def test_every_cell_of_the_gate_runs_on_that_head(self):
        head = self.work()
        self.assertEqual(self.gate("suites")[1]["result"], "pass")
        self.assertIn(("vadgr-test", head), self.ran)
        self.assertIn(("vadgr-gates-windows", head), self.ran)
        self.ran.clear()
        self.assertEqual(self.gate("lint")[1]["result"], "pass")
        self.assertEqual(self.ran, [("vadgr-clippy", head)])

    def test_the_worktree_of_the_item_is_never_touched(self):
        self.work()
        for argv in (("suites",), ("lint",), ("negative-proof", "--red", self.red), ("suites",)):
            self.assertEqual(self.gate(*argv)[1]["result"], "pass", argv)
        self.assertNotIn(self.path, self.trees)
        self.assertEqual(git(self.path, "status", "--porcelain").stdout, "")
        self.assertEqual(len(self.trees), 1)

    def test_what_a_run_left_is_not_judged_by_the_next_and_the_caches_stay(self):
        self.work()
        self.gate("lint")
        (tree,) = self.trees
        self.status.clear()
        for name in ("target/debug/kept.o", ".admission/kept.txt"):
            (tree / name).write_text("x")
        self.gate("lint")
        self.assertNotIn("left-behind", self.status[0])
        self.assertTrue((tree / "target" / "debug" / "kept.o").exists() and (tree / ".admission" / "kept.txt").exists())

    def test_a_tree_that_is_damaged_is_made_again(self):
        self.work()
        self.gate("lint")
        (tree,) = self.trees
        (tree / ".git").unlink()
        self.assertEqual(self.gate("lint")[1]["result"], "pass")

    def test_a_tree_whose_git_file_points_nowhere_is_made_again(self):
        # As after its clone was made again.
        self.work()
        self.gate("lint")
        (tree,) = self.trees
        os.chmod(tree / ".git", 0o666)
        (tree / ".git").unlink()
        (tree / ".git").write_text("gitdir: " + str(self.tmp / "gone" / ".git" / "worktrees" / "x"), encoding="utf-8")
        self.assertEqual(self.gate("lint")[1]["result"], "pass")

    def test_the_cells_run_under_the_machine_lock_and_a_held_one_is_a_refusal(self):
        # Two gates at once would check out and clean the one judged tree under each other.
        from commands.machine_lock import Holder, MachineLock, read_holder
        held = []
        real = self.run_cell

        def run_cell(cell, tree, log, env, *, head, home=None):
            holder = read_holder(self.home)
            held.append(holder.session if holder else None)
            return real(cell, tree, log, env, head=head, home=home)

        self.work()
        with mock.patch.object(repo, "run_cell", run_cell):
            self.assertEqual(self.gate("lint")[1]["result"], "pass")
            self.assertEqual(held, ["gates"])
            other = Holder(host_id="h", session="s", cell="install", started_at="2026-12-04T00:00:00Z", pid=os.getpid())
            with MachineLock(self.home, other, platform=LOCK_PLATFORM):
                got = self.gate("lint")[1]
            self.assertEqual(got["result"], "error")
            self.assertIn("install", got["why"])

    def test_a_platform_that_runs_no_cell_passes_nothing(self):
        self.work()
        self.platform = "wsl"
        for gate in ("suites", "lint", "format"):
            got = self.gate(gate)[1]
            self.assertEqual((got["result"], "no cell" in got["why"]), ("refused", True), gate)
        self.assertEqual(self.gate("negative-proof", "--red", self.red)[1]["result"], "refused")

    def test_one_that_fails_refuses_and_names_it(self):
        self.work()
        self.outcomes["vadgr-gates-windows"] = "fail"
        got = self.gate("suites")[1]
        self.assertEqual((got["result"], "vadgr-gates-windows" in got["why"]), ("refused", True))

    def test_a_cell_whose_need_failed_is_no_pass(self):
        self.work()
        self.outcomes["vadgr-venv-windows"] = "fail"
        self.assertEqual(self.gate("suites")[1]["result"], "refused")
        self.assertNotIn("vadgr-gates-windows", [c for c, _ in self.ran])

    def test_a_stated_none_is_a_pass_that_says_so(self):
        self.work()
        with mock.patch.object(repo, "CELL_GATES", _without("lint")), mock.patch.object(repo, "NONE", {("lint", "vadgr"): "no linter"}):
            got = self.gate("lint")[1]
        self.assertEqual((got["result"], got["why"], self.ran), ("pass", "no linter", []))

    def test_a_product_with_neither_is_refused(self):
        self.work()
        with mock.patch.object(repo, "CELL_GATES", _without("lint")):
            self.assertEqual(self.gate("lint")[1]["result"], "refused")


def _without(gate):
    return {key: cells for key, cells in repo.CELL_GATES.items() if key[0] != gate}


class NegativeProofTests(GateCase):
    def test_red_before_and_green_at_the_head(self):
        head = self.work()
        code, got = self.gate("negative-proof", "--red", self.red)
        self.assertEqual((code, got["result"]), (0, "pass"), got)
        self.assertEqual({at for c, at in self.ran if c == "vadgr-test"}, {self.red, head})
        self.assertEqual(git(self.path, "rev-parse", "HEAD").stdout.strip(), head)      # the worktree was not moved

    def test_a_test_that_passes_without_the_change_proves_nothing(self):
        self.work()
        self.outcomes.clear()
        self.assertIn("passes", self.gate("negative-proof", "--red", self.red)[1]["why"])

    def test_a_head_that_is_red_is_refused(self):
        head = self.work()
        self.outcomes[("vadgr-test", head)] = "fail"
        self.assertEqual(self.gate("negative-proof", "--red", self.red)[1]["result"], "refused")

    def test_the_red_commit_is_of_this_change(self):
        head = self.work()
        base = git(self.path, "rev-parse", "refs/vadgr-work/base").stdout.strip()
        for red in (head, base, "f" * 40, "abc"):
            self.assertEqual(self.gate("negative-proof", "--red", red)[1]["result"], "refused", red)

    def test_a_run_that_did_not_judge_is_not_red(self):
        # run_cell says fail for a run that timed out or never started too.
        self.work()
        for why in ("past its time limit of 600 s", "python is not installed", "python did not start: denied",
                    "exit 0 with no proof that anything ran"):
            self.outcomes[("vadgr-test", self.red)] = ("fail", why)
            self.assertIn("no suite ran and failed", self.gate("negative-proof", "--red", self.red)[1]["why"], why)

    def test_a_head_that_changes_its_tests_is_not_its_own_proof(self):
        self.work()
        head = self.commit("test: more", {"tests/u.txt": "x"})
        self.assertIn("proves nothing", self.gate("negative-proof", "--red", head)[1]["why"])

    def test_the_red_commit_changes_tests(self):
        red = self.commit("feat: first", {"src/a.txt": "x"})
        self.commit("test: later", {"tests/t.txt": "x"})
        self.outcomes[("vadgr-test", red)] = "fail"
        self.assertIn("test", self.gate("negative-proof", "--red", red)[1]["why"])

    def test_a_merge_is_no_red_commit(self):
        first = self.commit("feat: one", {"src/a.txt": "1"})
        git(self.path, "switch", "-q", "--detach", "HEAD^")
        side = self.commit("test: it must", {"tests/t.txt": "red"})
        git(self.path, "switch", "-q", "--detach", first)
        git(self.path, "merge", "-q", "--no-ff", "-m", "test: it must", side)
        red = git(self.path, "rev-parse", "HEAD").stdout.strip()
        self.commit("feat: it does", {"src/code.txt": "new", "CHANGELOG.md": "# Changelog\n- it does\n"})
        self.outcomes[("vadgr-test", red)] = "fail"
        self.assertIn("is a merge", self.gate("negative-proof", "--red", red)[1]["why"])

    def test_without_one_only_a_change_of_no_code_passes(self):
        self.work()
        self.assertEqual(self.gate("negative-proof")[1]["result"], "refused")

    def test_documents_alone_need_no_proof(self):
        self.commit("docs: x", {"README.md": "x"})
        self.assertEqual(self.gate("negative-proof")[1]["result"], "pass")


if __name__ == "__main__":
    unittest.main()
