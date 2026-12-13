"""The one seam the oracle reads git and GitHub through, and what keeps the oracle pure."""

import ast
import subprocess
import sys
import unittest
from pathlib import Path

import json

from tests.oracle_record import NotFetched, Recording, Replay
from tests.test_effects_kinds import FakeApi

from gates import mode as M
from gates.desk import Unjudged
from oracle import answers as A
from oracle.read import Inputs
from oracle.signals import Repo
from verify.closure import Allow, File, closure, roots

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

    def test_a_missing_answer_is_refused_unless_it_may_be_missing(self):
        path = "repos/o/r/releases/tags/v1"
        self.api.answers[path] = 404
        with self.assertRaisesRegex(ValueError, "404"):
            A.body(self.api, path)
        self.assertIsNone(A.body(self.api, path, missing=True))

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

    def test_the_gates_stop_at_until_too(self):
        self.api.answers[self.at(1)] = page(1, A.PAGE, created="2026-01-01T00:00:00Z")
        self.assertEqual(len(M.listed(self.api, PATH, until="2026-06-01T00:00:00Z")), A.PAGE)
        self.assertEqual(self.api.asked, [self.at(1)])

    def test_the_gates_raise_unjudged_with_the_same_message(self):
        self.api.answers[self.at(1)] = {"a": 1}
        with self.assertRaises(ValueError) as pure:
            A.listed(self.api, PATH)
        with self.assertRaises(Unjudged) as gates:
            M.listed(self.api, PATH)
        self.assertEqual(str(gates.exception), str(pure.exception))
        self.api.answers[self.at(1)] = page(1, 2)
        self.assertEqual(M.listed(self.api, PATH), A.listed(self.api, PATH))


class Source:
    """Answers that count each question and give what the test sets, which may change."""

    def __init__(self):
        self.api, self.asked_git, self.runs = FakeApi(), [], {}

    def get(self, path):
        return self.api.get(path)

    def git(self, repo, *args):
        self.asked_git.append((repo, args))
        return self.runs.get((repo, args), A.Run(0, "", ""))


INPUTS = Inputs((Repo("vadgr", "o/vadgr", "refs/h", "refs/t/", "master"),), "plan", "log", "2027-01-01T00:00:00Z",
                {("vadgr", "v1.0.0"): "2026-12-30T00:00:00Z", ("vadgr", "v0.9.0"): "2026-12-29T00:00:00Z"})


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.source = Source()
        self.recording = Recording(self.source)

    def test_each_question_is_asked_once_and_answered_again_from_its_row(self):
        self.source.api.answers["b"] = {"n": 1}
        self.source.runs[("vadgr", ("log",))] = A.Run(0, "first", "")
        self.assertEqual(self.recording.get("b").body, {"n": 1})
        self.assertEqual(self.recording.git("vadgr", "log").out, "first")
        self.source.api.answers["b"] = {"n": 2}
        self.source.runs[("vadgr", ("log",))] = A.Run(0, "second", "")
        self.assertEqual(self.recording.get("b").body, {"n": 1})
        self.assertEqual(self.recording.git("vadgr", "log").out, "first")
        self.assertEqual((self.source.api.asked, self.source.asked_git), (["b"], [("vadgr", ("log",))]))

    def test_the_record_has_sorted_rows_sorted_keys_and_only_ascii(self):
        self.source.api.answers["z"] = {"b": 1, "a": "caf\u00e9"}
        self.source.api.answers["a"] = 404
        self.source.runs[("vadgr", ("show",))] = A.Run(0, "lone \udcff", "")
        for ask in (lambda: self.recording.get("z"), lambda: self.recording.git("vadgr", "show"),
                    lambda: self.recording.get("a"), lambda: self.recording.git("vadgr", "log")):
            ask()
        text = self.recording.record(INPUTS)
        text.decode("ascii")
        doc = json.loads(text)
        self.assertEqual(text, json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii"))
        self.assertEqual([row[0] for row in doc["get"]], ["a", "z"])
        self.assertEqual([row[1] for row in doc["git"]], [["log"], ["show"]])
        self.assertEqual(doc["inputs"]["first_seen"], [["vadgr", "v0.9.0", "2026-12-29T00:00:00Z"],
                                                        ["vadgr", "v1.0.0", "2026-12-30T00:00:00Z"]])
        answers, inputs = Replay(text)
        self.assertEqual(answers.git("vadgr", "show").out, "lone \udcff")
        self.assertEqual(answers.get("z").body, {"b": 1, "a": "caf\u00e9"})
        self.assertEqual(inputs, INPUTS)

    def test_no_first_seen_and_no_answer_round_trip(self):
        self.source.api.answers["gone"] = None          # no answer at all: a status of None
        self.assertIsNone(self.recording.get("gone").status)
        answers, inputs = Replay(self.recording.record(Inputs(INPUTS.products, "p", "l", "n", None)))
        self.assertIsNone(inputs.first_seen)
        self.assertEqual((answers.get("gone").status, answers.get("gone").said), (None, "no answer"))

    def test_a_record_of_another_schema_is_refused(self):
        doc = json.loads(self.recording.record(INPUTS))
        for schema in (2, None, "1"):
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                Replay(json.dumps(dict(doc, schema=schema)))

    def test_a_replay_answers_in_any_order_and_nothing_it_does_not_hold(self):
        self.source.api.answers["a"] = [1]
        self.source.api.answers["b"] = [2]
        self.recording.get("a")
        self.recording.get("b")
        answers, _ = Replay(self.recording.record(INPUTS))
        self.assertEqual((answers.get("b").body, answers.get("a").body, answers.get("b").status), ([2], [1], 200))
        with self.assertRaises(NotFetched):
            answers.get("c")
        with self.assertRaises(NotFetched):
            answers.git("vadgr", "log")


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
            files[path] = File(mode, batch[header_end + 1:header_end + 1 + size], blob)
            at = header_end + 1 + size + 1
        return files

    def test_the_closure_of_the_oracle_reaches_nothing_outside_set_one(self):
        files = self.tracked()
        found_roots, refused = roots(files, [], ["verify/", "oracle/"])
        self.assertEqual(refused, [])
        found = closure(files, found_roots, {}, f"{sys.version_info[0]}.{sys.version_info[1]}",
                        Allow(tools=frozenset({"claude"})))
        self.assertEqual([p for p in found.files if not p.startswith(("verify/", "oracle/"))], [])
        self.assertEqual(found.refused, [])

    # What the oracle may import: no module that starts a process, opens a connection or reads a file.
    ALLOWED = {"__future__", "dataclasses", "datetime", "re", "typing", "oracle"}

    def test_the_oracle_imports_only_the_modules_it_is_allowed(self):
        for path in sorted((ROOT / "oracle").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
                for name in names:
                    top = name.split(".")[0]
                    with self.subTest(file=path.name, name=name):
                        self.assertIn(top, self.ALLOWED, name)


if __name__ == "__main__":
    unittest.main()
