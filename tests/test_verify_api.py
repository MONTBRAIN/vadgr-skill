"""The one way a set one job reaches GitHub, over a transport stand-in that never opens a connection."""

import ast
import dataclasses
import http.client
import inspect
import io
import json
import os
import re
import socket
import ssl
import unittest
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from unittest import mock

from verify import api

SKILL = Path(__file__).resolve().parents[1]
TOKEN = "stand-in.token_one"
HEAD = ("0123456789abcdef" * 3)[:40]
REPOS = {"vadgr": "MONTBRAIN/vadgr", "vadgr-docs": "MONTBRAIN/vadgr-docs"}
PROXIES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
           "NO_PROXY", "no_proxy")


@dataclasses.dataclass
class Seen:
    method: str
    url: str
    host: str
    timeout: object
    headers: dict
    data: bytes | None


class Body(io.BytesIO):
    """A body that records the size each read asks for."""

    def __init__(self, data, sizes):
        super().__init__(data)
        self.sizes = sizes

    def read(self, size=-1):
        self.sizes.append(size)
        return super().read(size)


class StandIn(urllib.request.HTTPSHandler):
    """Answers each request from its list, in order, and records it and the size of each read. An
    answer is a status, a body and headers, or an exception to raise."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)
        self.seen: list[Seen] = []
        self.sizes: list = []

    def https_open(self, req):
        self.seen.append(Seen(req.get_method(), req.full_url, req.host, req.timeout,
                              {k.lower(): v for k, v in req.header_items()}, req.data))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, body, headers = answer
        message = http.client.HTTPMessage()
        for name, value in headers.items():
            message[name] = value
        response = urllib.response.addinfourl(Body(body, self.sizes), message, req.full_url, status)
        response.msg = "stand-in"
        return response


def ok(body=None, status=200, headers=None):
    return status, b"" if body is None else json.dumps(body).encode("utf-8"), headers or {}


def passes():
    return True


class ApiTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"GH_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        for name in PROXIES:
            os.environ.pop(name, None)
        # Whatever goes wrong, nothing reaches a network.
        net = mock.patch.object(socket.socket, "connect", side_effect=AssertionError("a connection was opened"))
        net.start()
        self.addCleanup(net.stop)

    def answering(self, *answers) -> StandIn:
        stand = StandIn(*answers)
        seam = mock.patch.object(api, "transport", lambda: stand)
        seam.start()
        self.addCleanup(seam.stop)
        return stand

    def assertNoToken(self, text):
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(TOKEN[4:], text)

    # -- the path ---------------------------------------------------------------------------------

    def test_a_path_of_another_shape_is_refused_before_any_request(self):
        stand = self.answering()
        for path in ("/repos/o/r", "repos//o/r", "repos/o/../r", "repos/o/r/..", "https://evil.example/x",
                     "repos/o/r://x", "repos/o r", "repos/o/r\n", "repos/o/r\t", "repos/o/r#x",
                     "repos/o/r;x", "repos/o/r@x", "repos/o/r\\x", "repos/o/r~x", "repos/o/r+x",
                     "repos/o/r\u00e9", "repos/o/r\u0660", ""):
            with self.subTest(path=path), self.assertRaises(ValueError) as caught:
                api.get(path)
            self.assertNoToken(str(caught.exception))
        self.assertEqual(stand.seen, [])

    def test_a_percent_sign_is_refused_before_any_request(self):
        stand = self.answering()
        for path in ("repos/o/r/contents/%2e%2e/x", "repos/o/r/rules/branches/a%2Fb", "repos/o/r/%252e", "repos/o/r%"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                api.get(path)
        self.assertEqual(stand.seen, [])

    def test_a_path_of_the_allowed_characters_goes_to_the_one_host(self):
        stand = self.answering(ok({"a": 1}))
        path = "repos/MONTBRAIN/vadgr-docs/pulls?state=closed&per_page=100&page=2,x_y.z-"
        answer = api.get(path)
        self.assertEqual(answer.status, 200)
        self.assertEqual(stand.seen[0].url, f"https://api.github.com/{path}")
        self.assertEqual(stand.seen[0].host, api.HOST)
        self.assertEqual(api.HOST, "api.github.com")
        self.assertEqual(stand.seen[0].method, "GET")

    def test_the_transport_is_https_with_the_default_tls_context(self):
        handler = api.transport()
        self.assertIsInstance(handler, urllib.request.HTTPSHandler)
        context = handler._context
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    # -- redirects and proxies --------------------------------------------------------------------

    def test_a_301_and_a_307_are_returned_as_their_status_and_not_followed(self):
        for status in (301, 307):
            with self.subTest(status=status):
                stand = self.answering(ok({"m": "moved"}, status, {"Location": "https://elsewhere.example/x"}),
                                       ok({"followed": True}))
                answer = api.get("repos/o/r")
                self.assertEqual(answer.status, status)
                self.assertEqual(len(stand.seen), 1)
                self.assertEqual(answer.body, {"m": "moved"})

    def test_a_proxy_in_the_environment_is_not_used(self):
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "http://proxy.example:8080"}):
                stand = self.answering(ok({}))
                api.get("repos/o/r")
                self.assertEqual(stand.seen[0].host, "api.github.com")
                self.assertEqual(stand.seen[0].url, "https://api.github.com/repos/o/r")

    # -- the token --------------------------------------------------------------------------------

    def test_no_token_raises_with_no_request(self):
        stand = self.answering(ok({}))
        del os.environ["GH_TOKEN"]
        with self.assertRaises(ValueError):
            api.get("repos/o/r")
        self.assertEqual(stand.seen, [])

    def test_a_token_with_a_character_no_token_has_raises_without_it(self):
        stand = self.answering(ok({}))
        for token in ("", "ab cd", "ab\ncd", "ab\r\nX-Other: 1", "ab\u00e9"):
            with self.subTest(token=token), mock.patch.dict(os.environ, {"GH_TOKEN": token}):
                with self.assertRaises(ValueError) as caught:
                    api.get("repos/o/r")
                if token:
                    self.assertNotIn(token, str(caught.exception))
        self.assertEqual(stand.seen, [])

    def test_the_token_is_read_at_each_request_and_sent_as_a_bearer(self):
        stand = self.answering(ok({}), ok({}))
        api.get("repos/o/r")
        with mock.patch.dict(os.environ, {"GH_TOKEN": "stand-in.token_two"}):
            api.get("repos/o/r")
        self.assertEqual(stand.seen[0].headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(stand.seen[1].headers["authorization"], "Bearer stand-in.token_two")

    def test_the_token_is_in_no_answer_and_no_error(self):
        stand = self.answering(ok({"message": "Bad credentials"}, 401),
                               OSError(f"refused with {TOKEN}"),
                               (200, b"x" * 11, {}),
                               (200, b"not json", {}))
        first = api.get("repos/o/r")
        self.assertNoToken(repr(first))
        second = api.get("repos/o/r")
        self.assertIsNone(second.status)
        self.assertNoToken(repr(second))
        for most in (10, api.MOST):
            with self.assertRaises(ValueError) as caught:
                api.get("repos/o/r", most=most)
            self.assertNoToken(str(caught.exception))
            self.assertNoToken(repr(caught.exception.__cause__))
        self.assertEqual(len(stand.seen), 4)
        for guard in (lambda: False, lambda: "yes"):
            with self.assertRaises(ValueError) as caught:
                api.rerun(guard, REPOS, "MONTBRAIN/vadgr", 5)
            self.assertNoToken(str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            api.merge(passes, REPOS, "MONTBRAIN/vadgr", 7, HEAD.upper())
        self.assertNoToken(str(caught.exception))

    def test_no_module_that_holds_a_token_starts_a_process(self):
        holders = []
        for folder in ("verify", "oracle"):
            for path in sorted((SKILL / folder).glob("*.py")):
                text = path.read_text(encoding="utf-8")
                tree = ast.parse(text)
                imported = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imported |= {a.name for a in node.names}
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imported |= {node.module} | {f"{node.module}.{a.name}" for a in node.names}
                if "GH_TOKEN" in text or "verify.api" in imported:
                    holders.append(path.name)
                    self.assertEqual({n for n in imported if n.split(".")[0] in ("subprocess", "pty")}, set(),
                                     path.name)
                    calls = {f"os.{n.attr}" for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                             and isinstance(n.value, ast.Name) and n.value.id == "os"
                             and n.attr.startswith(("system", "popen", "exec", "spawn", "posix_spawn", "startfile"))}
                    self.assertEqual(calls, set(), path.name)
        self.assertIn("api.py", holders)

    # -- the answer -------------------------------------------------------------------------------

    def test_a_404_and_a_500_are_returned_with_their_status(self):
        self.answering(ok({"message": "Not Found"}, 404), ok({"message": "Server Error"}, 500))
        for status in (404, 500):
            answer = api.get("repos/o/r")
            self.assertEqual(answer.status, status)
            self.assertEqual(answer.said, f"GitHub answered {status}")
        self.assertIsInstance(answer.body, dict)

    def test_no_answer_is_a_status_of_none(self):
        self.answering(TimeoutError("timed out"), urllib.error.URLError("unreachable"),
                       http.client.RemoteDisconnected("gone"))
        for name in ("TimeoutError", "URLError", "RemoteDisconnected"):
            answer = api.get("repos/o/r")
            self.assertEqual((answer.status, answer.body), (None, None))
            self.assertIn(name, answer.said)

    def test_every_request_has_the_time_out(self):
        stand = self.answering(ok({}), ok({}, 204))
        api.get("repos/o/r")
        api.rerun(passes, REPOS, "MONTBRAIN/vadgr", 5)
        self.assertEqual([s.timeout for s in stand.seen], [api.TIMEOUT_S, api.TIMEOUT_S])
        self.assertIsInstance(api.TIMEOUT_S, int)
        self.assertGreater(api.TIMEOUT_S, 0)

    def test_a_body_over_most_fails_the_reading_and_one_at_most_is_read(self):
        self.answering((200, b'"' + b"x" * 8 + b'"', {}), (200, b'"' + b"x" * 9 + b'"', {}),
                       (200, b"y" * 11, {}), (404, b"z" * 11, {}))
        self.assertEqual(api.get("repos/o/r", most=10).body, "x" * 8)
        for accept in (api.JSON, api.RAW, api.JSON):
            with self.assertRaises(ValueError):
                api.get("repos/o/r", accept=accept, most=10)

    def test_no_read_asks_for_more_than_most_and_one_byte(self):
        stand = self.answering((200, b"y" * 50, {}), ok({"a": 1}))
        with self.assertRaises(ValueError):
            api.get("repos/o/r", accept=api.RAW, most=10)
        api.get("repos/o/r", most=10)
        self.assertTrue(stand.sizes)
        for size in stand.sizes:
            self.assertIsInstance(size, int)
            self.assertGreaterEqual(size, 0)
            self.assertLessEqual(size, 11)

    def test_most_is_a_positive_whole_number(self):
        stand = self.answering()
        for most in (0, -1, 1.5, True, "10"):
            with self.subTest(most=most), self.assertRaises(ValueError):
                api.get("repos/o/r", most=most)
        self.assertEqual(stand.seen, [])

    def test_no_header_is_in_an_answer(self):
        self.assertEqual([f.name for f in dataclasses.fields(api.Answer)], ["status", "body", "said"])
        link = '<https://api.github.com/repos/o/r/pulls?page=2>; rel="next"'
        self.answering(ok([{"n": 1}], headers={"Link": link, "X-Secret-Header": "kept-out"}))
        answer = api.get("repos/o/r/pulls?per_page=100&page=1")
        self.assertEqual(answer, api.Answer(200, [{"n": 1}], "GitHub answered 200"))
        self.assertNotIn("page=2", repr(answer))
        self.assertNotIn("kept-out", repr(answer))

    def test_json_is_parsed_and_a_raw_or_diff_body_is_bytes(self):
        stand = self.answering(ok({"a": [1]}), (200, b"raw \x00 bytes", {}), (200, b"diff --git a b", {}),
                               ok(status=204))
        self.assertEqual(api.get("repos/o/r").body, {"a": [1]})
        self.assertEqual(api.get("repos/o/r/contents/x", accept=api.RAW).body, b"raw \x00 bytes")
        self.assertEqual(api.get("repos/o/r/pulls/1", accept=api.DIFF).body, b"diff --git a b")
        self.assertIsNone(api.get("repos/o/r").body)
        self.assertEqual([s.headers["accept"] for s in stand.seen], [api.JSON, api.RAW, api.DIFF, api.JSON])

    def test_a_json_body_that_does_not_parse_fails_the_reading_of_a_2xx(self):
        self.answering((200, b"<html>", {}), (204, b"<html>", {}))
        for _ in range(2):
            with self.assertRaises(ValueError):
                api.get("repos/o/r")

    def test_a_json_body_that_does_not_parse_keeps_the_status_outside_2xx(self):
        self.answering((502, b"<html>bad gateway</html>", {}), (404, b"<html>", {}), (301, b"moved", {}))
        for status in (502, 404, 301):
            self.assertEqual(api.get("repos/o/r"), api.Answer(status, None, f"GitHub answered {status}"))

    def test_another_media_type_is_refused_before_any_request(self):
        stand = self.answering()
        for accept in ("text/html", "application/vnd.github.raw+json\r\nX-A: b", ""):
            with self.subTest(accept=accept), self.assertRaises(ValueError):
                api.get("repos/o/r", accept=accept)
        self.assertEqual(stand.seen, [])

    # -- the writes -------------------------------------------------------------------------------

    def writes(self):
        """Each write with good fields, and what it must send."""
        return {
            "merge": (lambda g: api.merge(g, REPOS, "MONTBRAIN/vadgr", 7, HEAD),
                      "PUT", "repos/MONTBRAIN/vadgr/pulls/7/merge", {"sha": HEAD, "merge_method": "squash"}),
            "tag": (lambda g: api.tag(g, REPOS, "MONTBRAIN/vadgr", "v0.5.10", HEAD),
                    "POST", "repos/MONTBRAIN/vadgr/git/refs", {"ref": "refs/tags/v0.5.10", "sha": HEAD}),
            "dispatch": (lambda g: api.dispatch(g, REPOS, "MONTBRAIN/vadgr", "master", "arm64"),
                         "POST", "repos/MONTBRAIN/vadgr/actions/workflows/candidate.yml/dispatches",
                         {"ref": "master", "inputs": {"architecture": "arm64"}}),
            "publish": (lambda g: api.publish(g, REPOS, "MONTBRAIN/vadgr", 987654321),
                        "PATCH", "repos/MONTBRAIN/vadgr/releases/987654321", {"draft": False}),
            "rerun": (lambda g: api.rerun(g, REPOS, "MONTBRAIN/vadgr", 123456789),
                      "POST", "repos/MONTBRAIN/vadgr/actions/runs/123456789/rerun-failed-jobs", None),
            "check_run": (lambda g: api.check_run(g, REPOS, "MONTBRAIN/vadgr-docs", HEAD, "failure", "fail",
                                                  "two findings"),
                          "POST", "repos/MONTBRAIN/vadgr-docs/check-runs",
                          {"name": "review", "head_sha": HEAD, "status": "completed", "conclusion": "failure",
                           "output": {"title": "fail", "summary": "two findings"}}),
        }

    def test_each_write_sends_its_fixed_method_path_and_fields(self):
        for name, (call, method, path, payload) in self.writes().items():
            with self.subTest(write=name):
                stand = self.answering(ok({"done": True}, 201))
                answer = call(passes)
                self.assertEqual(answer.status, 201)
                self.assertEqual(len(stand.seen), 1)
                seen = stand.seen[0]
                self.assertEqual((seen.method, seen.url), (method, f"https://api.github.com/{path}"))
                self.assertEqual(json.loads(seen.data) if seen.data else None, payload)
                self.assertEqual(seen.headers["authorization"], f"Bearer {TOKEN}")
                self.assertEqual(seen.timeout, api.TIMEOUT_S)

    def test_a_guard_that_fails_sends_nothing(self):
        def raises():
            raise RuntimeError("the tip moved")

        for name, (call, *_) in self.writes().items():
            for guard in (lambda: False, lambda: None, lambda: "yes", lambda: 1, raises):
                with self.subTest(write=name, guard=guard):
                    stand = self.answering(ok({}, 201))
                    with self.assertRaises((ValueError, RuntimeError)):
                        call(guard)
                    self.assertEqual(stand.seen, [])

    def test_the_guard_is_called_before_anything_else(self):
        order = []
        stand = self.answering(ok({}, 201))

        def guard():
            order.append(len(stand.seen))
            return True

        for name, (call, *_) in self.writes().items():
            with self.subTest(write=name):
                stand.answers.append(ok({}, 201))
                call(guard)
        self.assertEqual(order, [0, 1, 2, 3, 4, 5])

    def test_a_field_off_its_pattern_is_refused_and_nothing_is_sent(self):
        bad = {
            "repository": [
                lambda: api.merge(passes, REPOS, "MONTBRAIN/other", 7, HEAD),
                lambda: api.merge(passes, REPOS, "vadgr", 7, HEAD),
                lambda: api.tag(passes, {"x": "MONTBRAIN/../x"}, "MONTBRAIN/../x", "v1.2.3", HEAD),
                lambda: api.tag(passes, {"x": "o/r?x=1"}, "o/r?x=1", "v1.2.3", HEAD),
                lambda: api.dispatch(passes, {"x": "o/r/actions"}, "o/r/actions", "main", "x64"),
                lambda: api.publish(passes, REPOS, "MONTBRAIN/other", 5),
                lambda: api.rerun(passes, {"x": "o"}, "o", 5),
                lambda: api.check_run(passes, REPOS, None, HEAD, "success", "pass", "ok"),
                lambda: api.check_run(passes, ["MONTBRAIN/vadgr"], "MONTBRAIN/vadgr", HEAD, "success", "pass", "ok"),
            ],
            "pull request number": [
                lambda n=n: api.merge(passes, REPOS, "MONTBRAIN/vadgr", n, HEAD) for n in (0, -7, True, "7", 7.0, None)
            ],
            "run id": [
                lambda n=n: api.rerun(passes, REPOS, "MONTBRAIN/vadgr", n) for n in (0, -1, False, "5", 5.5)
            ],
            "commit id": [
                lambda c=c: api.merge(passes, REPOS, "MONTBRAIN/vadgr", 7, c) for c in
                (HEAD.upper(), HEAD[:39], HEAD + "0", HEAD[:39] + "g", None, "", "\u0660" * 40)
            ] + [
                lambda: api.tag(passes, REPOS, "MONTBRAIN/vadgr", "v1.2.3", HEAD[:7]),
                lambda: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", "main", "success", "pass", "ok"),
            ],
            "tag": [
                lambda t=t: api.tag(passes, REPOS, "MONTBRAIN/vadgr", t, HEAD) for t in
                ("1.2.3", "v1.2", "v1.2.3.4", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3-rc1", "V1.2.3",
                 "v\u0661.2.3", "x", "", None, "v1.2.3\n")
            ],
            "branch": [
                lambda b=b: api.dispatch(passes, REPOS, "MONTBRAIN/vadgr", b, "x64") for b in
                ("", "a/b", "a..b", "-x", "refs/heads/main", HEAD, "a b", "main\n", None)
            ],
            "check run": [
                lambda c=c: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, c, "pass", "ok") for c in
                ("neutral", "skipped", "success\n", "", None)
            ] + [
                lambda: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, "success", "", "ok"),
                lambda: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, "success", "pass", ""),
                lambda: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, "success", None, "ok"),
                lambda: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, "success", "pass",
                                      "x" * (api.SUMMARY + 1)),
                lambda: api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, "success", "x" * (api.TITLE + 1), "ok"),
            ],
        }
        stand = self.answering()
        for field, calls in bad.items():
            for k, call in enumerate(calls):
                with self.subTest(field=field, case=k), self.assertRaises(ValueError) as caught:
                    call()
                self.assertNoToken(str(caught.exception))
        self.assertEqual(stand.seen, [])

    def test_the_longest_check_run_text_is_sent(self):
        stand = self.answering(ok({}, 201))
        api.check_run(passes, REPOS, "MONTBRAIN/vadgr", HEAD, "success", "t" * api.TITLE, "s" * api.SUMMARY)
        self.assertEqual(json.loads(stand.seen[0].data)["output"],
                         {"title": "t" * api.TITLE, "summary": "s" * api.SUMMARY})

    def test_no_write_takes_a_method_or_a_path(self):
        for name in ("get", "merge", "tag", "dispatch", "publish", "rerun", "check_run"):
            params = set(inspect.signature(getattr(api, name)).parameters)
            self.assertEqual(params & {"method", "url"}, set(), name)
            if name != "get":
                self.assertNotIn("path", params, name)
                self.assertEqual(next(iter(inspect.signature(getattr(api, name)).parameters)), "guard", name)
        public = {n for n, v in vars(api).items() if callable(v) and not n.startswith("_")
                  and getattr(v, "__module__", None) == api.__name__}
        self.assertEqual(public, {"get", "merge", "tag", "dispatch", "publish", "rerun", "check_run", "transport", "Answer",
                                  "limit"})


class DispatchApiTests(unittest.TestCase):
    setUp, answering = ApiTests.setUp, ApiTests.answering

    def test_dispatch_sends_exactly_the_branch_and_the_architecture(self):
        self.assertEqual(api.ARCHITECTURES, ("x64", "arm64"))
        for architecture in api.ARCHITECTURES:
            with self.subTest(architecture=architecture):
                stand = self.answering(ok(None, 204))
                self.assertEqual(api.dispatch(passes, REPOS, "MONTBRAIN/vadgr", "master", architecture).status, 204)
                self.assertEqual(json.loads(stand.seen[0].data), {"ref": "master", "inputs": {"architecture": architecture}})

    def test_the_api_module_the_candidates_and_the_decision_name_the_same_architectures(self):
        from verify import candidates, decision
        self.assertEqual(api.ARCHITECTURES, candidates.ARCHITECTURES)
        self.assertEqual(api.ARCHITECTURES, decision._ARCHITECTURES)

    def test_an_architecture_outside_the_list_is_refused_and_nothing_is_sent(self):
        stand = self.answering()
        for architecture in ("x86", "X64", "arm", "", None, "x64\n", ["x64"], 64):
            with self.subTest(architecture=architecture), self.assertRaises(ValueError):
                api.dispatch(passes, REPOS, "MONTBRAIN/vadgr", "master", architecture)
        self.assertEqual(stand.seen, [])


class PublishApiTests(unittest.TestCase):
    setUp, answering = ApiTests.setUp, ApiTests.answering

    def test_publish_calls_the_guard_first_and_sends_only_draft_false(self):
        stand = self.answering(ok({"draft": False}))
        order = []

        def guard():
            order.append(len(stand.seen))
            return True

        self.assertEqual(api.publish(guard, REPOS, "MONTBRAIN/vadgr", 42).status, 200)
        self.assertEqual(order, [0])
        seen = stand.seen[0]
        self.assertEqual((seen.method, seen.url), ("PATCH", "https://api.github.com/repos/MONTBRAIN/vadgr/releases/42"))
        self.assertEqual(json.loads(seen.data), {"draft": False})

    def test_a_repository_not_named_or_a_number_that_is_not_whole_is_refused_and_nothing_is_sent(self):
        stand = self.answering()
        calls = [lambda: api.publish(passes, REPOS, "MONTBRAIN/other", 42), lambda: api.publish(passes, REPOS, "vadgr", 42)]
        calls += [lambda n=n: api.publish(passes, REPOS, "MONTBRAIN/vadgr", n) for n in (0, -1, True, "42", 4.2, None)]
        for k, call in enumerate(calls):
            with self.subTest(case=k), self.assertRaises(ValueError):
                call()
        with self.assertRaises(ValueError):
            api.publish(lambda: False, REPOS, "MONTBRAIN/vadgr", 42)
        self.assertEqual(stand.seen, [])


MERGE_PATH = re.compile(r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls/[1-9][0-9]*/merge")
COMMENTS_PATH = re.compile(r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[1-9][0-9]*/comments")


class LimitTests(unittest.TestCase):
    """A job narrows the writes the module sends, and nothing in it can widen them again. Each test
    starts with no limit and puts the module's private state back after it."""

    def setUp(self):
        ApiTests.setUp(self)
        state = mock.patch.object(api, "_allowed", None)
        state.start()
        self.addCleanup(state.stop)

    answering = ApiTests.answering
    writes = ApiTests.writes

    def test_under_a_limit_of_merges_only_merge_is_sent(self):
        api.limit((("PUT", MERGE_PATH),))
        for name, (call, method, path, _) in self.writes().items():
            with self.subTest(write=name):
                stand = self.answering(ok({}, 200))
                if name == "merge":
                    self.assertEqual(call(passes).status, 200)
                    self.assertEqual([(s.method, s.url) for s in stand.seen], [(method, f"https://api.github.com/{path}")])
                else:
                    with self.assertRaises(ValueError):
                        call(passes)
                    self.assertEqual(stand.seen, [])

    def test_a_method_or_path_outside_the_list_is_refused_before_any_request(self):
        api.limit((("PUT", MERGE_PATH),))
        stand = self.answering()
        for method, path in (("POST", "repos/o/r/pulls/7/merge"), ("PUT", "repos/o/r/issues/7/comments"),
                             ("DELETE", "repos/o/r/pulls/7/merge"), ("PATCH", "repos/o/r/pulls/7/merge"),
                             ("POST", "repos/o/r/git/refs"), ("PUT", "repos/o/r/pulls/7/merge/x"),
                             ("PUT", "repos/o/r/pulls/0/merge"), ("put", "repos/o/r/pulls/7/merge")):
            with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                api._request(method, path, {})
        self.assertEqual(stand.seen, [])

    def test_the_refusal_comes_before_the_token_is_read(self):
        api.limit(())
        self.answering()
        with mock.patch.object(api, "_token", side_effect=AssertionError("the token was read")):
            with self.assertRaises(ValueError):
                api.merge(passes, REPOS, "MONTBRAIN/vadgr", 7, HEAD)

    def test_get_is_not_limited(self):
        api.limit(())
        stand = self.answering(ok({"a": 1}))
        self.assertEqual(api.get("repos/o/r").body, {"a": 1})
        self.assertEqual([s.method for s in stand.seen], ["GET"])

    def test_with_no_limit_every_write_is_sent(self):
        for name, (call, *_) in self.writes().items():
            with self.subTest(write=name):
                stand = self.answering(ok({}, 201))
                call(passes)
                self.assertEqual(len(stand.seen), 1)

    def test_a_second_limit_may_narrow_and_never_widen(self):
        api.limit((("PUT", MERGE_PATH), ("POST", COMMENTS_PATH)))
        for wider in ((("PUT", MERGE_PATH), ("POST", COMMENTS_PATH), ("POST", re.compile("repos/.*"))),
                      (("PUT", COMMENTS_PATH),), (("PUT", re.compile(MERGE_PATH.pattern, re.I)),)):
            with self.subTest(wider=wider), self.assertRaises(ValueError):
                api.limit(wider)
        stand = self.answering(ok({}, 201))
        api._request("POST", "repos/o/r/issues/7/comments", {"body": "x"})
        self.assertEqual(len(stand.seen), 1)
        api.limit((("PUT", MERGE_PATH), ("POST", COMMENTS_PATH)))
        api.limit((("PUT", MERGE_PATH),))
        self.answering()
        with self.assertRaises(ValueError):
            api._request("POST", "repos/o/r/issues/7/comments", {"body": "x"})
        with self.assertRaises(ValueError):
            api.limit((("PUT", MERGE_PATH), ("POST", COMMENTS_PATH)))
        api.limit(())
        with self.assertRaises(ValueError):
            api.limit((("PUT", MERGE_PATH),))

    def test_a_list_of_another_shape_is_refused_and_changes_nothing(self):
        for bad in (None, "PUT", [("PUT", MERGE_PATH)], (("PUT", MERGE_PATH.pattern),), (("PUT",),),
                    ((1, MERGE_PATH),), (("put", MERGE_PATH),), (("PUT", MERGE_PATH, 1),)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                api.limit(bad)
        self.assertIsNone(api._allowed)

    def test_no_public_name_resets_or_widens_the_list(self):
        public = {n for n in vars(api) if not n.startswith("_")}
        for word in ("reset", "unlimit", "widen", "clear", "allow"):
            self.assertEqual({n for n in public if word in n.lower()}, set(), word)
        self.assertEqual(list(inspect.signature(api.limit).parameters), ["allowed"])


CREATED = "created=%3E%3D2026-12-05"
RUNS = "repos/o/r/actions/workflows/candidate.yml/runs"


class ApiRuleTests(unittest.TestCase):
    """The one escape a path may hold: the candidate runs' filter, one whole parameter after the
    first `?`, at most once."""

    setUp, answering = ApiTests.setUp, ApiTests.answering

    def test_the_filter_is_sent_alone_first_last_and_between_two_parameters(self):
        paths = (f"{RUNS}?{CREATED}", f"{RUNS}?{CREATED}&per_page=100", f"{RUNS}?per_page=100&{CREATED}",
                 f"{RUNS}?per_page=100&{CREATED}&page=2", f"{RUNS}?created=%3E%3D1999-01-31&page=1")
        stand = self.answering(*(ok({}) for _ in paths))
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(api.get(path).status, 200)
        self.assertEqual([s.url for s in stand.seen], [f"https://api.github.com/{p}" for p in paths])

    def test_the_filter_anywhere_else_or_of_another_shape_is_refused_before_any_request(self):
        stand = self.answering()
        refused = (
            f"repos/o/{CREATED}/runs",                         # before the first ?
            f"repos/o/r/{CREATED}?page=1",
            f"{RUNS}?{CREATED}&{CREATED}",                     # twice
            f"{RUNS}?{CREATED}&page=1&{CREATED}",
            f"{RUNS}?created=%3E%3D2026-12-5",                 # a date of another shape
            f"{RUNS}?created=%3E%3D26-12-05",
            f"{RUNS}?created=%3E%3D2026/12/05",
            f"{RUNS}?created=%3E%3D2026-12-05T00",
            f"{RUNS}?created=%3E%3D\u0662\u0660\u0662\u0666-12-05",   # digits outside 0-9
            f"{RUNS}?created=%3E%3D2026-\uff11\uff12-05",
            f"{RUNS}?{CREATED}x&page=1",                       # more text before &
            f"{RUNS}?{CREATED}-&page=1",
            f"{RUNS}?x{CREATED}",                              # inside a longer parameter
            f"{RUNS}?page=1&x{CREATED}",
            f"{RUNS}?per_page=1{CREATED}",
            f"{RUNS}?updated=%3E%3D2026-12-05",                # under another name
            f"{RUNS}?branch=%3E%3D2026-12-05",
            f"{RUNS}?created=%3e%3d2026-12-05",                # another spelling of the escape
            f"{RUNS}?created=%3C%3D2026-12-05",
            f"{RUNS}?a?{CREATED}",                             # a second ? is in the first parameter
        )
        for path in refused:
            with self.subTest(path=path), self.assertRaises(ValueError):
                api.get(path)
        self.assertEqual(stand.seen, [])

    def test_every_other_percent_is_still_refused_beside_the_filter(self):
        stand = self.answering()
        for path in (f"{RUNS}?{CREATED}&x=%2e%2e", f"{RUNS}?{CREATED}&b=a%2Fb", f"{RUNS}?{CREATED}&%",
                     f"{RUNS}%2F?{CREATED}", f"{RUNS}?{CREATED}&x=%252e", f"repos/o/r/%2e%2e?{CREATED}"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                api.get(path)
        self.assertEqual(stand.seen, [])

    def test_the_rest_of_a_path_with_the_filter_meets_every_other_rule(self):
        stand = self.answering()
        for path in (f"/{RUNS}?{CREATED}", f"repos//o/r?{CREATED}", f"repos/o/../r?{CREATED}",
                     f"{RUNS}?{CREATED}&x=..", f"{RUNS}?{CREATED}&x=a b", f"https://evil.example/x?{CREATED}",
                     f"{RUNS}?{CREATED}#x", f"{RUNS}?{CREATED}&x=a//b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                api.get(path)
        self.assertEqual(stand.seen, [])


class Cut(Body):
    """A body whose read ends early, as http.client reports a connection closed mid-body."""

    def read(self, size=-1):
        self.sizes.append(size)
        raise http.client.IncompleteRead(b"ab", 6)


class CutStandIn(StandIn):
    def https_open(self, req):
        response = super().https_open(req)
        return urllib.response.addinfourl(Cut(b"", self.sizes), response.headers, req.full_url, 200)


class ShortBodyTests(unittest.TestCase):
    """A body cut short is no answer, so the caller's one retry for no answer applies."""

    setUp, answering = ApiTests.setUp, ApiTests.answering

    def test_a_length_that_is_not_ascii_digits_is_read_as_no_length(self):
        # A superscript two is a digit to str.isdigit, and int() refuses it.
        self.answering((200, b"abc", {"Content-Length": "²"}))
        answer = api.get("repos/o/r", accept=api.RAW)
        self.assertEqual((answer.status, answer.body), (200, b"abc"))

    def test_a_body_shorter_than_its_content_length_is_no_answer(self):
        for accept, body in ((api.JSON, b'{"a":'), (api.RAW, b"abc")):
            with self.subTest(accept=accept):
                self.answering((200, body, {"Content-Length": "8"}))
                answer = api.get("repos/o/r", accept=accept)
                self.assertEqual((answer.status, answer.body), (None, None))
                self.assertTrue(answer.said.startswith("no answer"), answer.said)

    def test_a_read_that_ends_early_is_no_answer(self):
        stand = CutStandIn(ok({"a": 1}, headers={"Content-Length": "8"}))
        seam = mock.patch.object(api, "transport", lambda: stand)
        seam.start()
        self.addCleanup(seam.stop)
        answer = api.get("repos/o/r")
        self.assertEqual((answer.status, answer.body), (None, None))
        self.assertIn("IncompleteRead", answer.said)

    def test_a_body_of_exactly_its_content_length_is_an_answer(self):
        self.answering((200, b'{"a":1}', {"Content-Length": "7"}))
        answer = api.get("repos/o/r")
        self.assertEqual((answer.status, answer.body), (200, {"a": 1}))
        self.answering((200, b"raw", {"Content-Length": "3"}))
        self.assertEqual(api.get("repos/o/r/contents/x", accept=api.RAW).body, b"raw")

    def test_a_body_with_no_content_length_is_read_as_today(self):
        self.answering((200, b'{"a":1}', {"Transfer-Encoding": "chunked"}))
        self.assertEqual(api.get("repos/o/r").body, {"a": 1})
        self.answering((404, b'{"message":"Not Found"}', {}))
        self.assertEqual(api.get("repos/o/r").status, 404)

    def test_a_body_over_most_is_still_refused_whatever_its_length_says(self):
        for length in ("11", "5", None):
            with self.subTest(length=length):
                self.answering((200, b"x" * 11, {"Content-Length": length} if length else {}))
                with self.assertRaises(ValueError):
                    api.get("repos/o/r/contents/x", accept=api.RAW, most=10)


if __name__ == "__main__":
    unittest.main()
