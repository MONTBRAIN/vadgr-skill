"""One fetch's record: each question asked once, each answer's bytes stored under their sha256, the
cap of one run, the one retry, and the record read back with every hash checked."""

import ast
import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from tests.support import SKILL_ROOT, discard
from tests.test_verify_api import ApiTests, ok

from verify import api, record
from verify.cells import blob as git_blob
from verify.record import BLOB_MOST, BYTES, REQUESTS, NotFetched, Over, Recorder, Row, read

SHA = ("0123456789abcdef" * 3)[:40]


@dataclass(frozen=True)
class Given:
    status: int | None
    body: Any
    said: str = "given"


class FakeGet:
    """`verify.api.get` for the Recorder's own rules: each path's answers in order, the last one
    kept; every call recorded with its media type and size limit."""

    def __init__(self, answers=None, default=None):
        self.answers = {p: list(a) if isinstance(a, list) else [a] for p, a in (answers or {}).items()}
        self.default = default
        self.calls: list[tuple[str, str, int]] = []

    def __call__(self, path, accept=api.JSON, most=api.MOST):
        self.calls.append((path, accept, most))
        queue = self.answers.get(path)
        if not queue:
            if self.default is None:
                return Given(404, {"message": "Not Found"})
            return self.default(path, accept) if callable(self.default) else self.default
        return queue.pop(0) if len(queue) > 1 else queue[0]


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.store = Path(tempfile.mkdtemp()) / "store"
        self.addCleanup(discard, self.store.parent)
        self.store.mkdir()

    def recorder(self, get) -> Recorder:
        return Recorder(self.store, get)

    def files(self) -> set[str]:
        return {p.name for p in self.store.iterdir()} if self.store.exists() else set()


RUN = {"repository": "ORG/docs", "id": 7, "attempt": 1, "sha": SHA, "started": "2026-12-07T00:00:00Z"}


class RecordTests(StoreCase):
    def test_a_path_is_asked_once_per_accept(self):
        get = FakeGet(default=lambda path, accept: Given(200, b"x" if accept == api.RAW else {"a": 1}))
        rec = self.recorder(get)
        first = rec.ask("repos/o/r")
        self.assertEqual(rec.ask("repos/o/r"), first)
        rec.ask("repos/o/r", accept="raw")
        self.assertEqual([c[:2] for c in get.calls], [("repos/o/r", api.JSON), ("repos/o/r", api.RAW)])
        self.assertEqual(rec.requests, 2)

    def test_each_body_is_stored_under_the_sha256_of_its_bytes(self):
        raw = b"\x00\xff line\r\n"
        get = FakeGet({"repos/o/r/git/blobs/" + git_blob(raw): Given(200, raw), "repos/o/r": Given(200, {"b": "\u00e9", "a": [1]})})
        rec = self.recorder(get)
        rec.blob("o/r", git_blob(raw))
        rec.ask("repos/o/r")
        encoded = b'{"b":"\\u00e9","a":[1]}'
        self.assertEqual(self.files(), {hashlib.sha256(raw).hexdigest(), hashlib.sha256(encoded).hexdigest()})
        self.assertEqual((self.store / hashlib.sha256(raw).hexdigest()).read_bytes(), raw)
        self.assertEqual((self.store / hashlib.sha256(encoded).hexdigest()).read_bytes(), encoded)

    def test_the_record_has_sorted_rows_and_keys_and_ascii_only(self):
        get = FakeGet(default=lambda path, accept: Given(200, {"z": path, "a": "\u00e9"}))
        rec = self.recorder(get)
        for path in ("repos/o/r/b", "repos/o/r/a", "repos/o/r"):
            rec.ask(path)
        rec.ask("repos/o/r/a", statuses=(200,), accept="json")
        digest = rec.close(RUN, SHA)
        data = (self.store / digest).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
        data.decode("ascii")
        doc = json.loads(data)
        self.assertEqual(data, json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii"))
        self.assertEqual(set(doc), {"schema", "run", "skill", "rows"})
        self.assertEqual((doc["schema"], doc["run"], doc["skill"]), (1, RUN, SHA))
        self.assertEqual([r[0] for r in doc["rows"]], ["repos/o/r", "repos/o/r/a", "repos/o/r/b"])
        self.assertEqual(doc["rows"], sorted(doc["rows"], key=lambda r: (r[0], r[1])))

    def test_rows_are_sorted_by_path_then_accept(self):
        get = FakeGet(default=lambda path, accept: Given(200, b"x" if accept == api.RAW else {}))
        rec = self.recorder(get)
        rec.ask("repos/o/r", accept="raw")
        rec.ask("repos/o/r")
        doc = json.loads((self.store / rec.close(RUN, SHA)).read_bytes())
        self.assertEqual([r[:2] for r in doc["rows"]], [["repos/o/r", "json"], ["repos/o/r", "raw"]])

    def test_the_same_answers_give_the_same_bytes(self):
        paths = ["repos/o/r", "repos/o/r/x", "repos/o/r/y"]
        digests = []
        for order in (paths, paths[::-1]):
            with self.subTest(order=order):
                store = Path(tempfile.mkdtemp())
                self.addCleanup(discard, store)
                rec = Recorder(store, FakeGet(default=lambda path, accept: Given(200, {"p": path})))
                for path in order:
                    rec.ask(path)
                digests.append(rec.close(dict(RUN), SHA))
        self.assertEqual(digests[0], digests[1])

    def test_request_5001_raises_over_and_is_not_sent_and_nothing_is_written(self):
        get = FakeGet(default=Given(200, []))
        rec = self.recorder(get)
        for n in range(REQUESTS):
            rec.ask(f"repos/o/r/pulls/{n + 1}/commits")
        with self.assertRaises(Over):
            rec.ask("repos/o/r/pulls/0/commits")
        self.assertEqual(len(get.calls), REQUESTS)
        self.assertEqual(self.files(), {hashlib.sha256(b"[]").hexdigest()})
        self.assertEqual(REQUESTS, 5000)

    def test_a_body_past_the_bytes_cap_raises_over_and_is_not_stored(self):
        self.assertEqual((BYTES, BLOB_MOST), (500 * 2**20, 100 * 2**20))
        get = FakeGet({"repos/o/r/a": Given(200, b"123456"), "repos/o/r/b": Given(200, b"12345")})
        rec = self.recorder(get)
        with mock.patch.object(record, "BYTES", 10):
            rec.ask("repos/o/r/a", accept="raw")
            with self.assertRaises(Over):
                rec.ask("repos/o/r/b", accept="raw")
        self.assertEqual(self.files(), {hashlib.sha256(b"123456").hexdigest()})

    def test_over_is_a_failed_reading_and_not_fetched_is_too(self):
        self.assertTrue(issubclass(Over, ValueError))
        self.assertTrue(issubclass(NotFetched, ValueError))

    def test_read_gives_each_answer_with_its_status(self):
        get = FakeGet({"repos/o/r": Given(200, {"a": [1, None]}), "repos/o/r/codeowners/errors?ref=" + SHA: Given(404, {"m": "x"}),
                       "repos/o/r/git/blobs/" + git_blob(b"b"): Given(200, b"b")})
        rec = self.recorder(get)
        rec.ask("repos/o/r")
        rec.ask("repos/o/r/codeowners/errors?ref=" + SHA, statuses=(200, 404))
        rec.blob("o/r", git_blob(b"b"))
        got = read(self.store, rec.close(RUN, SHA))
        self.assertEqual((got.run, got.skill), (RUN, SHA))
        self.assertEqual((got.answer("repos/o/r").status, got.answer("repos/o/r").body), (200, {"a": [1, None]}))
        self.assertEqual(got.answer("repos/o/r/codeowners/errors?ref=" + SHA).status, 404)
        self.assertEqual(got.answer("repos/o/r/git/blobs/" + git_blob(b"b"), "raw").body, b"b")
        self.assertEqual(got.bytes(hashlib.sha256(b"b").hexdigest()), b"b")
        self.assertEqual([r.path for r in got.rows], sorted(r.path for r in got.rows))
        self.assertIsInstance(got.rows[0], Row)

    def test_answer_raises_not_fetched_for_a_question_not_held(self):
        rec = self.recorder(FakeGet({"repos/o/r": Given(200, {})}))
        rec.ask("repos/o/r")
        got = read(self.store, rec.close(RUN, SHA))
        for path, accept in (("repos/o/r/x", "json"), ("repos/o/r", "raw"), ("repos/o/r?", "json")):
            with self.subTest(path=path, accept=accept), self.assertRaises(NotFetched):
                got.answer(path, accept)

    def test_read_refuses_a_record_whose_hash_differs(self):
        rec = self.recorder(FakeGet({"repos/o/r": Given(200, {})}))
        rec.ask("repos/o/r")
        digest = rec.close(RUN, SHA)
        (self.store / digest).write_bytes((self.store / digest).read_bytes() + b" ")
        with self.assertRaises(ValueError):
            read(self.store, digest)

    def test_answer_refuses_a_body_whose_hash_or_size_differs(self):
        rec = self.recorder(FakeGet({"repos/o/r": Given(200, {"a": 1})}))
        rec.ask("repos/o/r")
        got = read(self.store, rec.close(RUN, SHA))
        body = self.store / got.rows[0].sha256
        body.write_bytes(b'{"a":2}')
        with self.assertRaises(ValueError):
            got.answer("repos/o/r")
        with self.assertRaises(ValueError):
            got.bytes(got.rows[0].sha256)
        # A row whose size is not that of the stored bytes, in a record of a good hash.
        data = b'{"a":1}'
        body.write_bytes(data)
        doc = {"schema": 1, "run": RUN, "skill": SHA, "rows": [["repos/o/r", "json", 200, got.rows[0].sha256, len(data) + 1]]}
        text = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")
        (self.store / hashlib.sha256(text).hexdigest()).write_bytes(text)
        with self.assertRaises(ValueError):
            read(self.store, hashlib.sha256(text).hexdigest()).answer("repos/o/r")

    def test_read_refuses_a_digest_that_is_no_hash_and_a_record_of_another_shape(self):
        with self.assertRaises(ValueError):
            read(self.store, "../x")
        with self.assertRaises(ValueError):
            read(self.store, "0" * 64)
        good = ["repos/o/r", "json", 200, "0" * 64, 2]
        for doc in ({"schema": 2, "run": RUN, "skill": SHA, "rows": []},
                    {"schema": 1, "run": RUN, "skill": SHA[:39], "rows": []},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [], "more": 1},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [good[:4]]},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [good[:1] + ["text"] + good[2:]]},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [good[:3] + ["../x", 2]]},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [good, good]},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [["repos/o/s"] + good[1:], good]},
                    {"schema": 1, "run": RUN, "skill": SHA, "rows": [good[:2] + [True] + good[3:]]}):
            with self.subTest(doc=doc):
                text = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")
                digest = hashlib.sha256(text).hexdigest()
                (self.store / digest).write_bytes(text)
                with self.assertRaises(ValueError):
                    read(self.store, digest)

    def test_close_takes_the_run_and_a_skill_commit(self):
        rec = self.recorder(FakeGet())
        for run, skill in ((RUN, SHA.upper()), (RUN, "x"), ({**RUN, "more": 1}, SHA), ({**RUN, "id": "7"}, SHA),
                           ({**RUN, "attempt": 2}, SHA), ({**RUN, "sha": "x"}, SHA), ({**RUN, "started": "now"}, SHA)):
            with self.subTest(run=run, skill=skill), self.assertRaises(ValueError):
                rec.close(run, skill)

    def test_a_blob_is_asked_raw_up_to_the_blob_limit_and_refused_unless_its_id_is_the_one_asked(self):
        data = b"text\n"
        get = FakeGet({f"repos/o/r/git/blobs/{git_blob(data)}": Given(200, data),
                       f"repos/o/r/git/blobs/{SHA}": Given(200, data)})
        rec = self.recorder(get)
        self.assertEqual(rec.blob("o/r", git_blob(data)), data)
        self.assertEqual(get.calls, [(f"repos/o/r/git/blobs/{git_blob(data)}", api.RAW, BLOB_MOST)])
        with self.assertRaises(ValueError):
            rec.blob("o/r", SHA)
        for bad in (SHA.upper(), SHA[:39], "../x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rec.blob("o/r", bad)

    def test_listed_pages_a_list_as_the_oracle_does(self):
        full = [{"n": n} for n in range(100)]
        get = FakeGet({"repos/o/r/tags?per_page=100&page=1": Given(200, full),
                       "repos/o/r/tags?per_page=100&page=2": Given(200, [{"n": 100}])})
        rec = self.recorder(get)
        self.assertEqual(len(rec.listed("repos/o/r/tags?")), 101)
        self.assertEqual([c[0] for c in get.calls], ["repos/o/r/tags?per_page=100&page=1", "repos/o/r/tags?per_page=100&page=2"])
        rec = self.recorder(FakeGet(default=Given(200, full)))
        with self.assertRaises(ValueError):
            rec.listed("repos/o/r/tags?")
        self.assertEqual(rec.requests, 20)

    def test_held_is_a_record_of_the_rows_asked_so_far(self):
        rec = self.recorder(FakeGet({"repos/o/r": Given(200, {"a": 1})}))
        rec.ask("repos/o/r")
        held = rec.held()
        self.assertEqual(held.answer("repos/o/r").body, {"a": 1})
        with self.assertRaises(NotFetched):
            held.answer("repos/o/r/x")

    def test_the_recorder_asks_with_the_api_modules_own_media_types_and_limit(self):
        self.assertEqual(record.ACCEPTS, {"json": api.JSON, "raw": api.RAW})
        self.assertEqual(record.MOST, api.MOST)
        rec = self.recorder(FakeGet())
        with self.assertRaises(ValueError):
            rec.ask("repos/o/r", accept="diff")


class RetryTests(StoreCase):
    """Over the API module's own get, through a transport stand-in."""

    setUp_api, answering = ApiTests.setUp, ApiTests.answering

    def setUp(self):
        super().setUp()
        self.setUp_api()

    def test_no_answer_then_200_and_502_then_200_give_the_200_and_count_two_requests(self):
        for first in (OSError("reset"), ok({"m": 1}, 502)):
            with self.subTest(first=first):
                stand = self.answering(first, ok({"a": 1}))
                rec = Recorder(self.store, api.get)
                self.assertEqual(rec.ask("repos/o/r").body, {"a": 1})
                self.assertEqual((rec.requests, len(stand.seen)), (2, 2))

    def test_a_retry_that_reaches_request_5001_raises_over(self):
        stand = self.answering(ok({}, 503), ok({}))
        rec = Recorder(self.store, api.get)
        rec.requests = REQUESTS - 1
        with self.assertRaises(Over):
            rec.ask("repos/o/r")
        self.assertEqual(len(stand.seen), 1)

    def test_no_answer_twice_500_twice_and_503_then_404_end_the_run(self):
        for answers in ((OSError("x"), OSError("y")), (ok({}, 500), ok({}, 500)), (ok({}, 503), ok({}, 404))):
            with self.subTest(answers=answers):
                stand = self.answering(*answers)
                rec = Recorder(self.store, api.get)
                with self.assertRaises(ValueError) as caught:
                    rec.ask("repos/o/r")
                self.assertNotIsInstance(caught.exception, Over)
                self.assertEqual(len(stand.seen), 2)

    def test_a_404_or_a_403_is_not_retried(self):
        for status in (404, 403, 301, 422):
            with self.subTest(status=status):
                stand = self.answering(ok({}, status))
                with self.assertRaises(ValueError):
                    Recorder(self.store, api.get).ask("repos/o/r")
                self.assertEqual(len(stand.seen), 1)

    def test_a_404_that_the_row_names_is_an_answer_and_is_not_retried(self):
        stand = self.answering(ok({"message": "Not Found"}, 404))
        rec = Recorder(self.store, api.get)
        self.assertEqual(rec.ask(f"repos/o/r/codeowners/errors?ref={SHA}", statuses=(200, 404)).status, 404)
        self.assertEqual(len(stand.seen), 1)


def imports(path: Path) -> set[str]:
    """Every module a file imports, by its full name, nested imports included."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add("(relative)" if node.level else node.module)
            if node.level == 0:
                found |= {f"{node.module}.{a.name}" for a in node.names}
    return found


def reached(path: Path, folders: tuple = ("verify", "oracle")) -> set[str]:
    """Every module of the folders that a file reaches through its imports, and every other module
    those files import."""
    seen, todo, out = set(), [path], set()
    while todo:
        one = todo.pop()
        if one in seen:
            continue
        seen.add(one)
        for name in imports(one):
            out.add(name)
            target = SKILL_ROOT / (name.replace(".", "/") + ".py")
            if name.partition(".")[0] in folders and target.exists():
                todo.append(target)
    return out


class SameAsApiTests(unittest.TestCase):
    """The record cannot import the API module, so it spells the media types and the body limit
    again; they are the API module's."""

    def test_the_media_types_and_the_body_limit_are_the_api_modules(self):
        self.assertEqual(record.ACCEPTS, {"json": api.JSON, "raw": api.RAW})
        self.assertEqual(record.MOST, api.MOST)

    def test_the_api_module_names_its_patterns_in_public(self):
        for name in ("COMMIT", "REPOSITORY", "BRANCH", "TAG"):
            self.assertTrue(hasattr(api, name), name)
            self.assertFalse(hasattr(api, f"_{name}"), name)


class PureTests(unittest.TestCase):
    """The record and its replay hold no token: they import neither the API module nor a process.
    What the compute job runs over a record reaches neither the API module nor the fetch job."""

    BOUNDED = ("verify/record.py", "verify/replay.py")
    FETCH = ("verify/record.py", "verify/replay.py", "verify/fetch.py")
    COMPUTE = ("oracle/read.py", "verify/mode.py", "verify/cells.py", "verify/closure.py", "verify/facts.py",
               "verify/records.py", "verify/compare.py", "verify/control.py")

    def test_the_fetch_modules_import_only_the_standard_library_verify_and_oracle(self):
        for name in self.FETCH:
            with self.subTest(name=name):
                tops = {n.partition(".")[0] for n in imports(SKILL_ROOT / name)}
                self.assertEqual(tops - sys.stdlib_module_names - {"verify", "oracle"}, set())

    def test_the_record_and_the_replay_reach_neither_the_api_module_nor_a_process(self):
        for name in self.BOUNDED:
            with self.subTest(name=name):
                got = reached(SKILL_ROOT / name)
                self.assertEqual({n for n in got if n == "verify.api" or n.startswith("verify.api.")}, set())
                self.assertNotIn("subprocess", {n.partition(".")[0] for n in got})

    def test_what_the_compute_job_runs_reaches_neither_the_api_module_nor_the_fetch(self):
        for name in self.COMPUTE:
            with self.subTest(name=name):
                got = reached(SKILL_ROOT / name)
                self.assertEqual({n for n in got if n == "verify.api" or n.startswith(("verify.api.", "verify.fetch"))}, set())

    def test_the_tests_that_read_a_record_reach_no_api_module(self):
        got = reached(SKILL_ROOT / "tests" / "test_verify_replay.py", ("verify", "oracle", "tests"))
        self.assertIn("verify.replay", got)
        self.assertEqual({n for n in got if n == "verify.api" or n.startswith(("verify.api.", "verify.fetch"))}, set())


if __name__ == "__main__":
    unittest.main()
