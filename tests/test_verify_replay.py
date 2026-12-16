"""The record as the oracle's and the gates' answers: each git question of the ten shapes answered
from what the fetch job stored, as git answers it in the clone; the releases of a tag from the list;
and each tree as the files of a commit. These tests read a record and import no API module."""

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.github_from_git import Answer, Clone, GitHubFromGit
from tests.oracle_record import LocalAnswers
from tests.support import discard

from obligations import heads
from oracle.signals import Line, Repo
from verify import cells, closure
from verify.closure import Allow, File
from verify.record import NotFetched, Recorder, read
from verify.replay import Replay, listing, manifest, rows

FULL = "ORG/vadgr"
OTHER_ID = ("0123456789abcdef" * 3)[:40]
SKILL = ("fedcba9876543210" * 3)[:40]
REPO = Repo("vadgr", FULL, "refs/heads/main", "refs/tags/", "main")
EMPTY_TREE = hashlib.sha1(b"tree 0\x00").hexdigest()
TAGS = "--format=%(refname)%00%(objectname)%00%(*objectname)"


def run_of(sha: str) -> dict:
    return {"repository": "ORG/docs", "id": 1, "attempt": 1, "sha": sha, "started": "2026-12-08T00:00:00Z"}


class World(unittest.TestCase):
    """A history with a merge, a rename, a mode change, a link, a submodule, an evidence folder,
    a lightweight and an annotated version tag and a tag of another pattern."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        c = cls.c = Clone(cls.tmp / "vadgr")
        cls.first = c.commit({"a.txt": "a\n", "src/a.rs": "0\n"}, "first", "2026-11-01T00:00:00Z")
        cls.second = c.commit({"a.txt": None, "b.txt": "a\n", "src/a.rs": "1\n", "tool.sh": ("100755", "echo\n"),
                               "link": ("120000", "src/a.rs"), "sub": ("160000", OTHER_ID),
                               "E2E/0.1.0/e2e.md": "# runbook\n",
                               "e2e_evidence/vadgr-0.1.0/.gitattributes": "* -text\n",
                               "e2e_evidence/vadgr-0.1.0/run.log": "ok\r\n", "m.py": "import os\n"},
                              "second\n\nbody line", "2026-12-06T00:00:00Z")
        side_files = dict(c.files)
        c.files = {"a.txt": "a\n", "src/a.rs": "0\n", "side.txt": "s\n"}
        cls.side = c.commit(message="side", when="2026-12-06T01:00:00Z", parents=[cls.first], branch="side")
        c.files = {**side_files, "side.txt": "s\n"}
        cls.merge = c.commit(message="Merge side", when="2026-12-07T00:00:00Z", parents=[cls.second, cls.side])
        cls.third = c.commit({"tool.sh": ("100644", "echo\n"), "sub": ("160000", SKILL)},
                             f"Revert\n\nThis reverts commit {cls.first}.", "2026-12-08T00:00:00Z")
        c.tag("v0.1.0", cls.second)
        c.tag("v0.2.0", cls.merge, annotated=True)
        c.tag("x-1", cls.first)
        cls.gh = GitHubFromGit({FULL: (c.path, "main")})
        cls.gh.lists[f"repos/{FULL}/releases?"] = [
            {"tag_name": "v0.1.0", "draft": False, "prerelease": False, "published_at": "2026-12-06T02:00:00Z"},
            {"tag_name": "v0.2.0", "draft": True, "prerelease": False, "published_at": None},
            {"tag_name": "v0.3.0", "draft": False, "prerelease": True, "published_at": "2026-12-09T00:00:00Z"}]
        cls.store = cls.tmp / "store"
        rec = Recorder(cls.store, cls.gh)
        tip = rec.ask(f"repos/{FULL}/git/ref/heads/main").body["object"]["sha"]
        history = rec.listed(f"repos/{FULL}/commits?sha={tip}&")
        rec.listed(f"repos/{FULL}/tags?")
        rec.listed(f"repos/{FULL}/releases?")
        for one in history:
            rec.ask(f"repos/{FULL}/git/trees/{one['commit']['tree']['sha']}?recursive=1")
        rec.ask(f"repos/{FULL}/git/commits/{cls.second}")
        tree = rec.ask(f"repos/{FULL}/git/commits/{cls.second}").body["tree"]["sha"]
        for entry in rec.ask(f"repos/{FULL}/git/trees/{tree}?recursive=1").body["tree"]:
            if entry["type"] == "blob" and not entry["path"].startswith("e2e_evidence/") and entry["path"] != "m.py":
                rec.blob(FULL, entry["sha"])
        cls.record = read(cls.store, rec.close(run_of(cls.first), SKILL))

    @classmethod
    def tearDownClass(cls):
        discard(cls.tmp)

    def replay(self) -> Replay:
        return Replay(self.record, [REPO])

    def local(self) -> LocalAnswers:
        return LocalAnswers({"vadgr": self.c.path}, self.gh)

    def both(self, *args):
        return self.replay().git("vadgr", *args), self.local().git("vadgr", *args)

    def assertSameRun(self, *args):
        mine, git = self.both(*args)
        # One version of git prints a committer in UTC as +00:00, another as Z, which GitHub gives.
        out = git.out.replace("+00:00\0", "Z\0").replace("+00:00\n", "Z\n") if args[0] == "log" else git.out
        self.assertEqual((mine.code, mine.out), (git.code, out), args)


class TranslationTests(World):
    def test_the_first_parent_log_with_a_merge(self):
        self.assertSameRun("log", "--first-parent", "--reverse", "--format=%H%x00%cI%x00%P", "refs/heads/main")
        line = Line(REPO, self.replay())
        self.assertEqual(line.commits, [self.first, self.second, self.merge, self.third])
        self.assertEqual(line.commits, Line(REPO, self.local()).commits)

    def test_a_prefix_that_is_unique_or_absent(self):
        for prefix in (self.first[:7], self.second[:12], self.third, "1234567"):
            with self.subTest(prefix=prefix):
                if prefix == "1234567" and any(s.startswith(prefix) for s in (self.first, self.second, self.side, self.merge, self.third)):
                    continue
                self.assertSameRun("rev-parse", "--verify", "--quiet", f"{prefix}^{{commit}}")

    def test_a_prefix_two_commits_share_is_gits_no(self):
        store = self.tmp / "shared"
        twin = [self.first[:7] + "0" * 33, self.first[:7] + "1" * 33]
        rows = [{"sha": s, "parents": [], "commit": {"message": "m", "committer": {"date": "2026-12-06T00:00:00Z"},
                                                      "tree": {"sha": EMPTY_TREE}}} for s in twin]

        def get(path, accept, most):
            if path == f"repos/{FULL}/commits?sha={twin[0]}&per_page=100&page=1":
                return Answer(200, rows, "")
            return Answer(200, {"ref": "x", "object": {"type": "commit", "sha": twin[0]}}, "")

        rec = Recorder(store, get)
        rec.ask(f"repos/{FULL}/git/ref/heads/main")
        rec.listed(f"repos/{FULL}/commits?sha={twin[0]}&")
        replay = Replay(read(store, rec.close(run_of(twin[0]), SKILL)), [REPO])
        # git answers exit 1 for an id that names two commits, and the host's reading counts no revert.
        self.assertEqual(replay.git("vadgr", "rev-parse", "--verify", "--quiet", f"{self.first[:7]}^{{commit}}").code, 1)
        self.assertEqual(replay.git("vadgr", "rev-parse", "--verify", "--quiet", f"{twin[1][:8]}^{{commit}}").out,
                         twin[1] + "\n")

    def test_ancestry_yes_and_no_and_of_an_unknown_commit(self):
        for a, b in ((self.first, self.third), (self.side, self.third), (self.third, self.first),
                     (self.second, self.side), (self.merge, self.merge)):
            with self.subTest(a=a, b=b):
                self.assertSameRun("merge-base", "--is-ancestor", a, b)
        with self.assertRaises(NotFetched):
            self.replay().git("vadgr", "merge-base", "--is-ancestor", OTHER_ID, self.third)

    def test_the_diff_with_a_rename_a_mode_a_link_a_submodule_and_the_empty_tree(self):
        for old, new in ((self.first, self.second), (self.second, self.third), (self.second, self.merge),
                         (EMPTY_TREE, self.first), (EMPTY_TREE, self.third), (self.third, self.first)):
            with self.subTest(old=old, new=new):
                self.assertSameRun("diff", "--name-only", "-z", "--no-renames", old, new)
        files = Line(REPO, self.replay()).files(self.first, self.second)
        self.assertIn("a.txt", files)
        self.assertIn("b.txt", files)
        self.assertIn("sub", Line(REPO, self.replay()).files(self.second, self.third))

    def test_the_parents_of_a_commit(self):
        for sha in (self.first, self.merge, self.third):
            with self.subTest(sha=sha):
                self.assertSameRun("rev-list", "--parents", "-n", "1", sha)

    def test_a_span_and_a_single_commit_as_sets(self):
        for span in (f"{self.second}..{self.merge}", f"{self.first}..{self.third}", self.merge, self.first,
                     f"{self.third}..{self.first}"):
            with self.subTest(span=span):
                mine, git = self.both("rev-list", span)
                self.assertEqual((mine.code, set(mine.out.split())), (git.code, set(git.out.split())))
                self.assertTrue(mine.out == "" or mine.out.endswith("\n"))

    def test_a_date_and_a_message(self):
        for sha in (self.first, self.second, self.third):
            with self.subTest(sha=sha):
                self.assertSameRun("log", "-1", "--format=%cI", sha)
                mine, git = self.both("log", "-1", "--format=%B", sha)
                self.assertEqual((mine.code, mine.out.rstrip("\n")), (git.code, git.out.rstrip("\n")))
                self.assertTrue(mine.out.endswith("\n"))

    def test_the_tags_with_an_annotated_one(self):
        self.assertEqual(Line(REPO, self.replay()).versions(), Line(REPO, self.local()).versions())
        self.assertEqual(Line(REPO, self.replay()).tag("v0.2.0"), self.merge)
        out = self.replay().git("vadgr", "for-each-ref", TAGS, "refs/tags/").out
        self.assertIn(f"refs/tags/x-1\0{self.first}\0", out)

    def test_ls_tree_present_and_absent(self):
        for path in ("src/a.rs", "tool.sh", "src", "absent.txt", "sub"):
            with self.subTest(path=path):
                self.assertSameRun("ls-tree", "--name-only", "refs/heads/main", "--", path)

    def test_any_other_question_fails_the_reading(self):
        replay = self.replay()
        for args in (("log", "--oneline"), ("rev-list", "--all"), ("show", self.first), ("status",),
                     ("diff", "--name-only", self.first, self.second), ("log", "-1", "--format=%an", self.first),
                     ("for-each-ref", TAGS, "refs/heads/"), ("for-each-ref", "--format=%(refname)", "refs/tags/"),
                     ("ls-tree", "-r", "refs/heads/main"), ("rev-list", "--parents", "-n", "2", self.first),
                     ("log", "--first-parent", "--reverse", "--format=%H%x00%cI%x00%P", "HEAD~1"),
                     ("rev-parse", "--verify", "--quiet", "abc^{commit}"), ("rev-parse", "--verify", self.first),
                     ("merge-base", self.first, self.second), ("rev-list", "main"),
                     ("log", "-1", "--format=%cI", "refs/heads/side")):
            with self.subTest(args=args), self.assertRaises(ValueError) as caught:
                replay.git("vadgr", *args)
            self.assertNotIsInstance(caught.exception, NotFetched)
        with self.assertRaises(ValueError):
            replay.git("other", "rev-list", self.first)

    def test_a_shape_with_one_argument_more_or_less_fails_the_reading(self):
        replay = self.replay()
        log = ("log", "--first-parent", "--reverse", "--format=%H%x00%cI%x00%P")
        for args in (("merge-base", "--is-ancestor", self.first, self.second, self.third),
                     ("merge-base", "--is-ancestor", self.first),
                     ("diff", "--name-only", "-z", "--no-renames", self.first, self.second, self.third),
                     ("diff", "--name-only", "-z", "--no-renames", self.first),
                     ("rev-list", "--parents", "-n", "1", self.first, self.second), ("rev-list", "--parents", "-n", "1"),
                     ("log", "-1", "--format=%cI", self.first, self.second), ("log", "-1", "--format=%B"),
                     ("rev-parse", "--verify", "--quiet", f"{self.first[:7]}^{{commit}}", "x"),
                     (*log, "refs/heads/main", "x"), log,
                     ("ls-tree", "--name-only", "refs/heads/main", "--"),
                     ("ls-tree", "--name-only", "refs/heads/main", "--", "a", "b"),
                     ("for-each-ref", TAGS, "refs/tags/", "x"), ("rev-list", self.first, self.second)):
            with self.subTest(args=args), self.assertRaises(ValueError) as caught:
                replay.git("vadgr", *args)
            self.assertNotIsInstance(caught.exception, NotFetched)

    def test_a_get_is_the_recorded_answer_and_any_other_is_not_fetched(self):
        answer = self.replay().get(f"repos/{FULL}/git/ref/heads/main")
        self.assertEqual((answer.status, answer.body["object"]["sha"]), (200, self.third))
        with self.assertRaises(NotFetched):
            self.replay().get(f"repos/{FULL}/commits/{self.third}/pulls")


class ReleaseTranslationTests(World):
    def test_a_published_release_is_a_200_and_a_draft_or_a_missing_tag_a_404(self):
        replay = self.replay()
        found = replay.get(f"repos/{FULL}/releases/tags/v0.1.0")
        self.assertEqual((found.status, found.body["published_at"]), (200, "2026-12-06T02:00:00Z"))
        self.assertEqual(replay.get(f"repos/{FULL}/releases/tags/v0.3.0").status, 200)
        for tag in ("v0.2.0", "v9.9.9"):
            with self.subTest(tag=tag):
                self.assertEqual(replay.get(f"repos/{FULL}/releases/tags/{tag}").status, 404)
        self.assertEqual(found.body, self.gh.get(f"repos/{FULL}/releases/tags/v0.1.0").body)
        with self.assertRaises(NotFetched):
            replay.get("repos/ORG/other/releases/tags/v0.1.0")

    def test_a_release_list_still_full_at_page_20_fails(self):
        store = self.tmp / "full"
        page = [{"tag_name": f"v1.0.{n}", "draft": False} for n in range(100)]

        def get(path, accept, most):
            return Answer(200, page, "")

        rec = Recorder(store, get)
        for n in range(1, 21):
            rec.ask(f"repos/{FULL}/releases?per_page=100&page={n}")
        replay = Replay(read(store, rec.close(run_of(self.first), SKILL)), [REPO])
        with self.assertRaises(ValueError) as caught:
            replay.get(f"repos/{FULL}/releases/tags/v1.0.0")
        self.assertNotIsInstance(caught.exception, NotFetched)


class ManifestTests(World):
    def ls_tree(self, commit: str) -> dict:
        out = self.c.run("ls-tree", "-r", "-z", commit)
        found = {}
        for row in filter(None, out.split("\0")):
            meta, _, path = row.partition("\t")
            mode, kind, sha = meta.split()
            found[path] = (mode, kind, sha)
        return found

    def test_the_manifest_is_the_files_of_the_commit_with_modes_and_blob_ids(self):
        got = manifest(self.record, FULL, self.second)
        tree = self.ls_tree(self.second)
        self.assertEqual({p: (f.mode, f.blob) for p, f in got.items()}, {p: (m, s) for p, (m, _, s) in tree.items()})
        for path, (mode, kind, sha) in tree.items():
            with self.subTest(path=path):
                read_it = kind == "blob" and not path.startswith("e2e_evidence/") and path != "m.py"
                expected = subprocess.run(["git", "-C", str(self.c.path), "cat-file", "blob", sha], capture_output=True,
                                          check=True).stdout if read_it else None
                self.assertEqual(got[path].data, expected)
        self.assertIsInstance(got["b.txt"], File)
        self.assertIs(File, closure.File)

    def test_an_evidence_file_and_a_submodule_have_no_data(self):
        got = manifest(self.record, FULL, self.second)
        self.assertIsNone(got["e2e_evidence/vadgr-0.1.0/run.log"].data)
        self.assertEqual(got["e2e_evidence/vadgr-0.1.0/run.log"].blob, cells.blob(b"ok\r\n"))
        self.assertEqual((got["sub"].mode, got["sub"].data, got["sub"].blob), ("160000", None, OTHER_ID))
        self.assertEqual(got["link"].data, b"src/a.rs")

    def test_rows_give_the_qualified_hash_git_gives(self):
        for commit in (self.second, self.third, self.merge):
            with self.subTest(commit=commit):
                self.assertEqual(cells.qualified(rows(self.record, FULL, commit)), heads.qualified(self.c.path, commit))
        self.assertEqual(rows(self.record, FULL, self.second),
                         [r for r in self.c.run("ls-tree", "-r", "-z", self.second).split("\0") if r])

    def test_the_evidence_rule_reads_the_blob_ids_of_the_folder(self):
        got = manifest(self.record, FULL, self.second)
        committed = {f.blob for p, f in got.items() if p.startswith("e2e_evidence/vadgr-0.1.0/")}
        self.assertEqual(committed, set(heads.blobs(self.c.path, self.second, "e2e_evidence/vadgr-0.1.0/").values()))

    def test_a_closure_that_reads_a_file_with_no_data_fails_the_reading(self):
        files = manifest(self.record, FULL, self.second)
        self.assertIsNone(files["m.py"].data)
        with self.assertRaises(NotFetched):
            closure.closure(files, {"m.py": closure.ROOT}, {}, "3.12", Allow())

    def test_a_commit_the_record_does_not_hold_is_not_fetched(self):
        with self.assertRaises(NotFetched):
            manifest(self.record, FULL, OTHER_ID)
        with self.assertRaises(NotFetched):
            rows(self.record, "ORG/other", self.second)

    def test_a_tree_github_marks_truncated_fails_the_reading(self):
        store = self.tmp / "truncated"
        gh = GitHubFromGit({FULL: (self.c.path, "main")})
        rec = Recorder(store, gh)
        tree = rec.ask(f"repos/{FULL}/git/commits/{self.first}").body["tree"]["sha"]
        gh.truncated.add(tree)
        rec.ask(f"repos/{FULL}/git/trees/{tree}?recursive=1")
        record = read(store, rec.close(run_of(self.first), SKILL))
        with self.assertRaises(ValueError) as caught:
            manifest(record, FULL, self.first)
        self.assertNotIsInstance(caught.exception, NotFetched)


class ListingTests(World):
    def body(self, *entries) -> dict:
        return {"sha": OTHER_ID, "truncated": False, "tree": list(entries)}

    def test_each_blob_has_its_size_and_a_tree_or_a_submodule_none(self):
        tree = self.record.answer(f"repos/{FULL}/git/commits/{self.second}").body["tree"]["sha"]
        got = listing(self.record.answer(f"repos/{FULL}/git/trees/{tree}?recursive=1").body, "the tree")
        by_path = {e[0]: e for e in got}
        self.assertEqual(by_path["b.txt"], ("b.txt", "100644", "blob", cells.blob(b"a\n"), 2))
        self.assertEqual(by_path["src"][2:], ("tree", by_path["src"][3], None))
        self.assertEqual(by_path["sub"], ("sub", "160000", "commit", OTHER_ID, None))
        self.assertEqual(by_path["link"][4], len(b"src/a.rs"))
        self.assertEqual(listing(self.body({"path": "e", "mode": "100644", "type": "blob", "sha": OTHER_ID, "size": 0}),
                                 "x"), [("e", "100644", "blob", OTHER_ID, 0)])
        self.assertEqual(listing(self.body({"path": "d", "mode": "040000", "type": "tree", "sha": OTHER_ID, "size": 9}),
                                 "x"), [("d", "040000", "tree", OTHER_ID, None)])

    def test_a_blob_entry_without_a_whole_size_of_0_or_more_fails_the_reading(self):
        entry = {"path": "a", "mode": "100644", "type": "blob", "sha": OTHER_ID}
        for size in (None, "12", True, False, -1, 1.0, [1]):
            with self.subTest(size=size), self.assertRaises(ValueError) as caught:
                listing(self.body(entry if size is None else {**entry, "size": size}), "x")
            self.assertNotIsInstance(caught.exception, NotFetched)


if __name__ == "__main__":
    unittest.main()
