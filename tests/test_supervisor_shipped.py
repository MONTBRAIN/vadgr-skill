"""What a product has on its default branch after its highest release."""
import unittest

from tests.test_effects_kinds import FakeApi

from supervisor.shipped import shipped

REPO = "ORG/vadgr"
A, B, C = "a" * 40, "b" * 40, "c" * 40


def merged(number, commit, ref="vadgr/1.14/vadgr-1.0.0", base="master", at="2027-01-01T00:00:00Z"):
    return {"number": number, "head": {"ref": ref}, "base": {"ref": base}, "merged_at": at, "merge_commit_sha": commit,
            "created_at": "2026-12-30T00:00:00Z"}


class ShippedTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.tags("v0.9.0", "v0.10.0", "nightly")
        self.api.answers[f"repos/{REPO}"] = {"default_branch": "master"}
        self.pulls()
        self.after(B)

    def tags(self, *names):
        self.api.answers[f"repos/{REPO}/tags?per_page=100&page=1"] = [{"name": n} for n in names]

    def pulls(self, *rows):
        self.api.answers[f"repos/{REPO}/pulls?state=closed&sort=created&direction=desc&per_page=100&page=1"] = list(rows)

    def after(self, *commits, page=1, total=None, tag="v0.10.0"):
        self.api.answers[f"repos/{REPO}/compare/{tag}...master?per_page=100&page={page}"] = {
            "total_commits": len(commits) if total is None else total, "commits": [{"sha": c} for c in commits]}

    def test_the_commits_after_the_highest_tag_and_the_merges_among_them(self):
        self.pulls(merged(3, C), merged(2, B), merged(4, B, ref="feat/x"), merged(5, B, base="side"), merged(6, B, at=None))
        got = shipped(self.api, REPO)
        self.assertEqual((got.tags, got.after, [r["number"] for r in got.waiting]),
                         (("v0.9.0", "v0.10.0", "nightly"), frozenset({B}), [2]))

    def test_every_page_of_the_commits(self):
        many = [f"{n:040x}" for n in range(100)]
        self.after(*many, total=101)
        self.after(A, page=2, total=101)
        self.assertEqual(shipped(self.api, REPO).after, frozenset({*many, A}))

    def test_the_list_of_merges_ends_at_the_start_of_the_system(self):
        old = [{**merged(n, B, ref="feat/x"), "created_at": "2026-01-01T00:00:00Z"} for n in range(100)]
        self.pulls(*old)
        shipped(self.api, REPO)
        self.assertFalse(any("pulls" in path and "page=2" in path for path in self.api.asked))

    def test_with_no_release_every_merge_waits(self):
        self.tags("nightly")
        self.pulls(merged(3, C))
        got = shipped(self.api, REPO)
        self.assertEqual((got.after, len(got.waiting)), (frozenset(), 1))
        self.assertFalse(any("/compare/" in path for path in self.api.asked))

    def test_what_cannot_be_read_is_an_error(self):
        self.after(A, total=2)
        self.after(page=2, total=2)
        with self.assertRaisesRegex(ValueError, "1 of 2"):
            shipped(self.api, REPO)
        self.after(B)
        for path in (f"repos/{REPO}", f"repos/{REPO}/tags?per_page=100&page=1", f"repos/{REPO}/compare/v0.10.0...master?per_page=100&page=1"):
            with self.subTest(path=path):
                kept, self.api.answers[path] = self.api.answers[path], 502
                with self.assertRaises(ValueError):
                    shipped(self.api, REPO)
                for bad in ({}, {"default_branch": 5}, {"total_commits": "1", "commits": [{"sha": B}]}, {"total_commits": 1, "commits": [5]}):
                    self.api.answers[path] = bad
                    with self.assertRaises(ValueError):
                        shipped(self.api, REPO)
                self.api.answers[path] = kept


if __name__ == "__main__":
    unittest.main()
