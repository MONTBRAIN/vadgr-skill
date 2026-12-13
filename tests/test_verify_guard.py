"""The run-attempt and tip check in a module of its own, so a job that needs the check imports
neither the fetch job nor the oracle. The fetch job takes the same three functions from it."""

import ast
import inspect
import unittest

from tests.support import SKILL_ROOT

from verify import api, fetch as F, guard as G

DOCS = "ORG/docs"
TIP, OTHER = "a" * 40, "b" * 40
ENV = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": DOCS, "GITHUB_SHA": TIP, "GITHUB_RUN_ID": "7"}


class Asked:
    """An `ask` that answers paths from a table and keeps each path it was given."""

    def __init__(self, answers: dict):
        self.answers, self.asked = answers, []

    def __call__(self, path: str):
        self.asked.append(path)
        status, body = self.answers.get(path, (404, {"message": "Not Found"}))
        return api.Answer(status, body, f"GitHub answered {status}")


def world(branch="main", tip=TIP, kind="commit") -> Asked:
    return Asked({f"repos/{DOCS}": (200, {"default_branch": branch}),
                  f"repos/{DOCS}/git/ref/heads/{branch}": (200, {"object": {"type": kind, "sha": tip}})})


class GuardTests(unittest.TestCase):
    def test_the_first_attempt_at_the_tip_passes_with_two_requests(self):
        ask = world()
        self.assertIs(G.first_attempt_at_tip(ENV, ask), True)
        self.assertEqual(ask.asked, [f"repos/{DOCS}", f"repos/{DOCS}/git/ref/heads/main"])

    def test_another_commit_is_false_after_the_same_two_requests(self):
        ask = world(tip=OTHER)
        self.assertIs(G.first_attempt_at_tip(ENV, ask), False)
        self.assertEqual(len(ask.asked), 2)

    def test_an_attempt_other_than_1_is_false_and_asks_nothing(self):
        for attempt in ("2", "", None, "01", " 1"):
            with self.subTest(attempt=attempt):
                ask = world()
                env = {**ENV, "GITHUB_RUN_ATTEMPT": attempt} if attempt is not None else {
                    k: v for k, v in ENV.items() if k != "GITHUB_RUN_ATTEMPT"}
                self.assertIs(G.first_attempt_at_tip(env, ask), False)
                self.assertEqual(ask.asked, [])

    def test_a_reading_that_fails_raises(self):
        cases = {"no repository": Asked({}), "a tag": world(kind="tag"), "a short id": world(tip=TIP[:39]),
                 "a branch outside the pattern": world(branch="-x"),
                 "no object": Asked({f"repos/{DOCS}": (200, {"default_branch": "main"}),
                                     f"repos/{DOCS}/git/ref/heads/main": (200, {})})}
        for name, ask in cases.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                G.first_attempt_at_tip(ENV, ask)

    def test_a_repository_or_sha_of_another_shape_raises_before_any_request(self):
        for changes in ({"GITHUB_REPOSITORY": "ORG"}, {"GITHUB_SHA": TIP.upper()}, {"GITHUB_SHA": TIP[:39]}):
            with self.subTest(changes=changes):
                ask = world()
                with self.assertRaises(ValueError):
                    G.first_attempt_at_tip({**ENV, **changes}, ask)
                self.assertEqual(ask.asked, [])

    def test_the_two_helpers_read_a_default_branch_and_its_tip(self):
        ask = world(branch="master")
        self.assertEqual(G.default_branch(ask, DOCS), "master")
        self.assertEqual(G.head(ask, DOCS, "master"), TIP)
        self.assertEqual(list(inspect.signature(G.default_branch).parameters), ["ask", "full"])
        self.assertEqual(list(inspect.signature(G.head).parameters), ["ask", "full", "branch"])
        self.assertEqual(list(inspect.signature(G.first_attempt_at_tip).parameters), ["env", "ask"])

    def test_its_doc_says_the_ask_must_reach_github_each_time(self):
        doc = " ".join(inspect.getdoc(G.first_attempt_at_tip).split())
        self.assertIn("asks GitHub each time, never a Recorder", doc)


class AttemptTests(unittest.TestCase):
    def test_only_the_first_attempt_is_one(self):
        self.assertIs(G.first_attempt({"GITHUB_RUN_ATTEMPT": "1"}), True)
        for env in ({}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_RUN_ATTEMPT": ""}, {"GITHUB_RUN_ATTEMPT": "01"}, {"GITHUB_RUN_ATTEMPT": 1}):
            with self.subTest(env=env):
                self.assertIs(G.first_attempt(env), False)


class MovedTests(unittest.TestCase):
    def test_the_fetch_job_uses_the_guards_own_three_objects(self):
        for name in ("default_branch", "head", "first_attempt_at_tip"):
            with self.subTest(name=name):
                self.assertIs(getattr(F, name), getattr(G, name))

    def test_the_fetch_module_defines_no_copy_of_them(self):
        tree = ast.parse((SKILL_ROOT / "verify" / "fetch.py").read_text(encoding="utf-8"))
        defined = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertEqual(defined & {"default_branch", "_default_branch", "head", "_head", "first_attempt_at_tip"}, set())
        imported = {(n.module, a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertLessEqual({("verify.guard", "default_branch"), ("verify.guard", "head"),
                              ("verify.guard", "first_attempt_at_tip")}, imported)


if __name__ == "__main__":
    unittest.main()
