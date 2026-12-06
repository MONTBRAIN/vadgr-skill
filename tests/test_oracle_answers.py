"""The one seam the oracle reads git and GitHub through, and what keeps the oracle pure."""

import ast
import subprocess
import sys
import unittest
from pathlib import Path

from tests.test_effects_kinds import FakeApi

from gates import mode as M
from gates.desk import Unjudged
from oracle import answers as A
from verify.closure import File, closure, roots

ROOT = Path(__file__).resolve().parent.parent

PATH = "repos/o/r/pulls?state=all&"


def page(n, size, created="2027-01-01T00:00:00Z"):
    return [{"number": n * 1000 + k, "created_at": created} for k in range(size)]


class AnswersTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()

    def at(self, number):
        return f"{PATH}per_page={A.PAGE}&page={number}"

    def test_every_page_is_read_down_to_a_short_one(self):
        self.api.answers[self.at(1)] = page(1, A.PAGE)
        self.api.answers[self.at(2)] = page(2, 3)
        self.assertEqual(len(A.listed(self.api, PATH)), A.PAGE + 3)
        self.assertEqual(self.api.asked, [self.at(1), self.at(2)])

    def test_the_reading_stops_at_a_page_that_ends_before_until(self):
        self.api.answers[self.at(1)] = page(1, A.PAGE, created="2026-01-01T00:00:00Z")
        self.assertEqual(len(A.listed(self.api, PATH, until="2026-06-01T00:00:00Z")), A.PAGE)
        self.assertEqual(self.api.asked, [self.at(1)])

    def test_a_page_that_is_not_a_list_of_objects_is_refused(self):
        for body in ({"a": 1}, [1, 2], None):
            with self.subTest(body=body):
                self.api.answers[self.at(1)] = body
                with self.assertRaises(ValueError):
                    A.listed(self.api, PATH)

    def test_a_failed_answer_is_refused(self):
        self.api.answers[self.at(1)] = 502
        with self.assertRaisesRegex(ValueError, "502"):
            A.listed(self.api, PATH)

    def test_more_pages_than_the_cap_are_refused(self):
        for n in range(1, A.PAGES + 2):
            self.api.answers[self.at(n)] = page(n, A.PAGE)
        with self.assertRaisesRegex(ValueError, "more than"):
            A.listed(self.api, PATH)
        self.assertEqual(len(self.api.asked), A.PAGES)

    def test_the_gates_raise_unjudged_with_the_same_message(self):
        self.api.answers[self.at(1)] = {"a": 1}
        with self.assertRaises(ValueError) as pure:
            A.listed(self.api, PATH)
        with self.assertRaises(Unjudged) as gates:
            M.listed(self.api, PATH)
        self.assertEqual(str(gates.exception), str(pure.exception))
        self.api.answers[self.at(1)] = page(1, 2)
        self.assertEqual(M.listed(self.api, PATH), A.listed(self.api, PATH))


class PureTests(unittest.TestCase):
    """The oracle is set one code: what it executes stays inside verify/ and oracle/."""

    def tracked(self) -> dict:
        """Every file git tracks at the commit checked out, with its mode and its bytes."""
        listing = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "-r", "-z", "HEAD"], capture_output=True,
                                 check=True).stdout
        entries = []
        for row in filter(None, listing.split(b"\0")):
            meta, _, path = row.partition(b"\t")
            mode, kind, blob = meta.decode().split()
            if kind == "blob":
                entries.append((path.decode("utf-8"), mode, blob))
        batch = subprocess.run(["git", "-C", str(ROOT), "cat-file", "--batch"], capture_output=True, check=True,
                               input="".join(f"{blob}\n" for _, _, blob in entries).encode()).stdout
        files, at = {}, 0
        for path, mode, blob in entries:
            header_end = batch.index(b"\n", at)
            size = int(batch[at:header_end].split()[2])
            files[path] = File(mode, batch[header_end + 1:header_end + 1 + size])
            at = header_end + 1 + size + 1
        return files

    def test_the_closure_of_the_oracle_reaches_nothing_outside_set_one(self):
        files = self.tracked()
        found_roots, refused = roots(files, [], ["verify/", "oracle/"])
        self.assertEqual(refused, [])
        found = closure(files, found_roots, {}, f"{sys.version_info[0]}.{sys.version_info[1]}")
        self.assertEqual([p for p in found.files if not p.startswith(("verify/", "oracle/"))], [])
        self.assertEqual(found.refused, [])

    def test_every_import_of_the_oracle_names_the_standard_library_or_the_oracle(self):
        for path in sorted((ROOT / "oracle").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
                for name in names:
                    top = name.split(".")[0]
                    with self.subTest(file=path.name, name=name):
                        self.assertTrue(top == "oracle" or top in sys.stdlib_module_names or top == "__future__", name)


if __name__ == "__main__":
    unittest.main()
