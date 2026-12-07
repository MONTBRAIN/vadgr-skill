"""What GitHub says, read from answers fetched before anything was read."""

import unittest

from oracle.answers import PAGE, PAGES
from verify.facts import Beyond, Facts, Stored, wanted

REPOS = {"vadgr": "o/vadgr", "vadgr-docs": "o/vadgr-docs"}
RELEASES = "repos/o/vadgr/releases?"
TAGS = "repos/o/vadgr/tags?"
PULLS = "repos/o/vadgr/pulls?state=closed&sort=created&direction=desc&"


def at(path, page):
    return f"{path}per_page={PAGE}&page={page}"


def ok(body):
    return {"status": 200, "body": body}


def release(version, **more):
    return {"tag_name": f"v{version}", "draft": False, "prerelease": False, **more}


def tag(version):
    return {"name": f"v{version}"}


def facts(stored, repositories=REPOS):
    return Facts(Stored(stored), repositories)


def one_page(path, rows):
    return {at(path, 1): ok(rows)}


def full_pages(path, pages, row):
    return {at(path, p): ok([row(p, k) for k in range(PAGE)]) for p in range(1, pages + 1)}


class StoredTests(unittest.TestCase):
    def test_a_stored_answer_and_a_path_not_stored(self):
        stored = Stored({"repos/o/r": {"status": 404, "body": {"message": "Not Found"}}})
        answer = stored.get("repos/o/r")
        self.assertEqual((answer.status, answer.body), (404, {"message": "Not Found"}))
        self.assertIn("404", answer.said)
        with self.assertRaises(ValueError):
            stored.get("repos/o/other")
        with self.assertRaises(ValueError):
            stored.git("vadgr", "log")

    def test_a_stored_answer_of_another_shape_is_refused(self):
        for value in ({"body": []}, {"status": "200", "body": []}, [], {"status": True, "body": []}):
            with self.assertRaises(ValueError, msg=value):
                Stored({"p": value}).get("p")

    def test_a_404_and_a_500_raise(self):
        for status in (404, 500):
            got = facts({at(RELEASES, 1): {"status": status, "body": None}, **one_page(TAGS, [])})
            with self.assertRaises(ValueError):
                got.released("vadgr", "1.0.0")


class ReleaseTests(unittest.TestCase):
    def test_a_release_with_its_tag_is_released_and_newest_is_by_number(self):
        got = facts({**one_page(RELEASES, [release("0.4.9"), release("0.4.12"), release("0.4.10")]),
                     **one_page(TAGS, [tag("0.4.9"), tag("0.4.12"), tag("0.4.10")])})
        self.assertTrue(got.released("vadgr", "0.4.12"))
        self.assertFalse(got.released("vadgr", "0.4.11"))
        self.assertEqual(got.newest("vadgr"), "0.4.12")
        self.assertEqual(got.stopped, set())

    def test_a_draft_a_prerelease_and_a_release_with_no_tag_are_not_released(self):
        got = facts({**one_page(RELEASES, [release("1.0.0", draft=True), release("1.1.0", prerelease=True),
                                           release("1.2.0"), release("0.9.0")]),
                     **one_page(TAGS, [tag("1.0.0"), tag("1.1.0"), tag("0.9.0")])})
        for version in ("1.0.0", "1.1.0", "1.2.0"):
            self.assertFalse(got.released("vadgr", version), version)
        self.assertEqual(got.newest("vadgr"), "0.9.0")

    def test_a_tag_name_that_is_no_version_is_not_released(self):
        got = facts({**one_page(RELEASES, [{"tag_name": "nightly", "draft": False, "prerelease": False}]),
                     **one_page(TAGS, [{"name": "nightly"}])})
        self.assertIsNone(got.newest("vadgr"))

    def test_no_release_gives_no_newest(self):
        self.assertIsNone(facts({**one_page(RELEASES, []), **one_page(TAGS, [])}).newest("vadgr"))

    def test_releases_cut_after_page_20_decide_only_what_they_read(self):
        stored = {**full_pages(RELEASES, PAGES, lambda p, k: release(f"1.{p}.{k}")),
                  **one_page(TAGS, [tag("1.1.0")])}
        got = facts(stored)
        self.assertTrue(got.released("vadgr", "1.1.0"))
        self.assertFalse(got.released("vadgr", "1.1.1"))       # read, and its tag is missing
        with self.assertRaises(Beyond):
            got.released("vadgr", "9.9.9")
        with self.assertRaises(Beyond):
            got.newest("vadgr")
        self.assertEqual(got.stopped, {RELEASES})
        self.assertEqual(str(Beyond()), "beyond the 20 pages read")

    def test_tags_cut_after_page_20_decide_only_what_they_read(self):
        stored = {**one_page(RELEASES, [release("2.0.0"), release("1.0.0")]),
                  **full_pages(TAGS, PAGES, lambda p, k: tag(f"1.{p}.{k}") if (p, k) != (1, 0) else tag("1.0.0"))}
        got = facts(stored)
        self.assertTrue(got.released("vadgr", "1.0.0"))
        self.assertFalse(got.released("vadgr", "3.0.0"))        # no release at all, and the releases were all read
        with self.assertRaises(Beyond):
            got.released("vadgr", "2.0.0")
        with self.assertRaises(Beyond):
            got.newest("vadgr")
        self.assertEqual(got.stopped, {TAGS})


class MergedTests(unittest.TestCase):
    def test_merged_closed_and_missing(self):
        got = facts(one_page(PULLS, [{"number": 9, "merged_at": "2026-01-01T00:00:00Z"},
                                     {"number": 7, "merged_at": None}]))
        self.assertTrue(got.merged("o/vadgr", 9))
        self.assertFalse(got.merged("o/vadgr", 7))
        self.assertFalse(got.merged("o/vadgr", 8))
        self.assertFalse(got.merged("o/vadgr", 3))
        self.assertFalse(facts(one_page(PULLS, [])).merged("o/vadgr", 1))

    def test_a_history_of_25_pages_stops_after_page_20(self):
        top = PAGES * PAGE + 1000

        def row(p, k):
            n = top - (p - 1) * PAGE - k
            return {"number": n, "merged_at": None if n % 7 == 3 else "2026-01-01T00:00:00Z"}

        stored = full_pages(PULLS, 25, row)
        got = facts(stored)
        oldest = top - PAGES * PAGE + 1
        self.assertTrue(got.merged("o/vadgr", oldest))
        self.assertFalse(got.merged("o/vadgr", top + 5))
        with self.assertRaises(Beyond):
            got.merged("o/vadgr", oldest - 1)
        self.assertEqual(got.stopped, {PULLS})


class ChecksTests(unittest.TestCase):
    RULES = "repos/o/vadgr/rules/branches/master"
    RUNS = "repos/o/vadgr/commits/abc/check-runs?"

    def test_the_required_checks_of_the_branch_rules(self):
        rules = [{"type": "deletion"},
                 {"type": "required_status_checks", "parameters": {"required_status_checks": [
                     {"context": "suite", "integration_id": 15368}, {"context": "scan"}]}}]
        got = facts({self.RULES: ok(rules)})
        self.assertEqual(got.required("vadgr", "master"), [("scan", None), ("suite", 15368)])

    def test_check_runs_paged_inside_their_object(self):
        first = [{"name": f"c{k}", "app": {"id": 1}} for k in range(PAGE)]
        stored = {at(self.RUNS, 1): ok({"total_count": PAGE + 1, "check_runs": first}),
                  at(self.RUNS, 2): ok({"total_count": PAGE + 1, "check_runs": [{"name": "last", "app": None}]})}
        got = facts(stored).ran("vadgr", "abc")
        self.assertEqual(len(got), PAGE + 1)
        self.assertIn(("last", None), got)
        self.assertIn(("c0", 1), got)

    def test_check_runs_past_20_pages_are_refused(self):
        stored = {at(self.RUNS, p): ok({"check_runs": [{"name": f"{p}.{k}", "app": {"id": 1}} for k in range(PAGE)]})
                  for p in range(1, PAGES + 1)}
        with self.assertRaises(ValueError):
            facts(stored).ran("vadgr", "abc")

    def test_answers_of_another_shape_are_refused(self):
        for stored in ({self.RULES: ok({"type": "x"})},
                       {self.RULES: ok([{"type": "required_status_checks", "parameters": {}}])}):
            with self.assertRaises(ValueError):
                facts(stored).required("vadgr", "master")
        with self.assertRaises(ValueError):
            facts({at(self.RUNS, 1): ok([])}).ran("vadgr", "abc")
        with self.assertRaises(ValueError):
            facts({at(RELEASES, 1): ok({"a": 1}), **one_page(TAGS, [])}).newest("vadgr")



class ShapeTests(unittest.TestCase):
    def test_every_fact_read_from_an_answer_of_another_shape_raises(self):
        cases = [
            ({**one_page(RELEASES, [{"tag_name": "v1.0.0", "prerelease": False}]), **one_page(TAGS, [])}, "newest"),
            ({**one_page(RELEASES, [{"tag_name": 1, "draft": False, "prerelease": False}]), **one_page(TAGS, [])}, "newest"),
            ({**one_page(RELEASES, [release("1.0.0", draft="no")]), **one_page(TAGS, [])}, "newest"),
            ({**one_page(RELEASES, [release("1.0.0", prerelease=0)]), **one_page(TAGS, [])}, "newest"),
            ({**one_page(RELEASES, [release("1.0.0")]), **one_page(TAGS, [{"name": ["v1.0.0"]}])}, "newest"),
            (one_page(PULLS, [{"number": "123", "merged_at": None}]), "merged"),
            (one_page(PULLS, [{"number": True, "merged_at": None}]), "merged"),
            (one_page(PULLS, [{"number": 5, "merged_at": 7}]), "merged"),
            (one_page(PULLS, [{"merged_at": None}]), "merged"),
            ({ChecksTests.RULES: ok([{"type": "required_status_checks", "parameters": [1]}])}, "required"),
            ({ChecksTests.RULES: ok([{"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "a", "integration_id": "x"}]}}])}, "required"),
            ({at(ChecksTests.RUNS, 1): ok({"check_runs": [{"name": "a", "app": "x"}]})}, "ran"),
            ({at(ChecksTests.RUNS, 1): ok({"check_runs": [{"name": "a", "app": {"id": [1]}}]})}, "ran"),
            ({at(ChecksTests.RUNS, 1): ok({"check_runs": [{"name": "a", "app": {"id": True}}]})}, "ran"),
            ({ChecksTests.RULES: ok([{"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "a", "integration_id": False}]}}])}, "required"),
        ]
        calls = {"newest": lambda f: f.newest("vadgr"), "merged": lambda f: f.merged("o/vadgr", 5),
                 "required": lambda f: f.required("vadgr", "master"), "ran": lambda f: f.ran("vadgr", "abc")}
        for stored, kind in cases:
            with self.assertRaises(ValueError, msg=(kind, stored)):
                calls[kind](facts(stored))
        with self.assertRaises(ValueError):
            Stored(None)

    def test_a_tag_with_more_than_a_version_is_no_version(self):
        got = facts({**one_page(RELEASES, [release("1.0.0-rc1"), release("0.9.0")]),
                     **one_page(TAGS, [tag("1.0.0-rc1"), tag("1.0.0"), tag("0.9.0")])})
        self.assertEqual(got.newest("vadgr"), "0.9.0")
        self.assertFalse(got.released("vadgr", "1.0.0-rc1"))

    def test_cut_tags_with_the_newest_release_tagged_decide_newest(self):
        stored = {**one_page(RELEASES, [release("2.0.0"), release("1.0.0")]),
                  **full_pages(TAGS, PAGES, lambda p, k: tag("2.0.0") if (p, k) == (1, 0) else tag(f"0.{p}.{k}"))}
        self.assertEqual(facts(stored).newest("vadgr"), "2.0.0")

    def test_the_checks_of_two_rules_are_joined_and_sorted(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "b", "integration_id": 9}]}},
                 {"type": "required_status_checks", "parameters": {"required_status_checks": [
                     {"context": "b", "integration_id": 2}, {"context": "a"}, {"context": "b"}]}}]
        got = facts({ChecksTests.RULES: ok(rules)}).required("vadgr", "master")
        self.assertEqual(got, [("a", None), ("b", None), ("b", 2), ("b", 9)])
        many = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "c", "integration_id": n} for n in range(30, 0, -1)]}}]
        got = facts({ChecksTests.RULES: ok(many)}).required("vadgr", "master")
        self.assertEqual(got, [("c", n) for n in range(1, 31)])

class WantedTests(unittest.TestCase):
    def test_a_pull_request_of_a_product(self):
        self.assertEqual(wanted(REPOS, "vadgr", "master", "abc", docs=False), [
            ("repos/o/vadgr/rules/branches/master", None),
            ("repos/o/vadgr/commits/abc/check-runs?", "check_runs"),
        ])

    def test_a_pull_request_of_the_documents(self):
        got = wanted(REPOS, "vadgr-docs", "master", "abc", docs=True)
        self.assertEqual(got[:3], [(RELEASES, "cut"), (TAGS, "cut"), (PULLS, "cut")])
        self.assertEqual(got[3:6], [("repos/o/vadgr-docs/releases?", "cut"), ("repos/o/vadgr-docs/tags?", "cut"),
                                    ("repos/o/vadgr-docs/pulls?state=closed&sort=created&direction=desc&", "cut")])
        self.assertEqual(got[6:], [("repos/o/vadgr-docs/rules/branches/master", None),
                                   ("repos/o/vadgr-docs/commits/abc/check-runs?", "check_runs")])


if __name__ == "__main__":
    unittest.main()
