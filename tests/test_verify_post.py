"""The post job over the API module's transport stand-in: the one check it posts, and what stops it."""

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import discard
from tests.test_verify_api import TOKEN, ApiTests, ok
from verify import api
from verify import post as P
from verify.verdict import Verdict, dump

MODEL, HEAD = "claude-fable-5-2", "a" * 40
D, E, M = "1" * 64, "2" * 64, "3" * 64
PASS, FAIL, ERROR = Verdict("pass", MODEL, D, E, M), Verdict("fail", MODEL, D, E, M, ("diff",)), Verdict("error", "none", D, E, M)


class PostTests(unittest.TestCase):
    assertNoToken, answering = ApiTests.assertNoToken, ApiTests.answering

    def setUp(self):
        ApiTests.setUp(self)
        state = mock.patch.object(api, "_allowed", None)
        state.start()
        self.addCleanup(state.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.tmp)

    def doc(self, v=PASS, **changes):
        return {"schema": 1, "repositories": {"vadgr": "ORG/vadgr"}, "repo": "ORG/vadgr", "head": HEAD,
                "cause": "time" if v.verdict == "error" else None, "summary": dump(v), "reasons": [["diff", "a.py", "a private reason"]],
                **changes}

    def main(self, doc, *answers, attempt="1", sha=None):
        stand = self.answering(*answers)
        data = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        path = self.tmp / "verdict.json"
        path.write_bytes(data)
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": attempt}), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = P.main(["--verdict", str(path), "--sha", sha or hashlib.sha256(data).hexdigest()])
        self.assertNoToken(out.getvalue() + err.getvalue())
        self.assertNotIn("private", out.getvalue() + err.getvalue())
        return code, stand.seen

    def test_it_posts_one_check_of_fixed_words_the_model_and_the_hashes(self):
        for v, conclusion, title in ((PASS, "success", "pass"), (FAIL, "failure", "fail"), (ERROR, "failure", "error: time")):
            with self.subTest(title=title):
                code, seen = self.main(self.doc(v), ok({"id": 1}, 201))
                self.assertEqual((code, len(seen)), (0, 1))
                self.assertEqual((seen[0].method, seen[0].url), ("POST", "https://api.github.com/repos/ORG/vadgr/check-runs"))
                self.assertEqual(json.loads(seen[0].data),
                                 {"name": "review", "head_sha": HEAD, "status": "completed", "conclusion": conclusion,
                                  "output": {"title": title, "summary": dump(v)}})

    def test_a_rerun_posts_nothing(self):
        for attempt in ("2", "", "01"):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.main(self.doc(), attempt=attempt), (0, []))
        self.answering()
        data = json.dumps(self.doc()).encode()
        with self.assertRaises(ValueError):
            P.post(data, hashlib.sha256(data).hexdigest(), {"GITHUB_RUN_ATTEMPT": "2"})

    def test_a_file_of_another_hash_or_shape_posts_nothing(self):
        cases = [(self.doc(), "0" * 64), (b"x", None), ([], None), (self.doc(schema=2), None), (self.doc(more=1), None),
                 (self.doc(summary="{}"), None), (self.doc(cause="time"), None), (self.doc(ERROR, cause=None), None),
                 (self.doc(ERROR, cause="a private cause"), None), (self.doc(repo="ORG/other"), None), (self.doc(head="main"), None),
                 (self.doc(repositories=["ORG/vadgr"]), None), ({k: v for k, v in self.doc().items() if k != "reasons"}, None)]
        for doc, sha in cases:
            with self.subTest(doc=str(doc)[:80]):
                self.assertEqual(self.main(doc, sha=sha), (1, []))

    def test_an_answer_that_is_not_created_exits_1(self):
        for answer in (ok({}, 403), ok({}, 422), ok({}, 200), OSError("gone")):
            with self.subTest(answer=str(answer)[:20]):
                code, seen = self.main(self.doc(), answer)
                self.assertEqual((code, len(seen)), (1, 1))

    def test_the_module_is_left_with_the_one_write(self):
        self.main(self.doc(), ok({"id": 1}, 201))
        stand = self.answering()
        with self.assertRaises(ValueError):
            api.merge(lambda: True, {"vadgr": "ORG/vadgr"}, "ORG/vadgr", 5, HEAD)
        with self.assertRaises(ValueError):
            api.tag(lambda: True, {"vadgr": "ORG/vadgr"}, "ORG/vadgr", "v1.0.0", HEAD)
        self.assertEqual(stand.seen, [])
        self.assertTrue(TOKEN)


if __name__ == "__main__":
    unittest.main()
