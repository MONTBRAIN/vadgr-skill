import ast
import unittest
from pathlib import Path

from verify.documents import Unreadable
from verify.registries import CONCLUSIONS, REVIEW_STATES, TABLE, derive

SKILL = Path(__file__).resolve().parents[1]
ITEMS, REPO, PLAN = "gates/items.py", "gates/repo.py", "gates/plan.py"
DELIVERY, REVIEW, MODE = "gates/delivery.py", "gates/review.py", "verify/mode.py"
RECORDS, CHECKS = "verify/records.py", "verify/checks.py"
# Where the item machine, the mode and the green conclusions were before they moved into set one.
WAS_ITEMS, WAS_MODE, WAS_GREEN = "gates/items.py", "gates/mode.py", "gates/delivery.py"

RECORDS_TEXT = '''"""Records."""
import re

STATES = ("planned", "designed", "merged", "blocked")
TRANSITIONS = {"planned": ("designed",), "designed": ("merged",)}


def moves(state):
    return TRANSITIONS.get(state, ())
'''

ITEMS_TEXT = '''"""Items."""
import re

REQUIRED = {("planned", "designed"): ("iteration", "pairing"), ("designed", "merged"): ("code-review",)}
STEPS = ("analyze", "red")
BY_ANOTHER = {"code-review"}


def gate(move):
    return REQUIRED.get(move, ())
'''

REPO_TEXT = '''import re
from typing import Callable

PUBLIC = {"vadgr", "vadgr-computer-use"}
CELL_GATES = {("suites", "vadgr"): ("vadgr-test",), ("suites", "vadgr-mobile"): ("mobile-test",),
              ("format", "vadgr"): ("vadgr-fmt",)}
NONE = {("format", "vadgr-mobile"): "this repository has no formatter check"}
_SUBJECT = re.compile(r"\\A(feat|fix): \\S")
_PRIVATE = re.compile(r"private-notes", re.IGNORECASE)
_NO_CODE = re.compile(r"(^|/)tests/", re.MULTILINE | re.IGNORECASE)
_TESTS = re.compile(r"(^|/)tests/")


def _suites(c):
    return ""


GATES: dict[str, Callable[[object], str]] = {"suites": _suites, "format": _suites}
'''

PLAN_TEXT = '''import re

_SECTIONS = ("Purpose", "Test plan")
_STANDS_IN = re.compile(r"\\bTBD\\b", re.IGNORECASE | re.MULTILINE)
GATES = {"iteration": print, "pairing": print}
'''

DELIVERY_TEXT = '''GATES = {"ci": print, "evidence": print}
'''

CHECKS_TEXT = '''GREEN = ("success", "skipped", "neutral")
'''

REVIEW_TEXT = '''QUESTIONS = {("code-review", "spec"): "Does it do what it says?",
             ("closing", "odd"): "What looked odd?"}
'''

MODE_TEXT = '''FIVE = 5
_UNDECIDED = ("COMMENTED", "PENDING")
'''

FIXTURES = {RECORDS: RECORDS_TEXT, ITEMS: ITEMS_TEXT, REPO: REPO_TEXT, PLAN: PLAN_TEXT, DELIVERY: DELIVERY_TEXT,
            REVIEW: REVIEW_TEXT, MODE: MODE_TEXT, CHECKS: CHECKS_TEXT}


def g(path, *rest):
    return ("gate", path, *rest)


class RegistryTests(unittest.TestCase):
    def refused(self, path, text, why):
        with self.assertRaises(Unreadable) as raised:
            derive(path, text)
        self.assertIn(why, str(raised.exception))
        self.assertIsInstance(raised.exception, ValueError)

    def lost(self, path, base, head):
        return derive(path, base) - derive(path, head)

    def test_the_table_names_each_gate_script_and_its_registries_with_their_shapes(self):
        self.assertEqual(set(TABLE), {RECORDS, ITEMS, REPO, PLAN, DELIVERY, REVIEW, MODE, CHECKS})
        self.assertEqual(TABLE[RECORDS], [("STATES", "value"), ("TRANSITIONS", "value")])
        self.assertEqual(TABLE[ITEMS], [("REQUIRED", "value"), ("STEPS", "value"), ("BY_ANOTHER", "value")])
        self.assertEqual(TABLE[REPO], [("GATES", "keys"), ("CELL_GATES", "value"), ("NONE", "value"),
                                       ("PUBLIC", "value"), ("_SUBJECT", "pattern"), ("_PRIVATE", "pattern"),
                                       ("_NO_CODE", "pattern"), ("_TESTS", "pattern")])
        self.assertEqual(TABLE[PLAN], [("GATES", "keys"), ("_SECTIONS", "value"), ("_STANDS_IN", "pattern")])
        self.assertEqual(TABLE[DELIVERY], [("GATES", "keys")])
        self.assertEqual(TABLE[CHECKS], [("GREEN", "value")])
        self.assertEqual(TABLE[REVIEW], [("QUESTIONS", "value")])
        self.assertEqual(TABLE[MODE], [("FIVE", "value"), ("_UNDECIDED", "value")])

    def test_every_name_of_every_row_is_bound_at_its_path(self):
        for path, wanted in TABLE.items():
            module = ast.parse((SKILL / path).read_text(encoding="utf-8"))
            bound = {t.id for stmt in module.body if isinstance(stmt, (ast.Assign, ast.AnnAssign))
                     for t in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]) if isinstance(t, ast.Name)}
            for name, _ in wanted:
                with self.subTest(path=path, name=name):
                    self.assertIn(name, bound)

    def test_derive_over_the_real_files_raises_nothing(self):
        for path in TABLE:
            with self.subTest(path=path):
                self.assertTrue(derive(path, (SKILL / path).read_text(encoding="utf-8")))

    def test_the_moved_identifiers_are_at_their_new_paths_and_not_at_the_old(self):
        ids = set().union(*(derive(path, (SKILL / path).read_text(encoding="utf-8")) for path in TABLE))
        self.assertTrue({i for i in ids if i[1] == RECORDS and i[2] == "refused-move"})
        self.assertEqual({i[2] for i in ids if i[1] == MODE}, {"successful-a-iterations", "decides"})
        self.assertEqual({i for i in ids if i[1] == WAS_ITEMS and i[2] == "refused-move"}, set())
        self.assertEqual({i for i in ids if i[1] == WAS_MODE}, set())
        self.assertEqual({i for i in ids if i[1] == WAS_GREEN and i[2] == "not-green"}, set())
        self.assertEqual({i[2] for i in ids if i[1] == CHECKS}, {"not-green"})

    def test_the_lists_of_what_github_gives(self):
        self.assertEqual(CONCLUSIONS, ("action_required", "cancelled", "failure", "neutral", "skipped", "stale",
                                       "startup_failure", "success", "timed_out"))
        self.assertEqual(REVIEW_STATES, ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"))

    def test_records_give_refused_moves(self):
        self.assertEqual(derive(RECORDS, RECORDS_TEXT), {
            g(RECORDS, "refused-move", "planned", "merged"), g(RECORDS, "refused-move", "designed", "planned"),
            g(RECORDS, "refused-move", "merged", "planned"), g(RECORDS, "refused-move", "merged", "designed")})

    def test_items_gives_moves_steps_and_judges(self):
        self.assertEqual(derive(ITEMS, ITEMS_TEXT), {
            g(ITEMS, "move", "planned", "designed", "iteration"), g(ITEMS, "move", "planned", "designed", "pairing"),
            g(ITEMS, "move", "designed", "merged", "code-review"),
            g(ITEMS, "step", "analyze"), g(ITEMS, "step", "red"), g(ITEMS, "by-another", "code-review")})

    def test_repo_gives_gates_cells_exemptions_public_repositories_and_patterns(self):
        self.assertEqual(derive(REPO, REPO_TEXT), {
            g(REPO, "gate", "suites"), g(REPO, "gate", "format"),
            g(REPO, "cell", "suites", "vadgr", "vadgr-test"), g(REPO, "cell", "suites", "vadgr-mobile", "mobile-test"),
            g(REPO, "cell", "format", "vadgr", "vadgr-fmt"),
            g(REPO, "not-exempt", "suites", "vadgr"), g(REPO, "not-exempt", "suites", "vadgr-mobile"),
            g(REPO, "not-exempt", "format", "vadgr"),
            g(REPO, "public", "vadgr"), g(REPO, "public", "vadgr-computer-use"),
            g(REPO, "pattern", "subject", "\\A(feat|fix): \\S", ""),
            g(REPO, "pattern", "private", "private-notes", "IGNORECASE"),
            g(REPO, "pattern", "no_code", "(^|/)tests/", "IGNORECASE|MULTILINE"),
            g(REPO, "pattern", "tests", "(^|/)tests/", "")})

    def test_plan_delivery_review_and_mode(self):
        self.assertEqual(derive(PLAN, PLAN_TEXT), {
            g(PLAN, "gate", "iteration"), g(PLAN, "gate", "pairing"), g(PLAN, "section", "Purpose"),
            g(PLAN, "section", "Test plan"), g(PLAN, "pattern", "stands_in", "\\bTBD\\b", "IGNORECASE|MULTILINE")})
        self.assertEqual(derive(DELIVERY, DELIVERY_TEXT), {
            g(DELIVERY, "gate", "ci"), g(DELIVERY, "gate", "evidence")})
        self.assertEqual(derive(CHECKS, CHECKS_TEXT), {
            *(g(CHECKS, "not-green", c) for c in ("action_required", "cancelled", "failure", "stale",
                                                     "startup_failure", "timed_out"))})
        self.assertEqual(derive(REVIEW, REVIEW_TEXT), {
            g(REVIEW, "question", "code-review", "spec", "Does it do what it says?"),
            g(REVIEW, "question", "closing", "odd", "What looked odd?")})
        self.assertEqual(derive(MODE, MODE_TEXT), {
            g(MODE, "successful-a-iterations", "5"),
            *(g(MODE, "decides", s) for s in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"))})

    def test_a_mapping_whose_values_are_functions_is_read_for_its_keys_and_runs_nothing(self):
        text = 'GATES = {"ci": __import__("os").system("exit 3"), "evidence": open("x").read}\n'
        self.assertIn(g(DELIVERY, "gate", "ci"), derive(DELIVERY, text))

    def test_a_script_that_would_do_harm_when_run_is_only_read(self):
        text = 'import os\nos.remove("never")\nraise SystemExit(4)\n' + MODE_TEXT
        self.assertEqual(len(derive(MODE, text)), 4)

    def test_a_registry_changed_with_nothing_else_changed_loses_what_the_table_says(self):
        self.assertEqual(self.lost(ITEMS, ITEMS_TEXT, ITEMS_TEXT.replace('"iteration", "pairing"', '"iteration",')),
                         {g(ITEMS, "move", "planned", "designed", "pairing")})
        self.assertEqual(self.lost(RECORDS, RECORDS_TEXT, RECORDS_TEXT.replace('"planned": ("designed",)',
                                                                               '"planned": ("designed", "merged")')),
                         {g(RECORDS, "refused-move", "planned", "merged")})
        self.assertEqual(self.lost(REPO, REPO_TEXT, REPO_TEXT.replace(
            'NONE = {', 'NONE = {("suites", "vadgr-mobile"): "none", ')),
            {g(REPO, "not-exempt", "suites", "vadgr-mobile")})
        self.assertEqual(self.lost(CHECKS, CHECKS_TEXT, CHECKS_TEXT.replace('"neutral")', '"neutral", "stale")')),
                         {g(CHECKS, "not-green", "stale")})
        self.assertEqual(self.lost(MODE, MODE_TEXT, MODE_TEXT.replace('"PENDING")', '"PENDING", "DISMISSED")')),
                         {g(MODE, "decides", "DISMISSED")})
        self.assertEqual(self.lost(MODE, MODE_TEXT, MODE_TEXT.replace("FIVE = 5", "FIVE = 3")),
                         {g(MODE, "successful-a-iterations", "5")})
        self.assertEqual(self.lost(REPO, REPO_TEXT, REPO_TEXT.replace('"private-notes", re.IGNORECASE)', '"private-notes", re.ASCII)')),
                         {g(REPO, "pattern", "private", "private-notes", "IGNORECASE")})

    def test_a_gate_added_to_required_loses_nothing(self):
        head = ITEMS_TEXT.replace('("code-review",)}', '("code-review", "ci")}')
        self.assertEqual(self.lost(ITEMS, ITEMS_TEXT, head), set())
        self.assertIn(g(ITEMS, "move", "designed", "merged", "ci"), derive(ITEMS, head))

    def test_a_value_that_is_not_a_plain_literal_is_refused(self):
        for value in ('frozenset({"code-review"})', '{_CUA: ("x",)}', 'f"code-review"', "_NAMES",
                      '("a" + "b",)', '{"a": ["b"]}', '{"a": {"b": "c"}}', '({"a"},)', '(("a", ["b"]),)',
                      '("a", ...)', 'set()', '(1 + 2j,)', '("a",)[0:]', 'not ()', '{"a": ("b",), **{}}',
                      '(x := ("a",))', '[("a",)][0]', 'lambda: ("a",)', '("a" if 1 else "b",)'):
            with self.subTest(value=value):
                self.refused(ITEMS, ITEMS_TEXT.replace('BY_ANOTHER = {"code-review"}', f"BY_ANOTHER = {value}"),
                             "BY_ANOTHER")

    def test_tuples_inside_and_a_signed_number_are_plain_literals(self):
        text = REVIEW_TEXT.replace('QUESTIONS = {', 'QUESTIONS = {("a", "b"): "c", ')
        self.assertIn(g(REVIEW, "question", "a", "b", "c"), derive(REVIEW, text))
        self.assertEqual(len(derive(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = -5"))), 4)
        self.assertEqual(len(derive(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = +5"))), 4)
        self.assertEqual(derive(ITEMS, ITEMS_TEXT.replace('STEPS = ("analyze", "red")', 'STEPS = ["analyze"]'))
                         & {g(ITEMS, "step", "analyze"), g(ITEMS, "step", "red")}, {g(ITEMS, "step", "analyze")})
        nested = ITEMS_TEXT.replace('BY_ANOTHER = {"code-review"}', "BY_ANOTHER = {\"x\", (b'a', -1.5, None, True)}")
        self.refused(ITEMS, nested, "BY_ANOTHER")

    def test_a_sign_on_anything_but_a_number_is_refused(self):
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", 'FIVE = -"5"'), "FIVE")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = -(5,)"), "FIVE")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = --5"), "FIVE")

    def test_a_registry_whose_contents_the_table_cannot_read_is_refused(self):
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", 'FIVE = "5"'), "FIVE")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = True"), "FIVE")
        self.refused(ITEMS, ITEMS_TEXT.replace('STEPS = ("analyze", "red")', 'STEPS = ("analyze", 1)'), "STEPS")
        self.refused(ITEMS, ITEMS_TEXT.replace('REQUIRED = {("planned", "designed")', 'REQUIRED = {("planned",)'),
                     "REQUIRED")
        self.refused(RECORDS, RECORDS_TEXT.replace('TRANSITIONS = {"planned": ("designed",)',
                                                   'TRANSITIONS = {"planned": "designed"'), "TRANSITIONS")
        self.refused(REVIEW, REVIEW_TEXT.replace('"What looked odd?"', "3"), "QUESTIONS")
        self.refused(REPO, REPO_TEXT.replace('NONE = {("format", "vadgr-mobile")', 'NONE = {"format"'), "NONE")

    def test_a_keys_mapping_needs_a_display_of_plain_strings(self):
        for value in ('{"ci": print, **OTHER}', '{CI: print}', '{("ci",): print}', '{1: print}', 'dict(ci=print)',
                      '{f"ci": print}'):
            with self.subTest(value=value):
                self.refused(DELIVERY, DELIVERY_TEXT.replace('GATES = {"ci": print, "evidence": print}',
                                                             f"GATES = {value}"), "GATES")

    def test_a_pattern_with_no_flag_one_flag_and_two(self):
        ids = derive(REPO, REPO_TEXT)
        self.assertIn(g(REPO, "pattern", "tests", "(^|/)tests/", ""), ids)
        self.assertIn(g(REPO, "pattern", "private", "private-notes", "IGNORECASE"), ids)
        self.assertIn(g(REPO, "pattern", "no_code", "(^|/)tests/", "IGNORECASE|MULTILINE"), ids)
        three = REPO_TEXT.replace("re.MULTILINE | re.IGNORECASE", "(re.VERBOSE | re.DOTALL) | re.ASCII")
        self.assertIn(g(REPO, "pattern", "no_code", "(^|/)tests/", "ASCII|DOTALL|VERBOSE"), derive(REPO, three))

    def test_a_pattern_that_is_not_one_call_of_re_compile_with_a_literal_is_refused(self):
        for flag in ("re.I", "re.UNICODE"):
            with self.subTest(flag=flag):
                self.refused(REPO, REPO_TEXT.replace('_TESTS = re.compile(r"(^|/)tests/")', f'_TESTS = re.compile(r"x", {flag})'),
                             "the name re")
        for value in ('re.compile(r"x", 2)',
                      're.compile(r"x", flags=re.IGNORECASE)', 're.compile(r"x" + "y")', 're.compile(X)',
                      're.compile(r"x", re.IGNORECASE, 1)', 're.compile()', 're.compile(b"x")',
                      're.compile(r"x", re.IGNORECASE & re.MULTILINE)', 'r"x"', 'regex.compile(r"x")',
                      're.compile(r"x").pattern', 're.match(r"x")', 'compile(r"x")', 're.compile(f"x")',
                      're.compile(r"x", re.IGNORECASE | 2)', 're.compile(*X)'):
            with self.subTest(value=value):
                self.refused(REPO, REPO_TEXT.replace('_TESTS = re.compile(r"(^|/)tests/")', f"_TESTS = {value}"),
                             "_TESTS")

    def test_the_name_re_must_be_bound_only_by_one_top_level_import(self):
        for text in (REPO_TEXT.replace("import re\n", "import re as r\nre = r\n"),
                     REPO_TEXT.replace("import re\n", "import os\n"),
                     REPO_TEXT.replace("import re\n", "import re\nimport re\n"),
                     REPO_TEXT.replace("import re\n", "from sre import re\n"),
                     REPO_TEXT + "\n\ndef f():\n    import re\n",
                     REPO_TEXT + "\nre = None\n",
                     REPO_TEXT + "\nfor re in ():\n    pass\n",
                     REPO_TEXT.replace("import re\n", "import re.sub\n"),
                     REPO_TEXT.replace("import re\n", "if True:\n    import re\n")):
            with self.subTest(text=text[:60]):
                self.refused(REPO, text, "import re")
        self.assertTrue(derive(REPO, REPO_TEXT.replace("import re\n", "import os, re\n")))

    def test_a_registry_missing_or_bound_twice_is_refused(self):
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5\n", ""), "FIVE")
        self.refused(MODE, MODE_TEXT + "FIVE = 5\n", "FIVE")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = SIX = 5"), "FIVE")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE: int"), "FIVE")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "if True:\n    FIVE = 5"), "FIVE")
        self.assertEqual(len(derive(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE: int = 5"))), 4)

    def test_a_registry_bound_again_at_any_depth_is_refused(self):
        for extra in ("def f():\n    REQUIRED = {}\n", "REQUIRED += {}\n", "del REQUIRED\n",
                      "for REQUIRED in ():\n    pass\n", "with open('x') as REQUIRED:\n    pass\n",
                      "try:\n    pass\nexcept Exception as REQUIRED:\n    pass\n", "from gates import REQUIRED\n",
                      "import os as REQUIRED\n", "import REQUIRED.x\n", "def REQUIRED():\n    pass\n",
                      "class REQUIRED:\n    pass\n", "def f[REQUIRED]():\n    pass\n", "type REQUIRED = int\n",
                      "match 1:\n    case {'x': REQUIRED}:\n        pass\n", "match 1:\n    case [*REQUIRED]:\n        pass\n",
                      "match 1:\n    case {**REQUIRED}:\n        pass\n", "match 1:\n    case 1 as REQUIRED:\n        pass\n",
                      "def f():\n    global REQUIRED\n", "def f():\n    def g():\n        nonlocal REQUIRED\n",
                      "if (REQUIRED := 1):\n    pass\n", "x = [1 for REQUIRED in ()]\n",
                      "REQUIRED, x = 1, 2\n", "[REQUIRED] = [1]\n", "(*REQUIRED,) = ()\n",
                      "def f(REQUIRED):\n    pass\n", "f = lambda REQUIRED: 1\n", "def f(*, REQUIRED=1):\n    pass\n",
                      "class C[**REQUIRED]:\n    pass\n", "type T[*REQUIRED] = int\n", "REQUIRED: int\n"):
            with self.subTest(extra=extra):
                self.refused(ITEMS, ITEMS_TEXT + extra, "REQUIRED")

    def test_a_registry_changed_by_its_name_is_refused(self):
        for extra in ('REQUIRED[("a", "b")] = ()\n', 'del REQUIRED[("planned", "designed")]\n',
                      'REQUIRED[("a", "b")] += ()\n', "def f():\n    REQUIRED.clear()\n"):
            with self.subTest(extra=extra):
                self.refused(ITEMS, ITEMS_TEXT + extra, "REQUIRED")
        for method in ("append", "extend", "insert", "add", "update", "setdefault", "pop", "popitem", "remove",
                       "discard", "clear", "sort", "reverse", "difference_update", "intersection_update",
                       "symmetric_difference_update", "__setitem__", "__delitem__", "__ior__", "copy"):
            with self.subTest(method=method):
                self.refused(ITEMS, ITEMS_TEXT + f"BY_ANOTHER.{method}()\n", "BY_ANOTHER")
        self.refused(ITEMS, ITEMS_TEXT + "f = BY_ANOTHER.clear\n", "BY_ANOTHER")

    def test_a_keys_registry_and_a_pattern_bound_again_or_changed_are_refused(self):
        for extra in ('GATES["x"] = print\n', 'del GATES["suites"]\n', 'GATES.pop("suites")\n',
                      'GATES.__setitem__("x", print)\n', "def f(GATES):\n    pass\n"):
            with self.subTest(extra=extra):
                self.refused(REPO, REPO_TEXT + extra, "GATES")
        for extra in ("def f(_TESTS):\n    pass\n", "_TESTS = None\n", "del _TESTS\n", "async def _TESTS():\n    pass\n"):
            with self.subTest(extra=extra):
                self.refused(REPO, REPO_TEXT + extra, "_TESTS")
        self.refused(ITEMS, ITEMS_TEXT + "async def REQUIRED():\n    pass\n", "REQUIRED")

    def test_re_is_used_only_to_read_one_of_its_attributes(self):
        for extra in ("re.compile = None\n", "re.IGNORECASE = 0\n", "del re.compile\n", "re.compile += 1\n",
                      'setattr(re, "compile", print)\n', "x = re\n", "print(re)\n", 're.__dict__["compile"] = print\n',
                      're.__setattr__("compile", print)\n', "re.compile.__code__ = None\n", "re.purge()\n",
                      "x = re.compile.__name__\n"):
            with self.subTest(extra=extra):
                self.refused(REPO, REPO_TEXT + extra, "the name re")
        self.assertEqual(derive(REPO, REPO_TEXT + 'x = re.search("a", "b")\ny = re.escape("c")\n'),
                         derive(REPO, REPO_TEXT))

    def test_a_read_of_a_registry_is_not_a_change(self):
        text = (ITEMS_TEXT + 'x = REQUIRED.get(("a", "b"))\ny = REQUIRED[("planned", "designed")]\nz = list(STEPS)\n'
                "w = list(REQUIRED.items()) + list(REQUIRED.keys()) + list(REQUIRED.values())\n"
                'v = STEPS.count("red") + STEPS.index("red")\n')
        self.assertEqual(derive(ITEMS, text), derive(ITEMS, ITEMS_TEXT))
        self.assertTrue(derive(REPO, REPO_TEXT + 'x = _TESTS.search("tests/a") or _SUBJECT.match("fix: a")\n'))

    def test_a_change_through_another_name_is_the_review_checks(self):
        for extra in ("x = BY_ANOTHER\nx.clear()\n", "set.clear(BY_ANOTHER)\n", 'getattr(BY_ANOTHER, "clear")()\n'):
            with self.subTest(extra=extra):
                self.assertEqual(derive(ITEMS, ITEMS_TEXT + extra), derive(ITEMS, ITEMS_TEXT))

    def test_a_script_nested_too_deep_or_with_a_number_too_long_is_refused(self):
        # Too deep for the parser on every platform: Linux parses 5000 where Windows does not.
        for extra in ("x = " + "+".join(["1"] * 100000) + "\n", "x = " + "-" * 100000 + "1\n",
                      "x = a" + ".b" * 100000 + "\n"):
            with self.subTest(extra=extra[:20]):
                self.refused(MODE, MODE_TEXT + extra, "deep")
        flags = " | ".join(["re.ASCII"] * 1500)     # parses on every platform; too deep to derive
        self.refused(REPO, REPO_TEXT.replace('_TESTS = re.compile(r"(^|/)tests/")', f'_TESTS = re.compile(r"x", {flags})'),
                     "deep")
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = 0x" + "f" * 20000), "FIVE")

    def test_a_text_the_parser_refuses_as_a_value_is_refused(self):
        self.refused(MODE, MODE_TEXT + "x = '\ud800'\n", "parse")

    def test_signed_numbers_of_each_kind_are_plain(self):
        text = REPO_TEXT.replace('"this repository has no formatter check"}', "(-1.5, -2j, +3, b'x')}")
        self.assertTrue(derive(REPO, text))

    def test_a_star_import_at_any_depth_is_refused(self):
        self.refused(ITEMS, "from gates.extra import *\n" + ITEMS_TEXT, "star import")
        self.refused(ITEMS, ITEMS_TEXT + "def f():\n    from gates.extra import *\n", "star import")

    def test_a_script_that_does_not_parse_is_refused(self):
        self.refused(MODE, MODE_TEXT + "def (\n", "parse")
        self.refused(MODE, MODE_TEXT + "x = '\0'\n", "parse")

    def test_a_file_outside_the_table_is_not_read(self):
        self.assertEqual(derive("gates/desk.py", "def (\nfrom x import *\n"), set())
        self.assertEqual(derive("gates/extra.py", MODE_TEXT), set())
        self.assertEqual(derive("other/gates/mode.py", MODE_TEXT), set())
        self.assertEqual(derive(WAS_MODE, MODE_TEXT), set())

    def test_registries_of_another_script_are_not_read(self):
        self.assertEqual(derive(MODE, MODE_TEXT + "QUESTIONS = frozenset()\nQUESTIONS = 1\n"),
                         derive(MODE, MODE_TEXT))


    def test_a_bitwise_not_is_no_sign(self):
        self.refused(MODE, MODE_TEXT.replace("FIVE = 5", "FIVE = ~5"), "FIVE")

    def test_a_flag_of_another_module_is_refused(self):
        self.refused(REPO, REPO_TEXT.replace('"private-notes", re.IGNORECASE)', '"private-notes", os.IGNORECASE)'), "_PRIVATE")

    def test_transitions_from_a_key_that_is_no_state_is_refused(self):
        self.refused(RECORDS, RECORDS_TEXT.replace('TRANSITIONS = {"planned"', 'TRANSITIONS = {1: ("x",), "planned"'),
                     "TRANSITIONS")

    def test_a_gate_and_repository_with_no_cells_and_no_exemption_is_not_exempt(self):
        head = REPO_TEXT.replace('NONE = {("format", "vadgr-mobile"): "this repository has no formatter check"}', "NONE = {}")
        self.assertNotIn(g(REPO, "not-exempt", "format", "vadgr-mobile"), derive(REPO, REPO_TEXT))
        self.assertIn(g(REPO, "not-exempt", "format", "vadgr-mobile"), derive(REPO, head))

    def test_a_value_the_table_does_not_read_must_still_be_a_plain_literal(self):
        for value in ("...", '["no formatter"]', '{"why": "no formatter"}', '("a", ["b"])', '("a", {"b": "c"})'):
            with self.subTest(value=value):
                self.refused(REPO, REPO_TEXT.replace('"this repository has no formatter check"}', f"{value}}}"), "NONE")
        self.assertTrue(derive(REPO, REPO_TEXT.replace('"this repository has no formatter check"}', '("a", 1, None)}')))


    def test_a_read_method_assigned_or_deleted_is_refused(self):
        for extra in ("REQUIRED.get = None\n", "del REQUIRED.items\n", "REQUIRED.keys += 1\n"):
            with self.subTest(extra=extra):
                self.refused(ITEMS, ITEMS_TEXT + extra, "REQUIRED.")

    def test_a_read_method_that_is_not_called_at_once_is_refused(self):
        # A method holds its registry, so what reads it can also reach what changes it.
        for extra in ("REQUIRED.get.__self__.clear()\n", "held = REQUIRED.get\nheld.__self__.clear()\n", "print(REQUIRED.items)\n"):
            with self.subTest(extra=extra):
                self.refused(ITEMS, ITEMS_TEXT + extra, "REQUIRED.")
        self.assertTrue(derive(ITEMS, ITEMS_TEXT + "x = list(REQUIRED.items())\n"))

    def test_a_subscript_of_a_read_of_re_changed_is_refused(self):
        for extra in ("re.Pattern[0] = 1\n", 'del re.Match["x"]\n'):
            with self.subTest(extra=extra):
                self.refused(REPO, REPO_TEXT + extra, "the name re")
        self.assertTrue(derive(REPO, REPO_TEXT + "x: re.Pattern[str]\n"))

    def test_a_public_name_of_re_that_is_no_flag_is_refused_as_a_flag(self):
        for name in ("re.search", "re.escape", "re.Pattern"):
            with self.subTest(name=name):
                self.refused(REPO, REPO_TEXT.replace('_TESTS = re.compile(r"(^|/)tests/")', f'_TESTS = re.compile(r"x", {name})'),
                             "flag outside")


    def test_a_read_of_re_used_as_a_key_is_a_read(self):
        self.assertTrue(derive(REPO, REPO_TEXT + "x = {}\nx[re.Pattern] = 1\n"))

    def test_the_re_rule_holds_only_in_a_module_with_a_pattern_registry(self):
        self.assertEqual(derive(ITEMS, ITEMS_TEXT + "re.compile = None\n"), derive(ITEMS, ITEMS_TEXT))
        self.refused(REPO, REPO_TEXT + "re.compile = None\n", "the name re")

    def test_a_change_of_re_with_no_use_of_its_name_is_the_review_checks(self):
        for extra in ('import sys\nsys.modules["re"].compile = print\n', "f = re.compile\nf.__code__ = None\n"):
            with self.subTest(extra=extra):
                self.assertEqual(derive(REPO, REPO_TEXT + extra), derive(REPO, REPO_TEXT))


class RealGatesTests(unittest.TestCase):
    def setUp(self):
        self.ids = {path: derive(path, (SKILL / path).read_text(encoding="utf-8")) for path in TABLE}

    def kinds(self, path):
        return {i[2] for i in self.ids[path]}

    def test_each_script_derives_with_no_refusal_and_gives_each_kind_of_identifier(self):
        self.assertEqual(self.kinds(RECORDS), {"refused-move"})
        self.assertEqual(self.kinds(ITEMS), {"move", "step", "by-another"})
        self.assertEqual(self.kinds(REPO), {"gate", "cell", "not-exempt", "public", "pattern"})
        self.assertEqual(self.kinds(PLAN), {"gate", "section", "pattern"})
        self.assertEqual(self.kinds(DELIVERY), {"gate"})
        self.assertEqual(self.kinds(CHECKS), {"not-green"})
        self.assertEqual(self.kinds(REVIEW), {"question"})
        self.assertEqual(self.kinds(MODE), {"successful-a-iterations", "decides"})

    def test_the_identifiers_match_what_each_module_holds_when_it_runs(self):
        from gates import delivery, items, plan, repo, review
        from verify import checks, mode, records
        self.assertEqual({i[3:] for i in self.ids[ITEMS] if i[2] == "move"},
                         {(*move, gate) for move, gates in items.REQUIRED.items() for gate in gates})
        self.assertEqual({i[3] for i in self.ids[ITEMS] if i[2] == "by-another"}, set(items.BY_ANOTHER))
        self.assertEqual({i[3:] for i in self.ids[RECORDS]},
                         {(a, b) for a in records.STATES for b in records.STATES if a != b and "blocked" not in (a, b)}
                         - {(a, b) for a, to in records.TRANSITIONS.items() for b in to})
        self.assertEqual({i[3] for i in self.ids[REPO] if i[2] == "gate"}, set(repo.GATES))
        self.assertEqual({i[3:] for i in self.ids[REPO] if i[2] == "cell"},
                         {(*key, cell) for key, cells in repo.CELL_GATES.items() for cell in cells})
        self.assertEqual(len([i for i in self.ids[REPO] if i[2] == "not-exempt"]), 7)
        self.assertEqual({i[3] for i in self.ids[REPO] if i[2] == "pattern"},
                         {"subject", "private", "no_code", "tests"})
        self.assertIn(g(REPO, "pattern", "subject", repo._SUBJECT.pattern, ""), self.ids[REPO])
        self.assertIn(g(PLAN, "pattern", "stands_in", plan._STANDS_IN.pattern, "IGNORECASE|MULTILINE"),
                      self.ids[PLAN])
        self.assertEqual({i[3] for i in self.ids[PLAN] if i[2] == "gate"}, set(plan.GATES))
        self.assertEqual({i[3] for i in self.ids[DELIVERY] if i[2] == "gate"}, set(delivery.GATES))
        self.assertEqual({i[3] for i in self.ids[CHECKS] if i[2] == "not-green"},
                         set(CONCLUSIONS) - set(checks.GREEN))
        self.assertEqual({i[3:5] for i in self.ids[REVIEW]}, set(review.QUESTIONS))
        self.assertEqual(len(self.ids[REVIEW]), 18)
        self.assertIn(g(MODE, "successful-a-iterations", str(mode.FIVE)), self.ids[MODE])
        self.assertEqual({i[3] for i in self.ids[MODE] if i[2] == "decides"},
                         set(REVIEW_STATES) - set(mode._UNDECIDED))


if __name__ == "__main__":
    unittest.main()
