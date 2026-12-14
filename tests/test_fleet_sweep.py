"""The conductor deletes the snapshots and the evidence refs of an item that closed."""

import unittest

from tests.support import git
from tests.test_effects_run import HOST, OTHER, REPO, HostCase

from fleet.sweep import Sweep
from ledger import gitcmd
from supervisor.cycle import SAME
from verify.records import Item


class SweepTests(HostCase):
    def setUp(self):
        super().setUp()
        self.store, self.t, self.holds = self.tmp / "store.git", 0.0, True
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.store))
        seed = self.tmp / "seed"
        git(self.tmp, "init", "-q", "-b", "main", str(seed))
        git(seed, "-c", "user.name=s", "-c", "user.email=s@vadgr.invalid", "commit", "-q", "--allow-empty", "-m", "x")
        self.seed = seed
        self.its = {name: [f"refs/vadgr/wip/vadgr/{name}/{HOST}/fix/3/{HOST}/0", f"refs/vadgr/wip/vadgr/{name}/{OTHER}/fix/2/{OTHER}/1",
                           f"refs/vadgr/evidence/{name}/{OTHER}/A"] for name in ("item-1", "item-2", "item-10")}
        # `item-1` is also a host, a branch and a repository here, and none of them is the item.
        self.stay = [f"refs/vadgr/archive/vadgr/item-1/{HOST}/fix/2/pushed/{HOST}", "refs/vadgr/heartbeat/item-1", "refs/vadgr/wip/probe-item-1",
                     f"refs/vadgr/wip/item-1/item-3/item-1/3/{HOST}/0", "refs/vadgr/evidence/item-3/item-1/A", "refs/heads/item-1"]
        for ref in (*(r for refs in self.its.values() for r in refs), *self.stay):
            self.put(ref)
        for name in self.its:
            self.item(name, "implementing")
        self.view_ = self.view()
        self.view_.refresh()
        self.sweep = Sweep(self.view_, self.store.as_uri(), holds=lambda: self.holds, interval_s=60, monotonic=lambda: self.t)

    def put(self, ref):
        git(self.seed, "push", "-q", self.store.as_uri(), f"HEAD:{ref}")

    def refs(self):
        return {line.partition("\t")[2] for line in git(self.tmp, "ls-remote", self.store.as_uri(), "refs/*").stdout.splitlines()}

    def item(self, name, state):
        self.mine.append("item", Item(name, 3, state, "", "", "", 1, 14, REPO, "0.4.9").body())
        self.mine.push()

    def step(self):
        self.t += 60
        self.view_.refresh()
        return self.sweep.step()

    def there(self, *names):
        return {r for n in names for r in self.its[n]} | set(self.stay)

    def test_those_of_a_closed_item_and_no_others(self):
        self.assertIsNone(self.step())
        self.assertEqual(self.refs(), self.there("item-1", "item-2", "item-10"))
        self.item("item-1", "closed")
        self.assertIsNone(self.step())
        self.assertEqual(self.refs(), self.there("item-2", "item-10"))
        self.item("item-10", "closed")
        self.step()
        self.assertEqual(self.refs(), self.there("item-2"))

    def test_once_for_each_closing(self):
        self.item("item-1", "closed")
        self.step()
        self.put(self.its["item-1"][0])
        self.step()
        self.assertIn(self.its["item-1"][0], self.refs())            # no look at the store while nothing closed
        self.item("item-2", "closed")
        self.step()
        self.assertEqual(self.refs(), self.there("item-10"))

    def test_a_host_that_takes_the_role_looks_again(self):
        self.item("item-1", "closed")
        self.holds = False
        self.step()
        self.assertEqual(self.refs(), self.there("item-1", "item-2", "item-10"))
        self.holds = True
        self.step()
        self.put(self.its["item-1"][0])
        self.holds = False
        self.step()
        self.holds = True
        self.step()
        self.assertEqual(self.refs(), self.there("item-2", "item-10"))

    def test_it_waits_under_halt(self):
        self.item("item-1", "closed")
        self.view_.refresh()
        self.owner_writes("HALT", "", "stop all")
        self.t += 60
        self.assertIsNone(self.sweep.step())                         # though its copy is of before
        self.assertIn(self.its["item-1"][0], self.refs())
        self.owner_writes("HALT", None, "go on")
        self.step()
        self.assertEqual(self.refs(), self.there("item-2", "item-10"))

    def test_a_store_that_is_away_is_told_and_tried_again(self):
        self.item("item-1", "closed")
        self.store.rename(self.tmp / "away.git")
        with self.assertRaises(gitcmd.GitError):
            self.step()
        (self.tmp / "away.git").rename(self.store)
        self.step()
        self.assertEqual(self.refs(), self.there("item-2", "item-10"))

    def test_more_than_one_command_takes(self):
        # More names than one command line of Windows holds, each short enough for a path.
        many = [f"refs/vadgr/wip/vadgr/item-1/{HOST}/{'b' * 80}{n}/3/{HOST}/0" for n in range(260)]
        self.assertGreater(len(" :".join(many)), 32767)
        git(self.seed, "push", "-q", self.store.as_uri(), *(f"HEAD:{r}" for r in many[:130]))
        git(self.seed, "push", "-q", self.store.as_uri(), *(f"HEAD:{r}" for r in many[130:]))
        self.item("item-1", "closed")
        self.step()
        self.assertEqual(self.refs(), self.there("item-2", "item-10"))

    def test_between_two_looks_it_says_the_same(self):
        self.step()
        self.assertIs(self.sweep.step(), SAME)


if __name__ == "__main__":
    unittest.main()
