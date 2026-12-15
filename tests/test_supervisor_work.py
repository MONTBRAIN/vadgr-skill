import contextlib
import io
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.support import git
from tests.test_effects_run import HOST, REPO, SETTINGS, TokenCase
from tests.test_supervisor_cycle import CycleCase

from commands.probes import Call
from supervisor import scan, snapshot, stuck, ticks, work, worktrees
from supervisor.cycle import SAME
from supervisor.process import Clone, Config, write_config
from supervisor.recovery import FLAG
from supervisor.snapshot import Snapshots, Worktree
from supervisor.state import State
from supervisor.worktrees import Registry
from verify.records import Item

TOKEN = "a" * 32


class RegistryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from tests.support import discard
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-work-"))
        self.addCleanup(discard, self.home)
        self.r = Registry(self.home)

    def tree(self, n=1, **kw):
        values = dict(path=self.home / "worktrees" / f"w{n}", repo="vadgr", item=f"item-{n}", branch=f"{HOST}/b{n}", epoch=n)
        return Worktree(**{**values, **kw})

    def test_added_read_and_removed(self):
        self.assertEqual(self.r.read(), [])
        self.r.add(self.tree(1))
        self.r.add(self.tree(2))
        self.r.add(self.tree(1))
        self.assertEqual(self.r.read(), [self.tree(2), self.tree(1)])
        self.r.remove(self.tree(2).key)
        self.assertEqual(Registry(self.home).read(), [self.tree(1)])

    def test_one_that_cannot_be_read_is_an_error_and_never_empty(self):
        for text in ("{", "[]", '{"schema": 2, "worktrees": []}', '{"schema": 1, "worktrees": [5]}',
                     '{"schema": 1, "worktrees": [{"path": "x"}]}'):
            State(self.home).write_text("worktrees", text)
            with self.assertRaises(ValueError):
                self.r.read()

    def test_a_path_stays_under_the_worktrees(self):
        for path in (self.home / "x", self.home / "worktrees" / ".." / "y", self.home / "worktrees"):
            with self.assertRaises(ValueError):
                self.r.add(self.tree(path=path))


class ScanTests(TokenCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "product"
        git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        for a in (("config", "user.name", "w"), ("config", "user.email", "w@vadgr.invalid"), ("config", "commit.gpgsign", "false")):
            git(self.repo, *a)
        self.one = self.commit("a.txt", "fine")
        self.scan = scan.Scanner(self.home)

    def commit(self, name, text) -> str:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        git(self.repo, "add", "-A", "-f")
        git(self.repo, "commit", "-q", "-m", name)
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def look(self, name, text):
        before, self.one = self.one, self.commit(name, text)
        git(self.repo, "update-ref", "refs/remotes/origin/main", before)
        return self.scan(self.repo, before, self.one)

    def test_nothing_secret(self):
        self.assertIsNone(self.look("b.txt", "a normal file\n" * 1000))
        self.assertIsNone(self.look("c.bin", bytes(range(256)) * 1000))

    def test_the_shapes_of_credentials(self):
        for n, text in enumerate(("ghp_" + "A1" * 18, "github_pat_" + "A1" * 30, "sk-ant-" + "a1" * 20, "AIza" + "b" * 35,
                                  "tskey-auth-" + "k1" * 12, "-----BEGIN RSA " + "PRIVATE KEY-----", "AKIA" + "ABCD" * 4,
                                  "x\0" * 10 + "ghp_" + "A1" * 18)):
            why = self.look(f"f{n}.txt", f"key = {text}\n")
            self.assertIn(f"f{n}.txt", why or "", text)
            self.assertNotIn(text[-12:], why)               # the reason never holds the value

    def test_this_hosts_own_values(self):
        folder = self.home / "credentials"
        folder.mkdir()
        (folder / "some.key").write_text("a-Plain-Looking-Value-42\n")
        self.assertIsNotNone(self.look("x.txt", "before a-Plain-Looking-Value-42 after"))
        self.assertIsNone(self.look("y.txt", "nothing like it"))

    def test_the_token_of_the_environment(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "token-of-no-known-shape-7"}):
            self.assertIsNotNone(scan.Scanner(self.home)(self.repo, self.one, self.commit("z.txt", "token-of-no-known-shape-7")))

    def test_a_short_value_is_no_needle(self):
        (self.home / "credentials").mkdir()
        (self.home / "credentials" / "pin").write_text("1234")
        self.assertIsNone(self.look("x.txt", "in 1234 cases"))

    def test_a_file_whose_name_says_it(self):
        for name in (".env", "sub/.env", "id_rsa", "x/server.pem", ".env.local"):
            self.assertIsNotNone(self.look(name, "nothing"), name)
        for name in (".env.example", "environment.py"):
            self.one = git(self.repo, "rev-parse", "HEAD").stdout.strip()
            self.assertIsNone(self.look(name, "nothing"), name)

    def test_only_what_the_snapshot_adds(self):
        self.commit("old.txt", "ghp_" + "A1" * 18)
        self.one = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.assertIsNone(self.look("new.txt", "fine"))
        (self.repo / "old.txt").unlink()
        self.assertIsNone(self.look("more.txt", "fine"))        # a removal takes one away

    def test_a_file_that_git_cannot_give_is_an_error_and_not_clean(self):
        before, after = self.one, self.commit("b.txt", "something")
        blob = git(self.repo, "rev-parse", f"{after}:b.txt").stdout.strip()
        path = self.repo / ".git" / "objects" / blob[:2] / blob[2:]
        path.chmod(0o644)
        path.unlink()
        with self.assertRaises(ValueError):
            self.scan(self.repo, before, after)

    def test_what_cannot_be_read_is_an_error(self):
        with self.assertRaises(Exception):
            self.scan(self.repo, self.one, "a" * 40)

    def test_a_commit_that_no_remote_has_is_read_too(self):
        bad = self.commit("bad.txt", "ghp_" + "A1" * 18)
        self.assertIn("bad.txt", self.scan(self.repo, bad, bad) or "")
        later = self.commit("bad.txt", "gone")                        # and one that a later commit took away
        self.assertIn("bad.txt", self.scan(self.repo, later, later) or "")

    def test_a_commit_that_a_remote_has_is_not_read_again(self):
        bad = self.commit("bad.txt", "ghp_" + "A1" * 18)
        after = self.commit("fine.txt", "fine")
        for ref in ("refs/remotes/origin/main", "refs/vadgr-work/base"):
            git(self.repo, "update-ref", ref, bad)
            self.assertIsNone(self.scan(self.repo, after, after), ref)
            git(self.repo, "update-ref", "-d", ref)
            self.assertIsNotNone(self.scan(self.repo, after, after))

    def test_the_first_commit_of_all_is_read(self):
        repo = self.tmp / "fresh"
        git(self.tmp, "init", "-q", "-b", "main", str(repo))
        (repo / "bad.txt").write_text("ghp_" + "A1" * 18)
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=x", "-c", "user.email=x@x.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x")
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertIn("bad.txt", self.scan(repo, head, head) or "")


class WorkCase(TokenCase):
    """A product with an upstream, the machine account's fork, and this host's clone."""

    def setUp(self):
        super().setUp()
        (self.home / "enabled").write_text("{}")
        seed = self.tmp / "seed"
        git(self.tmp, "init", "-q", "-b", "main", str(seed))
        for a in (("config", "user.name", "s"), ("config", "user.email", "s@vadgr.invalid"), ("config", "commit.gpgsign", "false"),
                  ("config", "core.autocrlf", "false")):
            git(seed, *a)
        (seed / "code.txt").write_text("one\n", newline="\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        self.upstream, self.fork, self.storage = (self.tmp / f"{n}.git" for n in ("upstream", "fork", "storage"))
        for bare in (self.upstream, self.fork, self.storage):
            git(self.tmp, "init", "-q", "--bare", "-b", "main", str(bare))
        git(seed, "push", "-q", self.upstream.as_uri(), "main")
        self.seed = seed
        clone = self.home / "repos" / "vadgr"
        git(self.tmp, "clone", "-q", self.fork.as_uri(), str(clone))
        git(clone, "remote", "add", "upstream", self.upstream.as_uri())
        git(clone, "config", "core.autocrlf", "false")
        write_config(self.home, Config(self.remote_url, "control", [Clone("repos/vadgr", self.fork.as_uri(), self.upstream.as_uri())],
                                       "ORG/docs", self.storage.as_uri()))
        self.entry()
        self.assign(repos=(REPO, "ORG/docs"))

    def call(self, *argv, token=TOKEN):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = work.main([*argv, "--nonce", self.nonce, "--token", token, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def open(self, branch="fix", item="item-1", epoch="3", repo="vadgr", *more, **kw):
        return self.call("open", "--repo", repo, "--item", item, "--epoch", epoch, "--branch", branch, *more, **kw)

    def registered(self):
        return Registry(self.home).read()


class OneBranchTests(WorkCase):
    def test_only_the_branches_that_hosts_push_are_fetched(self):
        git(self.seed, "checkout", "-q", "-b", "big")
        git(self.seed, "commit", "-q", "--allow-empty", "-m", "big")
        big = git(self.seed, "rev-parse", "HEAD").stdout.strip()
        git(self.seed, "push", "-q", self.fork.as_uri(), "big")
        git(self.seed, "checkout", "-q", "-b", "side", "main")
        git(self.seed, "commit", "-q", "--allow-empty", "-m", "side")
        side = git(self.seed, "rev-parse", "HEAD").stdout.strip()
        git(self.seed, "push", "-q", self.fork.as_uri(), f"side:refs/heads/{HOST}/fix", "side:refs/heads/vadgr/1.14/item-2")
        code, got = self.open()
        self.assertEqual(code, 0, got)
        clone = self.home / "repos" / "vadgr"
        self.assertEqual(git(Path(got["path"]), "rev-parse", "HEAD").stdout.strip(), side)
        for name in (f"{HOST}/fix", "vadgr/1.14/item-2"):       # a worktree closes when what it has is on one of them
            self.assertEqual(git(clone, "rev-parse", f"refs/remotes/origin/{name}").stdout.strip(), side)
        self.assertNotEqual(git(clone, "cat-file", "-e", big, check=False).returncode, 0)


class PullBranchTests(WorkCase):
    """The worktree command names the branch that the pull request is opened from."""

    def setUp(self):
        super().setUp()
        self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")

    def plan(self):
        self.mine.append("item", Item("item-1", 3, "planned", "", "", "", 1, 14, REPO, "0.4.9").body())
        self.mine.push()

    def docs_clone(self):
        """A clone of the documents repository, which the settings name."""
        bare = self.tmp / "ORG" / "docs.git"
        bare.parent.mkdir()
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(bare))
        git(self.seed, "push", "-q", bare.as_uri(), "main")
        git(self.tmp, "clone", "-q", bare.as_uri(), str(self.home / "repos" / "docs"))
        write_config(self.home, Config(self.remote_url, "control", [
            Clone("repos/vadgr", self.fork.as_uri(), self.upstream.as_uri()), Clone("repos/docs", bare.as_uri(), None)],
            "ORG/docs", self.storage.as_uri()))

    def test_the_answer_names_the_items_iteration_branch(self):
        self.plan()
        code, got = self.open()
        self.assertEqual((code, got["branch"], got["pull_branch"]), (0, f"{HOST}/fix", "vadgr/1.14/item-1"), got)
        self.assertEqual(self.open("fix", "item-1", "3", "vadgr", "--pull", "item")[1]["pull_branch"], "vadgr/1.14/item-1")

    def test_with_no_record_it_is_null_and_the_worktree_opens(self):
        code, got = self.open()
        self.assertEqual((code, got["state"], got["pull_branch"]), (0, "open", None), got)
        self.assertEqual(len(self.registered()), 1)

    def test_a_record_that_cannot_be_read_is_refused(self):
        self.mine.append("item", {"item": "item-1", "epoch": 3, "state": "planned"})
        self.mine.push()
        code, got = self.open()
        self.assertEqual((code, got["state"]), (1, "refused"), got)
        self.assertEqual(self.registered(), [])

    def test_the_design_branch_in_the_documents(self):
        self.docs_clone()
        self.plan()
        code, got = self.open("fix", "item-1", "3", "docs", "--pull", "design")
        self.assertEqual((code, got["branch"], got["pull_branch"]), (0, f"{HOST}/fix", "vadgr/1.14/design"), got)
        self.assertEqual(self.open("ev", "item-1", "3", "docs")[1]["pull_branch"], "vadgr/1.14/item-1")

    def test_the_design_branch_with_no_record_is_null(self):
        self.docs_clone()
        code, got = self.open("fix", "item-1", "3", "docs", "--pull", "design")
        self.assertEqual((code, got["pull_branch"]), (0, None), got)

    def test_the_design_branch_is_refused_for_a_product_clone(self):
        self.docs_clone()
        self.plan()
        code, got = self.open("fix", "item-1", "3", "vadgr", "--pull", "design")
        self.assertEqual((code, got["state"]), (1, "refused"), got)
        self.assertIn("documents", got["why"])
        self.assertEqual(self.registered(), [])
        self.assertFalse((self.home / "worktrees" / "vadgr-item-1-fix").exists())

    def test_the_design_branch_is_refused_when_the_settings_do_not_read(self):
        self.docs_clone()
        self.plan()
        for text in (None, "{"):
            self.owner_writes("authority/settings.json", text, "settings")
            code, got = self.open("fix", "item-1", "3", "docs", "--pull", "design")
            self.assertEqual((code, got["state"]), (1, "refused"), got)
            self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")
        self.assertEqual(self.registered(), [])

    def test_the_base_is_still_the_upstream_head_and_not_a_pushed_iteration_branch(self):
        self.plan()
        upstream = git(self.seed, "rev-parse", "HEAD").stdout.strip()
        other = git(self.seed, "commit-tree", f"{upstream}^{{tree}}", "-p", upstream, "-m", "late").stdout.strip()
        git(self.seed, "push", "-q", self.fork.as_uri(), f"{other}:refs/heads/vadgr/1.14/item-1")
        code, got = self.open()
        self.assertEqual((code, got["pull_branch"]), (0, "vadgr/1.14/item-1"), got)
        self.assertEqual(git(Path(got["path"]), "rev-parse", "HEAD").stdout.strip(), upstream)


class OpenTests(WorkCase):
    def test_a_worktree_of_the_newest_upstream(self):
        (self.seed / "code.txt").write_text("two\n", newline="\n")
        git(self.seed, "commit", "-q", "-am", "two")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        code, got = self.open()
        self.assertEqual((code, got["state"]), (0, "open"), got)
        path = Path(got["path"])
        self.assertEqual((path / "code.txt").read_text(), "two\n")
        self.assertEqual(git(path, "branch", "--show-current").stdout.strip(), f"{HOST}/fix")
        self.assertTrue(path.resolve().is_relative_to((self.home / "worktrees").resolve()))
        (w,) = self.registered()
        self.assertEqual((w.repo, w.item, w.branch, w.epoch), ("vadgr", "item-1", f"{HOST}/fix", 3))
        self.assertEqual(git(path, "config", "user.name").stdout.strip(), HOST)

    def test_twice_is_the_same_one_with_its_work(self):
        path = Path(self.open()[1]["path"])
        (path / "new.txt").write_text("x")
        code, got = self.open()
        self.assertEqual((code, Path(got["path"])), (0, path))
        self.assertTrue((path / "new.txt").exists())
        self.assertEqual(len(self.registered()), 1)

    def test_what_is_refused(self):
        for kw in ({"epoch": "2"}, {"item": "item-9"}, {"repo": "other"}, {"branch": "../x"}, {"branch": "a b"}, {"branch": ""},
                   {"token": "f" * 32}):
            code, got = self.open(**kw)
            self.assertEqual((code, got["state"]), (1, "refused"), kw)
        self.assertEqual(self.registered(), [])
        for branch in ("../x", "a b", "a..b", "x.lock", "x.", "a/b"):
            self.assertIn("is not a name", self.open(branch=branch)[1]["why"], branch)

    def test_an_unreachable_upstream_is_a_reason(self):
        self.upstream.rename(self.tmp / "away.git")
        self.assertEqual(self.open()[0], 1)
        self.assertEqual(self.registered(), [])

    def test_close(self):
        path = Path(self.open()[1]["path"])
        key = self.registered()[0].key
        (path / "new.txt").write_text("x")
        self.assertIn("uncommitted", self.call("close", "--key", key)[1]["why"])
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "x")
        self.assertIn("pushed", self.call("close", "--key", key)[1]["why"])
        git(path, "push", "-q", "origin", "HEAD")
        code, got = self.call("close", "--key", key)
        self.assertEqual((code, path.exists(), self.registered()), (0, False, []), got)
        self.assertEqual(self.call("close", "--key", key)[0], 1)

    def test_one_with_no_work_closes_where_the_fork_is_behind_the_upstream(self):
        git(self.seed, "commit", "-q", "--allow-empty", "-m", "the upstream moves")
        git(self.seed, "push", "-q", self.upstream.as_uri(), "main")
        self.open()
        (w,) = self.registered()
        self.assertIsNone(snapshot.take(w, HOST))
        code, got = self.call("close", "--key", w.key)
        self.assertEqual((code, got["state"]), (0, "closed"), got)

    def test_what_was_pushed_to_an_address_is_pushed(self):
        """The runner pushes so, and git notes nothing of it in the clone."""
        path = Path(self.open()[1]["path"])
        (path / "new.txt").write_text("x")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "x")
        git(path, "push", "-q", self.fork.as_uri(), "HEAD:refs/heads/vadgr/1.14/item-1")
        code, got = self.call("close", "--key", self.registered()[0].key)
        self.assertEqual((code, got["state"]), (0, "closed"), got)


class ResumeTests(WorkCase):
    def setUp(self):
        super().setUp()
        self.path = Path(self.open()[1]["path"])
        self.key = self.registered()[0].key
        self.snaps = Snapshots(self.home, self.mine, self.storage.as_uri(), HOST, scan=lambda *a: None, holds=lambda e: True,
                               interval_s=1)

    def snapshot(self):
        got = self.snaps.run(self.registered()[0])
        self.assertEqual(got.kind, "stored", got)

    def cut(self):
        """As after a power cut: the flag lists it, and what is on disk is torn."""
        State(self.home).write(FLAG, {"schema": 1, "worktrees": [self.key]})

    def resume(self):
        return self.call("resume", "--key", self.key)

    def test_the_snapshot_comes_back_and_the_torn_file_does_not(self):
        (self.path / "code.txt").write_text("edited\n", newline="\n")
        (self.path / "new.txt").write_text("new", newline="\n")
        self.snapshot()
        (self.path / "code.txt").write_bytes(b"edi\0\0\0\0")
        (self.path / "after.txt").write_text("lost")
        self.cut()
        code, got = self.resume()
        self.assertEqual((code, got["state"]), (0, "resumed"), got)
        self.assertEqual((self.path / "code.txt").read_text(), "edited\n")
        self.assertEqual((self.path / "new.txt").read_text(), "new")
        self.assertFalse((self.path / "after.txt").exists())
        self.assertEqual(sorted(got["applied"]), ["code.txt", "new.txt"])
        self.assertEqual(git(self.path, "branch", "--show-current").stdout.strip(), f"{HOST}/fix")
        self.assertEqual(State(self.home).read(FLAG)["worktrees"], [])
        (record,) = [r.body for r in self.mine.records(HOST) if r.kind == "resume"]
        self.assertEqual((record["key"], sorted(record["applied"])), (self.key, ["code.txt", "new.txt"]))
        self.assertTrue(Path(got["aside"]).exists())                # the torn one is kept

    def test_a_snapshot_that_only_the_store_still_has_comes_back(self):
        (self.path / "new.txt").write_text("new", newline="\n")
        self.snapshot()
        clone = self.home / "repos" / "vadgr"
        commit = git(self.storage, "for-each-ref", "--format=%(objectname)").stdout.split()[0]
        git(clone, "gc", "-q", "--prune=now")
        self.assertNotEqual(git(clone, "cat-file", "-e", commit, check=False).returncode, 0)
        self.cut()
        code, got = self.resume()
        self.assertEqual((code, (self.path / "new.txt").read_text()), (0, "new"), got)

    def test_a_local_commit_after_the_snapshot_wins(self):
        (self.path / "code.txt").write_text("edited\n", newline="\n")
        self.snapshot()
        (self.path / "code.txt").write_text("committed\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "later")
        self.cut()
        code, got = self.resume()
        self.assertEqual((self.path / "code.txt").read_text(), "committed\n")
        self.assertEqual((got["applied"], got["kept_aside"]), ([], ["code.txt"]))

    def damaged(self, stamp="20261201T000000000000Z"):
        """As the recovery leaves it: the clone set aside, and a new one with no work of this host."""
        clone = self.home / "repos" / "vadgr"
        clone.rename(clone.with_name(f"vadgr.damaged-{stamp}"))
        git(self.tmp, "clone", "-q", self.fork.as_uri(), str(clone))
        git(clone, "remote", "add", "upstream", self.upstream.as_uri())
        git(clone, "config", "core.autocrlf", "false")
        for key, value in (("user.name", HOST), ("user.email", "h@vadgr.invalid"), ("commit.gpgsign", "false")):
            git(clone, "config", key, value)
        self.cut()

    def test_a_commit_that_only_the_clone_set_aside_has_comes_back(self):
        git(self.path, "commit", "-q", "--allow-empty", "-m", "an older one, which the store has")
        self.snapshot()
        (self.path / "code.txt").write_text("committed\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "never pushed")
        tip = git(self.path, "rev-parse", "HEAD").stdout.strip()
        self.damaged()
        code, got = self.resume()
        self.assertEqual((code, got["base"], (self.path / "code.txt").read_text()), (0, tip, "committed\n"), got)
        self.assertEqual(git(self.home / "repos" / "vadgr", "cat-file", "-t", tip).stdout.strip(), "commit")

    def test_a_commit_that_comes_back_is_still_scanned_before_it_goes_out(self):
        (self.path / "bad.txt").write_text("ghp_" + "A1" * 18)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "never pushed")
        tip = git(self.path, "rev-parse", "HEAD").stdout.strip()
        self.damaged()
        self.assertEqual(self.resume()[1]["base"], tip)
        self.assertIn("bad.txt", scan.Scanner(self.home)(self.path, tip, tip) or "")

    def test_a_commit_that_only_the_store_has_is_still_scanned_before_it_goes_out(self):
        (self.path / "bad.txt").write_text("ghp_" + "A1" * 18)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "never pushed")
        tip = git(self.path, "rev-parse", "HEAD").stdout.strip()
        (self.path / "code.txt").write_text("more\n", newline="\n")
        self.snapshot()
        self.cut()
        self.assertEqual(self.resume()[1]["base"], tip)
        self.assertIn("bad.txt", scan.Scanner(self.home)(self.path, tip, tip) or "")

    def test_what_the_clone_set_aside_lost_is_read_from_upstream(self):
        (self.path / "code.txt").write_text("committed\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "never pushed")
        tip, lost = (git(self.path, "rev-parse", name).stdout.strip() for name in ("HEAD", "HEAD~1:code.txt"))
        self.damaged()
        torn = self.home / "repos" / "vadgr.damaged-20261201T000000000000Z" / ".git" / "objects" / lost[:2] / lost[2:]
        torn.chmod(0o644)
        torn.write_bytes(b"")
        code, got = self.resume()
        self.assertEqual((code, got["base"]), (0, tip), got)

    def test_the_newest_one_set_aside_counts_and_one_that_cannot_be_read_stops_nothing(self):
        (self.path / "code.txt").write_text("older\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "older")
        self.damaged()
        self.resume()
        (self.path / "code.txt").write_text("newer\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "newer")
        self.damaged("20261202T000000000000Z")
        self.resume()
        self.assertEqual((self.path / "code.txt").read_text(), "newer\n")
        self.damaged("20261203T000000000000Z")
        (self.home / "repos" / "vadgr.damaged-20261203T000000000000Z" / ".git" / "HEAD").write_bytes(b"\0" * 20)
        code, got = self.resume()
        self.assertEqual((code, (self.path / "code.txt").read_text()), (0, "newer\n"), got)      # of the one before it

    def test_with_no_commit_anywhere_it_begins_from_upstream(self):
        (self.path / "code.txt").write_text("not committed\n", newline="\n")
        self.damaged()
        (self.home / "repos" / "vadgr.damaged-20261201T000000000000Z").rename(self.tmp / "lost")
        code, got = self.resume()
        self.assertEqual((code, (self.path / "code.txt").read_text()), (0, "one\n"), got)
        self.assertEqual((Path(got["aside"]) / "code.txt").read_text(), "not committed\n")

    def test_with_no_snapshot_the_committed_work_is_there(self):
        (self.path / "code.txt").write_text("committed\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "mine")
        self.cut()
        code, got = self.resume()
        self.assertEqual((code, (self.path / "code.txt").read_text(), got["applied"]), (0, "committed\n", []))

    def test_a_pushed_head_that_is_newer_is_the_base(self):
        (self.path / "code.txt").write_text("pushed\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "pushed")
        git(self.path, "push", "-q", "origin", "HEAD")
        git(self.path, "reset", "-q", "--hard", "HEAD~1")
        self.cut()
        self.resume()
        self.assertEqual((self.path / "code.txt").read_text(), "pushed\n")

    def test_heads_that_do_not_lie_on_one_line_are_not_chosen_between(self):
        (self.path / "code.txt").write_text("pushed\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "pushed")
        git(self.path, "push", "-q", "origin", "HEAD")
        git(self.path, "reset", "-q", "--hard", "HEAD~1")
        (self.path / "code.txt").write_text("other\n", newline="\n")
        git(self.path, "commit", "-q", "-am", "other")
        self.cut()
        code, got = self.resume()
        self.assertEqual((code, got["state"]), (1, "blocked"))
        self.assertEqual(State(self.home).read(FLAG)["worktrees"], [self.key])
        self.assertTrue((self.path / "code.txt").exists())

    def test_a_store_that_cannot_be_read_blocks_and_changes_nothing(self):
        self.storage.rename(self.tmp / "away.git")
        self.cut()
        code, got = self.resume()
        self.assertEqual((code, got["state"]), (1, "blocked"))
        self.assertEqual(State(self.home).read(FLAG)["worktrees"], [self.key])

    def test_one_that_the_flag_does_not_list_goes_on_as_it_is(self):
        (self.path / "new.txt").write_text("x")
        code, got = self.resume()
        self.assertEqual((code, got["state"], (self.path / "new.txt").exists()), (0, "as-it-is", True))

    def test_a_worktree_that_is_gone_is_made_again(self):
        (self.path / "code.txt").write_text("edited\n", newline="\n")
        self.snapshot()
        from commands.clones import remove_tree
        remove_tree(self.path)
        self.cut()
        code, got = self.resume()
        self.assertEqual((code, (self.path / "code.txt").read_text()), (0, "edited\n"), got)


class SnapshotChoreTests(WorkCase):
    def setUp(self):
        super().setUp()
        self.path = Path(self.open()[1]["path"])
        (self.path / "new.txt").write_text("x")
        self.key = self.registered()[0].key
        self.chore = worktrees.snapshot_chore(self.home, Snapshots(
            self.home, self.mine, self.storage.as_uri(), HOST, scan=scan.Scanner(self.home), holds=lambda e: True, interval_s=1800),
            listed=lambda key: key in self.flagged)
        self.flagged = []

    def refs(self):
        return git(self.storage, "for-each-ref", "--format=%(refname)").stdout.split()

    def test_one_that_is_due_is_stored_once(self):
        for _ in range(3):
            self.assertIsNone(self.chore())
        self.assertEqual(len(self.refs()), 1)

    def test_a_long_set_of_snapshots_keeps_giving_signs_of_life(self):
        # Many worktrees, or one slow push, would otherwise outlast the hang limit.
        touched, during = [], []
        snaps = Snapshots(self.home, self.mine, self.storage.as_uri(), HOST, scan=scan.Scanner(self.home),
                          holds=lambda e: True, interval_s=1800)
        real = snaps.run

        def slow(worktree):
            before = len(touched)
            deadline = time.monotonic() + 10
            while len(touched) < before + 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            during.append(len(touched) - before)
            return real(worktree)

        snaps.run = slow
        chore = worktrees.snapshot_chore(self.home, snaps, listed=lambda key: False,
                                         touch=lambda: touched.append(1), sign_s=0.02)
        self.assertIsNone(chore())
        self.assertGreaterEqual(during[0], 3)

    def test_one_that_waits_for_its_resume_is_not_touched(self):
        self.flagged = [self.key]
        self.assertIsNone(self.chore())
        self.assertEqual(self.refs(), [])

    def test_a_secret_is_not_stored_and_is_told(self):
        (self.path / "new.txt").write_text("ghp_" + "A1" * 18)
        self.assertIn("new.txt", self.chore())
        self.assertEqual(self.refs(), [])

    def test_a_store_that_refuses_is_told(self):
        self.storage.rename(self.tmp / "away.git")
        self.assertIsNotNone(self.chore())

    def test_a_store_that_keeps_refusing_is_told_in_each_cycle(self):
        now = [datetime(2026, 12, 14, tzinfo=timezone.utc)]
        snaps = Snapshots(self.home, self.mine, self.storage.as_uri(), HOST, scan=scan.Scanner(self.home), holds=lambda e: True,
                          interval_s=1800, now=lambda: now[0])
        chore = worktrees.snapshot_chore(self.home, snaps, listed=lambda key: key in self.flagged)
        hook = self.storage / "hooks" / "pre-receive"         # it answers, and takes nothing
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn(self.key, chore())
        self.assertIsNone(chore())
        now[0] += timedelta(seconds=1800)
        for _ in range(3):
            said = chore()
            self.assertEqual((said.count(f"{self.key}: "), said.startswith(self.key)), (1, True))
        self.flagged = [self.key]                              # nobody looks at it now, and it still has no copy
        self.assertIs(chore(), SAME)
        self.flagged = []
        hook.unlink()
        now[0] += timedelta(seconds=1800)
        self.assertIsNone(chore())

    def test_the_epoch_is_this_hosts_own(self):
        view = self.view()
        view.refresh()
        self.assertTrue(worktrees.holds(view, HOST, "item-1", 3))
        for item, epoch in (("item-1", 2), ("item-1", 4), ("item-2", 3)):
            self.assertFalse(worktrees.holds(view, HOST, item, epoch))


class StuckTests(CycleCase):
    """A hung session is ended by the supervisor, and never a working one."""

    def setUp(self):
        super().setUp()
        self.stuck = stuck.Stuck(self.state, self.s, stuck_s=5400, past_stuck_s=3600, past_declared_s=10800,
                                 boot=lambda: self.boot, monotonic=lambda: self.mono)

    def again(self):
        self.stuck._sessions = self.s

    def tick(self, completed=1, doing=None):
        main = self.s.live_main()
        ticks.write(self.state, ticks.Ticks(main.token, completed, self.boot, self.mono, doing=doing))

    def ended(self):
        return not self.fake.sessions[0].running

    def look(self, after=0.0):
        self.mono += after
        self.stuck.step()
        return self.ended()

    def test_past_the_stuck_threshold_and_an_hour(self):
        self.running()
        self.tick()
        self.assertFalse(self.look())
        self.assertFalse(self.look(5400 + 3600))
        self.assertTrue(self.look(1))

    def test_each_tick_starts_it_anew(self):
        self.running()
        for _ in range(5):
            self.tick()
            self.assertFalse(self.look(8000))

    def test_a_declared_duration_holds_it_until_three_hours_past_its_end(self):
        self.running()
        self.tick(doing=ticks.Doing("own-build", "i", self.mono, self.mono + 20000))
        self.assertFalse(self.look(20000 + 10800))
        self.assertTrue(self.look(1))

    def test_with_no_tick_at_all_it_is_counted_from_the_first_look(self):
        self.running()
        self.assertFalse(self.look())
        self.assertFalse(self.look(9000))
        self.assertTrue(self.look(1))

    def test_a_tick_of_another_boot_says_nothing(self):
        self.running()
        main = self.s.live_main()
        ticks.write(self.state, ticks.Ticks(main.token, 1, "another", self.mono + 1e6))
        self.look()
        self.assertTrue(self.look(9001))

    def test_it_is_an_end_like_any_other_and_the_next_one_starts(self):
        self.chores["stuck"] = self.stuck.step
        self.running()
        self.tick()
        self.once()
        self.once(9001)
        self.assertTrue(self.ended())
        self.assertEqual(self.once().name, "waiting")            # a backoff
        self.assertEqual(self.once(60), Phase_running())

    def test_a_session_that_ended_its_turn_or_asks_is_ended_after_a_moment(self):
        for state in ("done", "blocked"):
            with self.subTest(state=state):
                self.running()
                self.fake.sessions[-1].state = state
                self.stuck.step()
                self.mono += 300
                self.stuck.step()
                self.assertTrue(self.fake.sessions[-1].running)
                self.mono += 1
                self.stuck.step()
                self.assertFalse(self.fake.sessions[-1].running)
                self.once(4000)
                self.mono += 4000

    def test_one_that_works_between_is_not_ended(self):
        self.running()
        for state in ("done", "working", "blocked", "working", None, "done"):
            self.fake.sessions[0].state = state
            self.stuck.step()
            self.mono += 200
            self.stuck.step()
        self.assertFalse(self.ended())

    def test_a_listing_that_cannot_be_read_says_nothing_of_it(self):
        self.running()
        self.fake.sessions[0].state = "done"
        self.stuck.step()
        self.fake.listing_answer = Call(None, "", "late")
        self.mono += 1000
        self.stuck.step()
        self.assertFalse(self.ended())

    def test_one_that_will_not_end_is_told(self):
        self.running()
        self.look()
        self.fake.unstoppable = self.unkillable = True
        self.mono += 9001
        self.assertIn("will not end", self.stuck.step())

    def test_with_no_session_there_is_nothing(self):
        self.assertIsNone(self.stuck.step())


def Phase_running():
    from supervisor.alive import Phase
    return Phase("running")


class UnlockTests(CycleCase):
    def test_the_locks_of_an_ended_session_are_removed_once_it_is_proved_ended(self):
        done = []
        object.__setattr__(self.cycle.parts, "unlock", lambda: done.append(self.s.live_main() is None))
        main = self.running()
        self.assertEqual(done, [])
        self.ends(main)
        self.once()
        self.assertEqual(done, [True])
        self.once()
        self.assertEqual(done, [True])


class UnlockChoreTests(WorkCase):
    def test_only_stale_locks_and_only_with_no_git_running(self):
        path = Path(self.open()[1]["path"])
        git_dir = Path(git(path, "rev-parse", "--absolute-git-dir").stdout.strip())
        locks = [self.home / "ledger" / ".git" / "index.lock", git_dir / "index.lock"]
        for running, left in ((True, 2), (None, 2), (False, 0)):
            for lock in locks:
                lock.write_text("")
            worktrees.unlock(self.home, lambda: running)
            self.assertEqual(sum(lock.exists() for lock in locks), left, running)

    def test_an_unlock_that_had_to_wait_is_done_by_a_later_cycle(self):
        # A git process at the moment of the end, such as the heartbeat's push,
        # would otherwise leave a stale lock until the next boot.
        lock = self.home / "ledger" / ".git" / "index.lock"
        lock.write_text("")
        running = [True]
        chore = worktrees.unlock_chore(self.home, lambda: running[0])
        worktrees.unlock(self.home, lambda: running[0])
        # While it waits it says why, so that the cycle tells it after its grace.
        self.assertIn("git process", chore() or "")
        self.assertTrue(lock.exists())
        running[0] = None
        self.assertIn("cannot be listed", chore() or "")
        running[0] = False
        self.assertIsNone(chore())
        self.assertFalse(lock.exists())
        # Owed no more: a later lock is a live session's until its end is proved.
        lock.write_text("")
        chore()
        self.assertTrue(lock.exists())


if __name__ == "__main__":
    unittest.main()
