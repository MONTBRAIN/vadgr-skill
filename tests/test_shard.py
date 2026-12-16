import ast
import io
import re
import shutil
import sys
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path

from tests import shard as S

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"


def top_imports(tree: ast.Module) -> list[str]:
    """The first name of each absolute import run when the module loads: every statement but the
    body of a function, which runs only when called."""
    out, todo = [], list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            out += [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            out.append(node.module.split(".")[0])
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            todo += [c for c in ast.iter_child_nodes(node) if isinstance(c, (ast.stmt, ast.excepthandler, ast.match_case))]
    return out


def foreign(source: str) -> list[str]:
    """What a module imports when it loads that neither the standard library nor this repository has:
    a package of this repository, or a script a test puts on its path."""
    ours = {p.parent.name for p in ROOT.glob("*/*.py")} | {p.stem for p in ROOT.glob("scripts/*.py")}
    return [name for name in top_imports(ast.parse(source)) if name not in sys.stdlib_module_names | ours]


def case(name: str) -> unittest.TestCase:
    return type(name, (unittest.TestCase,), {"test_it": lambda self: None})("test_it")


def modules(count: int) -> unittest.TestSuite:
    """A discovered suite: one suite for each module, each holding one class suite."""
    return unittest.TestSuite(unittest.TestSuite([unittest.TestSuite([case(f"M{i}")])]) for i in range(count))


def names(suite: unittest.TestSuite) -> list[str]:
    out = []
    for module in suite:
        for cls in module:
            out += [type(test).__name__ for test in cls]
    return out


class PartTests(unittest.TestCase):
    def test_every_module_is_in_exactly_one_shard(self):
        for count in (1, 2, 7, 120):
            for n in (1, 2, 3, 4, 5):
                parts = [names(S.part(modules(count), k, n, {})) for k in range(1, n + 1)]
                flat = [name for part in parts for name in part]
                self.assertEqual(sorted(flat), sorted(f"M{i}" for i in range(count)), (count, n))
                self.assertEqual(len(flat), len(set(flat)), (count, n))

    def test_the_modules_go_in_turn(self):
        # With equal weights, as with no table.
        self.assertEqual(names(S.part(modules(7), 1, 3, {})), ["M0", "M3", "M6"])
        self.assertEqual(names(S.part(modules(7), 2, 3, {})), ["M1", "M4"])
        self.assertEqual(names(S.part(modules(7), 3, 3, {})), ["M2", "M5"])

    def test_one_shard_is_the_whole_suite(self):
        self.assertEqual(names(S.part(modules(5), 1, 1)), [f"M{i}" for i in range(5)])
        self.assertEqual(names(S.part(modules(5), 1, 1, {})), [f"M{i}" for i in range(5)])

    def test_a_module_with_no_test_still_takes_its_turn(self):
        suite = modules(4)
        suite._tests.insert(0, unittest.TestSuite())
        self.assertEqual(names(S.part(suite, 1, 2, {})), ["M1", "M3"])
        self.assertEqual(names(S.part(suite, 2, 2, {})), ["M0", "M2"])


class WeightTests(unittest.TestCase):
    """The shards take the modules by their time, so no shard ends far after the others."""

    def suite(self, weights: dict) -> unittest.TestSuite:
        return unittest.TestSuite(unittest.TestSuite([unittest.TestSuite([case(name)])]) for name in weights)

    def test_a_slow_module_has_a_shard_of_its_own(self):
        weights = {"M0": 10, "M1": 1, "M2": 1, "M3": 1, "M4": 1, "M5": 1}
        named = {f"tests.{k}": v for k, v in weights.items()}
        with unittest.mock.patch.object(S, "_module", lambda suite: "tests." + names(unittest.TestSuite([suite]))[0]):
            self.assertEqual(names(S.part(self.suite(weights), 1, 2, named)), ["M0"])
            self.assertEqual(names(S.part(self.suite(weights), 2, 2, named)), ["M1", "M2", "M3", "M4", "M5"])
            last = {f"tests.M{i}": 10 if i == 5 else 1 for i in range(6)}
            self.assertEqual(names(S.part(self.suite(dict.fromkeys(f"M{i}" for i in range(6))), 1, 2, last)), ["M5"])

    def test_a_module_the_table_does_not_know_weighs_the_middle_one(self):
        named = {"tests.M0": 1, "tests.M1": 5, "tests.M2": 9}
        with unittest.mock.patch.object(S, "_module", lambda suite: "tests." + names(unittest.TestSuite([suite]))[0]):
            # M3 weighs 5: M2 alone, then M1 and M3, then M0 on the lighter.
            parts = [names(S.part(self.suite({"M0": 0, "M1": 0, "M2": 0, "M3": 0}), k, 2, named)) for k in (1, 2)]
        self.assertEqual(parts, [["M0", "M2"], ["M1", "M3"]])

    def test_every_module_holds_only_its_own_tests(self):
        # A test class imported into another module runs twice, and the shards weigh that module
        # under the other one's name. Borrow its methods through the module instead.
        suite = unittest.TestLoader().discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
        for module in suite:
            self.assertLessEqual(len({type(test).__module__ for test in S._tests(module)}), 1,
                                 sorted({type(test).__module__ for test in S._tests(module)}))

    def test_every_module_is_in_the_table(self):
        self.assertEqual(sorted(S.times()), sorted(f"tests.{p.stem}" for p in (ROOT / "tests").glob("test_*.py")))

    def test_the_table_names_only_modules_that_are_there(self):
        there = {f"tests.{p.stem}" for p in (ROOT / "tests").glob("test_*.py")}
        self.assertLessEqual(set(S.times()), there)

    def test_the_table_balances_the_suite_of_this_repository(self):
        weights, suite = S.times(), unittest.TestLoader().discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
        for n in (2, 4):
            loads = [sum(weights.get(S._module(m), 0) for m in S.part(suite, k, n)) for k in range(1, n + 1)]
            self.assertLess(max(loads) - min(loads), max(weights.values()), (n, loads))


class World:
    """A folder with a test package of three modules, the second of which fails when FAIL is set.
    Discovery gives the package's own empty suite first, so shard 1 of 2 holds it and the second
    module, and shard 2 of 2 holds the first and the third."""

    def __init__(self, fail: bool = False, empty: bool = False):
        self.top = Path(tempfile.mkdtemp())
        self.package = f"shard_{uuid.uuid4().hex}"
        folder = self.top / self.package
        folder.mkdir()
        (folder / "__init__.py").write_text("")
        if not empty:
            for i, body in enumerate(("pass", "self.fail('red')" if fail else "pass", "pass")):
                (folder / f"test_m{i}.py").write_text(
                    "import unittest\n\n\nclass T(unittest.TestCase):\n"
                    f"    def test_a(self):\n        {body}\n\n    def test_b(self):\n        pass\n")
        self.start = str(folder)

    def close(self):
        for name in [m for m in sys.modules if m == self.package or m.startswith(self.package + ".")]:
            del sys.modules[name]
        while str(self.top) in sys.path:
            sys.path.remove(str(self.top))
        shutil.rmtree(self.top)


class RunTests(unittest.TestCase):
    def world(self, **keys) -> World:
        world = World(**keys)
        self.addCleanup(world.close)
        return world

    def run_shard(self, world: World, k: int, n: int) -> tuple[int, str]:
        stream = io.StringIO()
        code = S.run(k, n, start=world.start, top=str(world.top), stream=stream)
        return code, stream.getvalue()

    def test_a_passing_shard_exits_zero_and_runs_only_its_modules(self):
        world = self.world()
        code, text = self.run_shard(world, 1, 2)
        self.assertEqual(code, 0, text)
        self.assertIn("Ran 2 tests", text)
        code, text = self.run_shard(world, 2, 2)
        self.assertEqual(code, 0, text)
        self.assertIn("Ran 4 tests", text)

    def test_a_failing_test_exits_one(self):
        world = self.world(fail=True)
        code, text = self.run_shard(world, 1, 2)
        self.assertEqual(code, 1, text)
        self.assertIn("red", text)
        code, text = self.run_shard(world, 2, 2)
        self.assertEqual(code, 0, text)

    def test_a_shard_with_no_test_exits_one(self):
        world = self.world(empty=True)
        code, text = self.run_shard(world, 1, 1)
        self.assertEqual(code, 1)
        self.assertIn("no test", text)
        world = self.world()
        code, text = self.run_shard(world, 5, 5)
        self.assertEqual(code, 1)
        self.assertIn("no test", text)


class ArgumentTests(unittest.TestCase):
    def test_a_shard_is_k_of_n(self):
        self.assertEqual(S.shard_of("1/1"), (1, 1))
        self.assertEqual(S.shard_of("3/4"), (3, 4))
        self.assertEqual(S.shard_of("4/4"), (4, 4))

    def test_anything_else_is_refused(self):
        for text in ("0/3", "4/3", "3", "a/b", "1/0", "-1/3", "1/3/5", "1/3/", "", " 1/3", "1 /3", "１/3"):
            with self.subTest(text=text), self.assertRaises(SystemExit) as raised:
                S.shard_of(text)
            self.assertNotEqual(raised.exception.code, 0)

    def test_main_takes_one_argument(self):
        for argv in (["shard"], ["shard", "1/2", "x"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised:
                S.main(argv)
            self.assertNotEqual(raised.exception.code, 0)


def matrix(text: str) -> list[dict]:
    """The include entries of the suite job: each `- os:` line opens an entry of `key: value` lines."""
    entries = []
    for line in text.splitlines():
        found = re.fullmatch(r"\s*(-\s+)?(os|minutes|shard):\s*(\S+)\s*", line)
        if not found:
            continue
        if found.group(1):
            entries.append({})
        entries[-1][found.group(2)] = found.group(3).strip('"')
    return entries


class TopImportsTests(unittest.TestCase):
    def test_every_import_run_at_load_is_named_and_a_functions_is_not(self):
        source = ("import a.b, c\nfrom d.e import f\nfrom . import g\nfrom .h import i\n"
                  "if x:\n    import j\nelse:\n    import k\n"
                  "try:\n    import m\nexcept E:\n    import n\nelse:\n    import o\nfinally:\n    import p\n"
                  "with q:\n    import r\nclass S:\n    import t\nfor u in v:\n    import w\n"
                  "match aa:\n    case 1:\n        import bb\n"
                  "def x():\n    import y\nasync def z():\n    import zz\n")
        self.assertEqual(sorted(top_imports(ast.parse(source))),
                         ["a", "bb", "c", "d", "j", "k", "m", "n", "o", "p", "r", "t", "w"])

    def test_only_a_tool_outside_the_standard_library_and_this_repository_is_foreign(self):
        # A module file of this repository is no package: `github` is effects/github.py, and PyGithub.
        source = "import json\nimport yaml\nfrom verify import cells\nimport scan\nfrom tests import shard\nimport github\n"
        self.assertEqual(sorted(foreign(source)), ["github", "yaml"])


class CiTests(unittest.TestCase):
    def setUp(self):
        self.text = CI.read_text(encoding="utf-8")
        self.entries = matrix(self.text)

    def test_each_system_runs_every_shard_once(self):
        systems = {}
        for entry in self.entries:
            self.assertEqual(set(entry), {"os", "minutes", "shard"}, entry)
            systems.setdefault(entry["os"], []).append(S.shard_of(entry["shard"]))
        self.assertEqual(set(systems), {"ubuntu-latest", "macos-latest", "windows-latest"})
        for system, shards in systems.items():
            n = shards[0][1]
            self.assertEqual(sorted(shards), [(k, n) for k in range(1, n + 1)], system)

    def test_the_suite_step_runs_the_shard_of_the_entry(self):
        runs = re.findall(r"^\s*run:\s*(.+)$", self.text, flags=re.M)
        self.assertEqual(runs, ["python -m tests.shard ${{ matrix.shard }}"])
        self.assertNotIn("unittest discover", self.text)

    def test_every_job_runs_on_the_system_of_its_entry(self):
        self.assertIn("runs-on: ${{ matrix.os }}", self.text)

    def test_a_red_shard_cannot_pass(self):
        self.assertNotIn("continue-on-error", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s*(-\s+)?if:")

    def test_every_job_has_a_time_limit_from_its_entry(self):
        self.assertIn("timeout-minutes: ${{ matrix.minutes }}", self.text)
        for entry in self.entries:
            self.assertTrue(entry["minutes"].isdigit() and 0 < int(entry["minutes"]) <= 120, entry)

    def test_every_test_module_loads_with_nothing_installed(self):
        # The step installs nothing, so a module's own imports name only the standard library and
        # this repository; a tool only a host has is imported inside the function that needs it.
        found = [(path.name, name) for path in sorted((ROOT / "tests").glob("*.py"))
                 for name in foreign(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
