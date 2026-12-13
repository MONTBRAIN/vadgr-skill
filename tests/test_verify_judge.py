"""The validate job: which answer file it takes, and the verdict file it writes."""

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tests.support import discard
from tests.test_verify_review import LOG, MODEL, Store, digest_of, envelope, manifest
from verify import judge as J
from verify import review
from verify.verdict import read


class JudgeFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, self.tmp)
        s = Store()
        self.m = manifest(s.entry("diff", "a.py", "1\n", "2\n"), s.entry("evidence", LOG, None, "ok\n"))
        self.digest = digest_of(self.m)
        (self.tmp / self.digest).write_bytes(review.write(self.m))
        self.good = {"schema": 1, "manifest": self.digest, "cause": None,
                     "out": envelope(json.dumps({"manifest": self.digest, "verdict": "pass", "findings": []}))}

    def judged(self, doc, sha=None, digest=None):
        data = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        answer, out = self.tmp / "answer.json", self.tmp / "verdict.json"
        if doc is not None:
            answer.write_bytes(data)
        out.unlink(missing_ok=True)
        with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()):
            code = J.main(["--store", str(self.tmp), "--manifest", digest or self.digest, "--answer", str(answer),
                           "--sha", hashlib.sha256(data).hexdigest() if sha is None else sha, "--out", str(out)])
        if code:
            self.assertEqual((said.getvalue(), out.exists()), ("", False))
            return code
        self.assertEqual(said.getvalue(), f"verdict={hashlib.sha256(out.read_bytes()).hexdigest()}\n")
        return json.loads(out.read_bytes())

    def test_a_pass_names_the_repository_the_head_and_the_summary(self):
        got = self.judged(self.good)
        v = read(got.pop("summary"))
        self.assertEqual((v.verdict, v.model, v.manifest), ("pass", MODEL, self.digest))
        self.assertEqual(got, {"schema": 1, "repositories": self.m.repositories, "repo": self.m.repo, "head": self.m.head,
                               "cause": None, "reasons": [], "usd": None})

    def test_the_cost_is_the_tools_also_of_an_error(self):
        result = json.dumps({"manifest": self.digest, "verdict": "pass", "findings": []})
        for usd, want in ((1.25, 1.25), (0, 0), (-1, None), (True, None), ("1", None), (float("nan"), None), (float("inf"), None),
                          (10 ** 400, None), ("absent", None)):
            with self.subTest(usd=str(usd)[:9]):
                self.assertEqual(self.judged({**self.good, "out": envelope(result, total_cost_usd=usd)})["usd"], want)
        got = self.judged({**self.good, "out": envelope("no review", total_cost_usd=2)})
        self.assertEqual((read(got["summary"]).verdict, got["usd"]), ("error", 2))
        self.assertIsNone(self.judged({**self.good, "cause": "time", "out": None})["usd"])
        self.assertIsNone(self.judged({**self.good, "out": "[1"})["usd"])

    def test_a_fail_keeps_its_reasons_out_of_the_summary(self):
        row = {"on": "diff", "path": "a.py", "reason": "a private reason"}
        out = envelope(json.dumps({"manifest": self.digest, "verdict": "fail", "findings": [row]}))
        got = self.judged({**self.good, "out": out})
        self.assertEqual(got["reasons"], [["diff", "a.py", "a private reason"]])
        self.assertNotIn("private", got["summary"])
        self.assertEqual(read(got["summary"]).on, ("diff",))

    def test_a_cause_of_the_review_job_is_the_verdicts(self):
        for cause in ("input", "tool", "time"):
            with self.subTest(cause=cause):
                got = self.judged({**self.good, "cause": cause, "out": None})
                self.assertEqual((got["cause"], read(got["summary"]).verdict), (cause, "error"))

    def test_no_answer_or_one_of_another_hash_manifest_or_shape_is_none(self):
        cases = {"no hash": (self.good, ""), "another hash": (self.good, "0" * 64), "another manifest": ({**self.good, "manifest": "0" * 64}, None),
                 "schema": ({**self.good, "schema": 2}, None), "more": ({**self.good, "more": 1}, None), "not JSON": (b"x", None),
                 "a list": ([self.good], None), "a cause and an output": ({**self.good, "cause": "time"}, None),
                 "neither": ({**self.good, "out": None}, None), "an unknown cause": ({**self.good, "cause": "x", "out": None}, None)}
        for name, (doc, sha) in cases.items():
            with self.subTest(name=name):
                got = self.judged(doc, sha)
                self.assertEqual((got["cause"], read(got["summary"]).verdict), ("none", "error"))
        (self.tmp / "answer.json").unlink()
        self.assertEqual(self.judged(None, "0" * 64)["cause"], "none")

    def test_a_manifest_that_cannot_be_read_exits_1(self):
        self.assertEqual(self.judged(self.good, digest="1" * 64), 1)
        (self.tmp / self.digest).write_bytes(b"{}")
        self.assertEqual(self.judged(self.good), 1)


if __name__ == "__main__":
    unittest.main()
