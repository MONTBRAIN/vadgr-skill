import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_github import BOT, DOCS, SETTINGS, SKILL, STORE
from tests.support import FakeClock, RemoteCase, git

from commands import clones as C
from commands.probes import Call
from commands.protections import Answer

PRODUCT = "ORG/vadgr"


class HubCase(RemoteCase):
    """A folder of bare repositories that stands in for GitHub."""

    def setUp(self):
        super().setUp()
        self.hub = self.tmp / "hub"
        for repo in (PRODUCT, "ORG/vadgr-mobile", DOCS, SKILL, STORE):
            self.bare(repo, commit=repo != STORE)
        self.forks: dict[str, str] = {}
        self.fork_calls: list[list[str]] = []
        self.delay = 0
        self.clock = FakeClock()
        self.home = self.tmp / "home"

    def bare(self, repo: str, commit: bool = True) -> Path:
        path = self.hub / f"{repo}.git"
        path.mkdir(parents=True)
        git(path, "init", "-q", "--bare", "-b", "main")
        if commit:
            work = self.tmp / ("seed-" + repo.replace("/", "-"))
            git(self.tmp, "init", "-q", "-b", "main", str(work))
            git(work, "config", "user.name", "seed")
            git(work, "config", "user.email", "seed@vadgr.invalid")
            (work / "README").write_text(repo, encoding="utf-8")
            if repo == SKILL:       # the skill's code is the whole repository
                for name in ("supervisor/process.py", "revival/launcher.py"):
                    (work / name).parent.mkdir()
                    (work / name).write_text(repo, encoding="utf-8")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "seed")
            git(work, "push", "-q", path.as_uri(), "main")
        return path

    def run_tool(self, args, timeout_s):
        if args[:3] == ["gh", "repo", "fork"]:
            self.fork_calls.append(args)
            repo = args[3]
            name = f"{BOT}/{repo.rpartition('/')[2]}"
            target = self.hub / f"{name}.git"
            target.parent.mkdir(exist_ok=True)
            git(self.tmp, "clone", "-q", "--bare", str(self.hub / f"{repo}.git"), str(target))
            self.forks[name] = repo
            return Call(0, "", "")
        raise AssertionError(args)

    def get(self, path):
        repo = path.removeprefix("repos/")
        if repo in self.forks:
            if self.delay:
                self.delay -= 1
                return Answer(404, {}, {})
            return Answer(200, {"fork": True, "parent": {"full_name": self.forks[repo]}}, {})
        return Answer(404, {}, {})

    def work(self, **kwargs) -> C.Work:
        values = dict(home=self.home, host_id="vadgr-win-01", machine_account=BOT, settings=SETTINGS,
                      base_url=self.hub.as_uri(), api=self, run=self.run_tool, sleep=self.clock.sleep)
        values.update(kwargs)
        return C.Work(**values)

    def url(self, repo: str) -> str:
        return f"{self.hub.as_uri()}/{repo}.git"


class ForkTests(HubCase):
    def test_a_missing_fork_is_made_once(self):
        work = self.work()
        self.assertIsNone(C.ensure_fork(work, PRODUCT))
        self.assertIsNone(C.ensure_fork(work, PRODUCT))
        self.assertEqual(len(self.fork_calls), 1)
        self.assertIn("--default-branch-only", self.fork_calls[0])

    def test_it_waits_for_a_fork_that_is_not_ready(self):
        self.delay = 3
        self.assertIsNone(C.ensure_fork(self.work(), PRODUCT))
        self.assertGreater(self.clock.now, 0)

    def test_a_fork_that_never_appears_is_a_reason(self):
        self.delay = 10 ** 6
        self.assertIn(PRODUCT, C.ensure_fork(self.work(), PRODUCT))
        self.assertLess(self.clock.now, 600)

    def test_a_repository_that_is_no_fork_of_the_product_is_refused(self):
        self.forks[f"{BOT}/vadgr"] = "STRANGER/vadgr"
        self.assertIn("not a fork", C.ensure_fork(self.work(), PRODUCT))
        self.assertEqual(self.fork_calls, [])

    def test_an_unreadable_answer_makes_no_fork(self):
        for status in (403, 500, None):
            work = self.work(api=type("A", (), {"get": lambda s, p, st=status: Answer(st, {}, {})})())
            self.assertTrue(C.ensure_fork(work, PRODUCT), status)
        self.assertEqual(self.fork_calls, [])

    def test_a_refused_fork_is_a_reason(self):
        work = self.work(run=lambda a, t: Call(1, "", "forking is off"))
        self.assertIn("forking is off", C.ensure_fork(work, PRODUCT))


class CloneTests(HubCase):
    def setUp(self):
        super().setUp()
        C.ensure_fork(self.work(), PRODUCT)
        self.path = self.home / "repos" / "vadgr"
        self.origin, self.upstream = self.url(f"{BOT}/vadgr"), self.url(PRODUCT)

    def ensure(self):
        return C.ensure_clone(self.path, self.origin, self.upstream)

    def test_a_fresh_clone_has_both_remotes(self):
        self.assertIsNone(self.ensure())
        self.assertEqual(git(self.path, "remote", "get-url", "origin").stdout.strip(), self.origin)
        self.assertEqual(git(self.path, "remote", "get-url", "upstream").stdout.strip(), self.upstream)
        self.assertTrue((self.path / "README").exists())

    def test_a_clone_holds_the_default_branch_alone(self):
        """One unmerged branch can hold more than a hundred times what the default branch does."""
        seed = self.tmp / "side"
        git(self.tmp, "clone", "-q", self.origin, str(seed))
        git(seed, "checkout", "-q", "-b", "big")
        (seed / "big.bin").write_text("big", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "-c", "user.name=s", "-c", "user.email=s@vadgr.invalid", "commit", "-q", "-m", "big")
        git(seed, "push", "-q", "origin", "big")
        big = git(seed, "rev-parse", "HEAD").stdout.strip()
        self.assertIsNone(self.ensure())
        self.assertEqual(git(self.path, "for-each-ref", "--format=%(refname)", "refs/remotes").stdout.split(),
                         ["refs/remotes/origin/HEAD", "refs/remotes/origin/main"])
        self.assertNotEqual(git(self.path, "cat-file", "-e", big, check=False).returncode, 0)

    def test_every_clone_is_forced_to_disk(self):
        self.ensure()
        self.assertEqual(git(self.path, "config", "--local", "core.fsync").stdout.strip(), "all")
        self.assertEqual(git(self.path, "config", "--local", "core.fsyncMethod").stdout.strip(), "fsync")

    def test_a_second_run_restores_the_settings_and_touches_no_work(self):
        self.ensure()
        git(self.path, "config", "--unset", "core.fsync")
        (self.path / "work.txt").write_text("unsaved", encoding="utf-8")
        head = git(self.path, "rev-parse", "HEAD").stdout
        self.assertIsNone(self.ensure())
        self.assertEqual(git(self.path, "config", "core.fsync").stdout.strip(), "all")
        self.assertEqual((self.path / "work.txt").read_text(encoding="utf-8"), "unsaved")
        self.assertEqual(git(self.path, "rev-parse", "HEAD").stdout, head)

    def test_a_wrong_remote_is_refused_and_left_alone(self):
        self.ensure()
        for remote in ("origin", "upstream"):
            good = git(self.path, "remote", "get-url", remote).stdout.strip()
            git(self.path, "remote", "set-url", remote, self.url(STORE))
            self.assertIn(remote, self.ensure())
            self.assertEqual(git(self.path, "remote", "get-url", remote).stdout.strip(), self.url(STORE))
            git(self.path, "remote", "set-url", remote, good)
        git(self.path, "remote", "remove", "upstream")
        self.assertIn("upstream", self.ensure())

    def test_a_folder_that_is_no_repository_is_refused_and_left_alone(self):
        self.path.mkdir(parents=True)
        (self.path / "mine.txt").write_text("the owner's", encoding="utf-8")
        self.assertIn("not a repository", self.ensure())
        self.assertEqual([p.name for p in self.path.iterdir()], ["mine.txt"])

    def test_a_folder_inside_another_repository_is_not_taken_for_one(self):
        self.home.mkdir(parents=True, exist_ok=True)
        git(self.home, "init", "-q")
        git(self.home, "remote", "add", "origin", self.origin)
        git(self.home, "remote", "add", "upstream", self.upstream)
        self.path.mkdir(parents=True)
        self.assertIn("not a repository", self.ensure())

    def test_a_half_clone_is_never_seen_under_the_final_name(self):
        real = C.gitcmd.run
        seen = []

        def cut(cwd, *args, **kwargs):
            if args[0] == "clone":
                real(cwd, *args, **kwargs)
                seen.append(self.path.exists())
                raise C.gitcmd.GitTimeout(args, None, "the power went")
            return real(cwd, *args, **kwargs)

        C.gitcmd.run = cut
        try:
            self.assertTrue(self.ensure())
        finally:
            C.gitcmd.run = real
        self.assertEqual(seen, [False])
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.ensure())
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["vadgr"])

    def test_an_origin_written_another_way_is_that_origin(self):
        self.assertIsNone(self.ensure())
        for other in (self.origin + "/", self.origin.removesuffix(".git")):
            git(self.path, "remote", "set-url", "origin", other)
            self.assertIsNone(self.ensure(), other)

    def test_a_clone_that_pushes_elsewhere_is_another_clone_and_the_reason_names_its_origin(self):
        self.assertIsNone(self.ensure())
        git(self.path, "remote", "set-url", "--push", "origin", self.url("ORG/absent"))
        got = self.ensure()
        self.assertIn(self.origin, got or "")
        git(self.path, "config", "--unset", "remote.origin.pushurl")
        git(self.path, "config", f"url.{self.url('ORG/absent')}.pushInsteadOf", self.origin)
        self.assertTrue(self.ensure())

    def test_an_unreachable_origin_is_a_reason_and_leaves_nothing(self):
        self.assertTrue(C.ensure_clone(self.path, self.url("ORG/absent"), self.upstream))
        self.assertFalse(self.path.exists())

    def test_a_file_too_deep_for_windows_is_cloned_and_removed(self):
        deep = "/".join(["d" * 60] * 5) + "/last.txt"
        seed = self.tmp / f"seed-{DOCS.replace('/', '-')}"
        blob = git(seed, "hash-object", "-w", "README").stdout.strip()
        git(seed, "update-index", "--add", "--cacheinfo", f"100644,{blob},{deep}")
        git(seed, "commit", "-q", "-m", "deep")
        git(seed, "push", "-q", str(self.hub / f"{DOCS}.git"), "HEAD:main")
        path = self.home / "repos" / "deep"
        self.assertIsNone(C.ensure_clone(path, self.url(DOCS), None))
        self.assertEqual(git(path, "status", "--porcelain").stdout, "")
        C.remove_tree(path)
        self.assertFalse(path.exists())

    def test_a_clone_without_an_upstream(self):
        path = self.home / "repos" / "docs"
        self.assertIsNone(C.ensure_clone(path, self.url(DOCS), None))
        self.assertEqual(git(path, "remote").stdout.split(), ["origin"])
        self.assertIsNone(C.ensure_clone(path, self.url(DOCS), None))

    def test_no_credential_is_stored_in_a_remote(self):
        self.ensure()
        self.assertNotIn("@", git(self.path, "remote", "get-url", "origin").stdout)


class StoreTests(HubCase):
    def refs(self) -> str:
        return git(self.hub / f"{STORE}.git", "for-each-ref").stdout

    def test_the_store_probe_leaves_nothing(self):
        self.assertIsNone(C.probe_store(self.work()))
        self.assertEqual(self.refs(), "")

    def test_it_touches_no_other_ref(self):
        git(self.hub / f"{STORE}.git", "fetch", "-q", str(self.hub / f"{DOCS}.git"), "main:refs/vadgr/wip/kept")
        before = self.refs()
        self.assertIsNone(C.probe_store(self.work()))
        self.assertEqual(self.refs(), before)

    def hook(self, text: str, name: str = "update"):
        path = self.hub / f"{STORE}.git" / "hooks" / name
        path.write_text("#!/bin/sh" + chr(10) + text + chr(10), encoding="utf-8", newline=chr(10))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def test_a_refused_push_is_a_reason(self):
        self.hook("exit 1")
        self.assertIn("cannot be written", C.probe_store(self.work()))

    def test_a_push_that_says_it_worked_and_did_not_is_a_reason(self):
        self.hook("git update-ref -d refs/vadgr/wip/probe-vadgr-win-01", "post-receive")
        self.assertIn("cannot be written", C.probe_store(self.work()))

    def test_a_refused_delete_is_a_reason(self):
        zero = "0" * 40
        self.hook(f'[ "$3" = {zero} ] && exit 1; exit 0')
        self.assertIn("cannot be deleted", C.probe_store(self.work()))

    def test_an_absent_store_is_a_reason(self):
        work = self.work(settings=dict(SETTINGS, store="ORG/absent"))
        self.assertTrue(C.probe_store(work))


class ThrowawayTests(unittest.TestCase):
    def test_a_throwaway_that_cannot_be_made_leaves_no_folder(self):
        # A heartbeat makes one on each tick, so a git that fails would leave a folder each time.
        root = Path(tempfile.mkdtemp(prefix="vadgr-test-"))
        self.addCleanup(C.discard, root)

        def broken(path, *args, **kw):
            raise C.gitcmd.GitError(args, None, "init failed")

        with mock.patch.object(tempfile, "tempdir", str(root)), mock.patch.object(C.gitcmd, "run", broken):
            with self.assertRaises(C.gitcmd.GitError):
                C.throwaway("h1")
        self.assertEqual(list(root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
