import os
import subprocess
import unittest
from unittest import mock

from tests.support import FakeClock, RemoteCase, git

from ledger import lease as L
from ledger.records import Lease
from ledger.store import LedgerConflict, PushOutcome


def write_lease(clone, value: Lease, message: str) -> None:
    (clone / "lease.json").write_text(value.to_json(), encoding="utf-8", newline="\n")
    git(clone, "commit", "-q", "-am", message)


class BinaryMergeMeasurementTests(RemoteCase):
    """The fact the design rests on: a two-sided change to lease.json always
    conflicts, because the ledger merges by path and never by content, and a
    one-sided change merges."""

    base = Lease(holder="vadgr-win-01", fencing_number=1, sequence=0, duration_s=900)

    def _race(self, ours: Lease, theirs: Lease) -> bool:
        a = self.joined("a-" + str(len(list(self.tmp.iterdir()))), holder="vadgr-win-01")
        b = self.joined("b-" + str(len(list(self.tmp.iterdir()))), holder="vadgr-win-01")
        write_lease(b.clone, theirs, "theirs")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        write_lease(a.clone, ours, "ours")
        conflicted = a.push(strict=True) is PushOutcome.LEASE_LOST                         # the merge the library makes
        # reset the remote for the next case
        git(b.clone, "push", "-q", "-f", "origin", git(b.clone, "rev-list", "--max-parents=0", "HEAD").stdout.strip() + ":ledger")
        return conflicted

    def test_two_sided_lease_change_always_conflicts(self):
        cases = [
            (self.base.bumped(), self.base.bumped().bumped()),
            (self.base.next_claim("vadgr-macos-01"), self.base.next_claim("vadgr-linux-01")),
            (self.base.bumped(), self.base.next_claim("vadgr-macos-01")),
            (self.base.next_claim("vadgr-macos-01"), self.base.bumped()),
            (Lease("vadgr-win-01", 1, 0, 600), Lease("vadgr-win-01", 1, 1, 900)),
        ]
        for ours, theirs in cases:
            with self.subTest(ours=ours, theirs=theirs):
                self.assertTrue(self._race(ours, theirs))

    def test_two_sided_lease_change_conflicts_whatever_merge_driver_the_host_names(self):
        # A host's merge drivers name content merges; the ledger merges by path and runs none.
        given = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "merge.binary.driver", "GIT_CONFIG_VALUE_0": "true",
                 "GIT_CONFIG_KEY_1": "merge.default", "GIT_CONFIG_VALUE_1": "binary"}
        with mock.patch.dict(os.environ, given):
            self.assertTrue(self._race(self.base.bumped(), self.base.bumped().bumped()))

    def test_one_sided_lease_change_merges(self):
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        write_lease(a.clone, self.base.bumped(), "ours")
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(self.joined("probe").lease(), self.base.bumped())


class ClaimTests(RemoteCase):
    def test_lease_has_one_winner(self):
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        c = self.joined("vadgr-linux-01")
        kept = c.append("event", {"kept": True})
        self.assertTrue(L.prepare_claim(b, expected_fencing=1))
        self.assertTrue(L.prepare_claim(c, expected_fencing=1))
        self.assertIs(b.push(), PushOutcome.PUSHED)
        self.assertIs(c.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertEqual((c.lease().holder, c.lease().fencing_number), ("vadgr-macos-01", 2))
        self.assertIs(c.push(), PushOutcome.PUSHED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-linux-01")], [kept.id])

    def test_the_host_merge_strategy_does_not_decide_the_claim(self):
        # pull.twohead names the strategy a plain `git merge` uses; `ours` would keep the loser's lease.
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        c = self.joined("vadgr-linux-01")
        self.assertTrue(L.prepare_claim(b, expected_fencing=1))
        self.assertTrue(L.prepare_claim(c, expected_fencing=1))
        self.assertIs(b.push(), PushOutcome.PUSHED)
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "pull.twohead", "GIT_CONFIG_VALUE_0": "ours"}
        with mock.patch.dict(os.environ, given):
            self.assertIs(c.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-macos-01")

    def test_a_holder_that_came_back_after_the_look_keeps_its_lease(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        seen = b.remote_lease()
        self.assertTrue(L.write_renewal(a))
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertIs(L.claim(b, seen.fencing_number, seen.sequence), L.ClaimOutcome.LOST)
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-win-01")
        now = b.remote_lease()
        self.assertIs(L.claim(b, now.fencing_number, now.sequence), L.ClaimOutcome.CLAIMED)
        self.assertIs(L.claim(b, now.fencing_number, now.sequence), L.ClaimOutcome.CLAIMED)        # its own, again

    def _merge_options_lose(self, options: str) -> None:
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        c = self.joined("vadgr-linux-01")
        self.assertTrue(L.prepare_claim(b, expected_fencing=1))
        self.assertTrue(L.prepare_claim(c, expected_fencing=1))
        self.assertIs(b.push(), PushOutcome.PUSHED)
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "branch.ledger.mergeOptions", "GIT_CONFIG_VALUE_0": options}
        with mock.patch.dict(os.environ, given):
            self.assertIs(c.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-macos-01")

    def test_the_host_branch_merge_strategy_does_not_decide_the_claim(self):
        self._merge_options_lose("-s ours")

    def test_the_host_branch_merge_option_does_not_decide_the_claim(self):
        self._merge_options_lose("-X ours")

    def test_a_forged_tip_without_a_lease_never_moves_the_branch(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "lease.json")
        git(b.clone, "commit", "-q", "-m", "forged delete")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        before = git(a.clone, "rev-parse", "HEAD").stdout
        with self.assertRaises(L.LedgerConflict):
            L.prepare_claim(a, expected_fencing=1)                              # a fast-forward, were it merged
        self.assertEqual(git(a.clone, "rev-parse", "HEAD").stdout, before)
        self.assertEqual(a.lease().fencing_number, 1)

    def test_a_two_sided_lease_change_is_a_lost_lease_whatever_the_attributes_say(self):
        # The ledger merges by path: no attribute can make two leases combine.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        lease = b.clone / "lease.json"
        lease.write_text(lease.read_text(encoding="utf-8").replace('"duration_s": 900', '"duration_s": 600'), encoding="utf-8", newline="\n")
        git(b.clone, "commit", "-q", "-am", "forged duration")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        (a.clone / ".git" / "info" / "attributes").write_text("lease.json merge=union" + chr(10), encoding="utf-8")
        self.assertTrue(L.write_renewal(a))
        self.assertIs(a.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertEqual(self.joined("probe").lease().duration_s, 600)

    def test_a_forged_tip_without_a_lease_is_never_rebuilt_on(self):
        # A deleted lease against a local renewal conflicts on the lease alone; it is still no lease.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "lease.json")
        git(b.clone, "commit", "-q", "-m", "forged delete")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        self.assertTrue(L.write_renewal(a))
        before = git(a.clone, "rev-parse", "HEAD").stdout
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)
        self.assertEqual(git(a.clone, "rev-parse", "HEAD").stdout, before)
        self.assertEqual(a.lease().sequence, 1)

    def test_a_host_default_merge_driver_does_not_merge_a_forged_write(self):
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "merge.default", "GIT_CONFIG_VALUE_0": "union"}
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        forged = b.clone / "hosts" / "vadgr-win-01" / "records.jsonl"
        with forged.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write('{"forged": true}\n')
        git(b.clone, "commit", "-q", "-am", "forged write")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        with mock.patch.dict(os.environ, given):
            a.append("event", {"second": True})
            self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_renewal_merges_with_another_host_s_record(self):
        # The merged lease is the local one: only one side changed it.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        event = b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        self.assertTrue(L.write_renewal(a))
        self.assertIs(a.push(), PushOutcome.PUSHED)
        self.assertEqual(self.joined("probe").lease().sequence, 1)
        self.assertEqual([r.id for r in self.remote_records("vadgr-macos-01")], [event.id])
        self.assertEqual(git(a.clone, "status", "--porcelain").stdout.strip(), "")    # the tree is the commit

    def test_a_claim_right_after_another_host_s_push_keeps_its_records(self):
        # The claim commits in the same lock as the merge, from the merged index.
        self.joined("vadgr-win-01")
        b, c = self.joined("vadgr-macos-01"), self.joined("vadgr-linux-01")
        event = b.append("event", {})
        self.assertIs(b.push(), PushOutcome.PUSHED)
        self.assertIs(L.claim(c, expected_fencing=1), L.ClaimOutcome.CLAIMED)
        self.assertEqual([r.id for r in self.remote_records("vadgr-macos-01")], [event.id])
        self.assertEqual(git(c.clone, "status", "--porcelain").stdout.strip(), "")    # the tree is the commit

    def test_a_committed_attributes_file_does_not_merge_a_forged_write(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        (b.clone / ".gitattributes").write_text("hosts/** merge=union" + chr(10), encoding="utf-8", newline="\n")
        git(b.clone, "add", ".gitattributes")
        git(b.clone, "commit", "-q", "-m", "forged attributes")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        self.assertIs(a.push(), PushOutcome.PUSHED)                             # takes the forged file
        forged = b.clone / "hosts" / "vadgr-win-01" / "records.jsonl"
        with forged.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write('{"forged": true}' + chr(10))
        git(b.clone, "commit", "-q", "-am", "forged write")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        a.append("event", {"second": True})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_host_text_merge_driver_does_not_merge_a_forged_write(self):
        given = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "merge.text.driver", "GIT_CONFIG_VALUE_0": "true",
                 "GIT_CONFIG_KEY_1": "merge.union.driver", "GIT_CONFIG_VALUE_1": "true"}
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        forged = b.clone / "hosts" / "vadgr-win-01" / "records.jsonl"
        with forged.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write('{"forged": true}' + chr(10))
        git(b.clone, "commit", "-q", "-am", "forged write")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        with mock.patch.dict(os.environ, given):
            a.append("event", {"second": True})
            self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_forged_rename_of_a_host_s_folder_does_not_take_its_records(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        git(b.clone, "mv", "hosts/vadgr-win-01", "hosts/zz")
        git(b.clone, "commit", "-q", "-m", "forged rename")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        a.append("event", {"second": True})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_lease_that_is_a_directory_is_no_lease(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "lease.json")
        (b.clone / "lease.json").mkdir()
        (b.clone / "lease.json" / "x").write_text("x", encoding="utf-8")
        git(b.clone, "add", "lease.json")
        git(b.clone, "commit", "-q", "-m", "forged lease directory")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        a.append("event", {})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_join_on_a_tip_without_a_lease_is_refused(self):
        b = self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "lease.json")
        git(b.clone, "commit", "-q", "-m", "forged delete")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        with self.assertRaises(LedgerConflict):
            self.ledger("vadgr-linux-01").create_or_join(None)                  # a new host
        stray = self.ledger("vadgr-win-01")
        stray.clone.mkdir(parents=True)
        git(stray.clone, "init", "-q")
        stray.append("event", {})                                              # an unrelated local history
        with self.assertRaises(LedgerConflict):
            stray.create_or_join(None)

    def test_a_plain_git_merge_in_the_clone_cannot_combine_two_leases(self):
        # The lease is one line, so even git's content merge conflicts on any two-sided change.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self.assertTrue(L.write_renewal(a))
        self.assertIs(L.claim(b, 1), L.ClaimOutcome.CLAIMED)
        a.fetch()
        self.assertNotEqual(git(a.clone, "merge", "--no-edit", "origin/ledger", check=False).returncode, 0)

    def _forge_entry(self, b, path: str, mode: str) -> None:
        target = b.clone / ".git" / "forged-target"
        target.write_text("../../../outside", encoding="utf-8")
        blob = git(b.clone, "hash-object", "-w", str(target)).stdout.strip()
        git(b.clone, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
        git(b.clone, "commit", "-q", "-m", f"forged {path}")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")

    def test_a_tip_with_a_symbolic_link_is_refused(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        self._forge_entry(b, "hosts/vadgr-linux-01/records.jsonl", "120000")
        a.append("event", {"second": True})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)
        with self.assertRaises(LedgerConflict):
            self.ledger("vadgr-linux-01").create_or_join(None)                  # nor joined

    def test_a_lease_that_is_a_symbolic_link_is_no_lease(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "--cached", "lease.json")
        self._forge_entry(b, "lease.json", "120000")
        a.append("event", {})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_forged_first_record_file_conflicts_with_the_host_s_own(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        forged = b.clone / "hosts" / "vadgr-win-01" / "records.jsonl"
        forged.parent.mkdir(parents=True)
        forged.write_text('{"forged": true}' + chr(10), encoding="utf-8", newline="\n")
        git(b.clone, "add", "hosts")
        git(b.clone, "commit", "-q", "-m", "forged first file")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        a.append("event", {})                                                  # its first record: added on both sides
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_forged_delete_of_a_host_s_file_conflicts_with_its_next_record(self):
        a = self.joined("vadgr-win-01")
        a.append("event", {"first": True})
        self.assertIs(a.push(), PushOutcome.PUSHED)
        b = self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "hosts/vadgr-win-01/records.jsonl")
        git(b.clone, "commit", "-q", "-m", "forged delete")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        a.append("event", {"second": True})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_join_on_a_tip_whose_lease_is_a_directory_is_refused(self):
        b = self.joined("vadgr-macos-01")
        git(b.clone, "rm", "-q", "lease.json")
        (b.clone / "lease.json").mkdir()
        (b.clone / "lease.json" / "x").write_text("x", encoding="utf-8")
        git(b.clone, "add", "lease.json")
        git(b.clone, "commit", "-q", "-m", "forged lease directory")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        with self.assertRaises(LedgerConflict):
            self.ledger("vadgr-linux-01").create_or_join(None)

    def _forge_dot_git(self, b, name: str = ".git") -> None:
        # Git refuses a .git path in an index, so the forged tree is written by hand.
        content = b.clone / ".git" / "forged-content"
        content.write_text("[core]" + chr(10), encoding="utf-8")
        blob = git(b.clone, "hash-object", "-w", str(content)).stdout.strip()
        mktree = lambda text: subprocess.run(["git", "mktree"], cwd=b.clone, input=text.encode(), capture_output=True,
                                             check=True).stdout.decode().strip()            # bytes: no CR on Windows
        inner = mktree(f"100644 blob {blob}\tconfig\n")
        tree = mktree(git(b.clone, "ls-tree", "HEAD").stdout + f"040000 tree {inner}\t{name}\n")
        commit = git(b.clone, "commit-tree", tree, "-p", "HEAD", "-m", f"forged {name}").stdout.strip()
        git(b.clone, "push", "-q", "origin", f"{commit}:refs/heads/ledger")

    def test_a_tip_with_a_path_git_refuses_is_refused(self):
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self._forge_dot_git(b)
        before = git(a.clone, "rev-parse", "HEAD").stdout
        with self.assertRaises(LedgerConflict):
            L.prepare_claim(a, expected_fencing=1)                              # a fast-forward, were it taken
        self.assertEqual(git(a.clone, "rev-parse", "HEAD").stdout, before)
        a.append("event", {})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)                # diverged: refused, not pending

    def test_a_windows_spelling_of_git_is_refused_whatever_the_host_says(self):
        # NTFS drops a trailing dot, so .git. is .git there; the host cannot turn that rule off.
        given = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.protectNTFS", "GIT_CONFIG_VALUE_0": "false",
                 "GIT_CONFIG_KEY_1": "core.protectHFS", "GIT_CONFIG_VALUE_1": "false"}
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        self._forge_dot_git(b, ".git.")
        a.append("event", {})
        with mock.patch.dict(os.environ, given):
            self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def _forge_entries(self, b, entries: list[str]) -> None:
        # The tree is written by hand: a name a checkout refuses is still a tree entry.
        content = b.clone / ".git" / "forged-content"
        content.write_text("x" + chr(10), encoding="utf-8")
        blob = git(b.clone, "hash-object", "-w", str(content)).stdout.strip()
        mktree = lambda text: subprocess.run(["git", "mktree"], cwd=b.clone, input=text.encode(), capture_output=True,
                                             check=True).stdout.decode().strip()            # bytes: no CR on Windows
        listed = git(b.clone, "ls-tree", "HEAD").stdout
        for entry in entries:
            if "/" in entry:
                top, name, leaf = entry.split("/")
                inner = mktree(f"100644 blob {blob}\t{leaf}\n")
                middle = mktree(f"040000 tree {inner}\t{name}\n")
                listed += f"040000 tree {middle}\t{top}\n"
            else:
                listed += f"100644 blob {blob}\t{entry}\n"
        tree = mktree(listed)
        commit = git(b.clone, "commit-tree", tree, "-p", "HEAD", "-m", "forged entries").stdout.strip()
        git(b.clone, "push", "-q", "origin", f"{commit}:refs/heads/ledger")

    def test_a_tip_holds_only_the_ledger_s_own_files(self):
        # A name a checkout refuses on some platform must never move a branch.
        for forged in (["notes.txt"], ["x" * 300], ["hosts/con/records.jsonl"], ["hosts/vadgr-linux-01/other.txt"]):
            with self.subTest(forged=forged[0][:20]):
                a = self.joined("w-" + str(len(list(self.tmp.iterdir()))))
                b = self.joined("m-" + str(len(list(self.tmp.iterdir()))))
                self._forge_entries(b, forged)
                before = git(a.clone, "rev-parse", "HEAD").stdout
                with self.assertRaises(LedgerConflict):
                    L.prepare_claim(a, expected_fencing=1)                      # a fast-forward, were it taken
                self.assertEqual(git(a.clone, "rev-parse", "HEAD").stdout, before)
                git(b.clone, "push", "-q", "-f", "origin", git(a.clone, "rev-parse", "HEAD").stdout.strip() + ":ledger")

    def test_an_empty_folder_outside_the_ledger_s_shape_is_refused(self):
        # ls-tree -r lists no empty tree, so a forged one must still be seen.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        empty = subprocess.run(["git", "mktree"], cwd=b.clone, input=b"", capture_output=True, check=True).stdout.decode().strip()
        listed = git(b.clone, "ls-tree", "HEAD").stdout + f"040000 tree {empty}\t.git\n"
        tree = subprocess.run(["git", "mktree"], cwd=b.clone, input=listed.encode(), capture_output=True,
                              check=True).stdout.decode().strip()
        commit = git(b.clone, "commit-tree", tree, "-p", "HEAD", "-m", "forged empty folder").stdout.strip()
        git(b.clone, "push", "-q", "origin", f"{commit}:refs/heads/ledger")
        a.append("event", {})
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)

    def test_a_renamed_lease_never_merges_into_a_changed_one(self):
        # Only a forged writer renames the lease; a merge whose lease is neither side's is refused.
        a, b = self.joined("vadgr-win-01"), self.joined("vadgr-macos-01")
        git(b.clone, "mv", "lease.json", "moved.json")
        moved = b.clone / "moved.json"
        moved.write_text(moved.read_text(encoding="utf-8").replace('"duration_s": 900', '"duration_s": 600'), encoding="utf-8", newline="\n")
        git(b.clone, "commit", "-q", "-am", "forged rename")
        git(b.clone, "push", "-q", "origin", "HEAD:ledger")
        self.assertTrue(L.write_renewal(a))
        self.assertIs(a.push(), PushOutcome.UNEXPECTED_CONFLICT)
        self.assertEqual(git(a.clone, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(a.lease().sequence, 1)

    def test_claim_against_a_moved_fencing_number_is_lost_at_once(self):
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        c = self.joined("vadgr-linux-01")
        self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.CLAIMED)
        self.assertIs(L.claim(c, expected_fencing=1), L.ClaimOutcome.LOST)
        self.assertEqual(c.pending(), 0)
        self.assertEqual(c.lease().holder, "vadgr-macos-01")

    def test_a_claim_that_another_wins_at_the_push_is_lost(self):
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        c = self.joined("vadgr-linux-01")
        push = c.push

        def raced(**kw):
            self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.CLAIMED)
            return push(**kw)
        with mock.patch.object(c, "push", raced):
            self.assertIs(L.claim(c, expected_fencing=1), L.ClaimOutcome.LOST)
        self.assertEqual(c.lease().holder, "vadgr-macos-01")

    def test_a_claim_that_cannot_look_first_is_pending_and_writes_nothing(self):
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        moved = self.remote.with_name("away.git")
        self.remote.rename(moved)
        try:
            self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.PENDING)
        finally:
            moved.rename(self.remote)
        self.assertEqual((b.pending(), b.lease().holder), (0, "vadgr-win-01"))
        self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.CLAIMED)

    def test_claim_is_pending_while_the_remote_is_away(self):
        clock = FakeClock()
        self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01", retry_window_s=3, sleep=clock.sleep, monotonic=clock.monotonic)
        self.assertTrue(L.prepare_claim(b, expected_fencing=1))
        moved = self.remote.with_name("away.git")
        self.remote.rename(moved)
        try:
            self.assertIs(b.push(), PushOutcome.PENDING)
        finally:
            moved.rename(self.remote)


class RenewAndConductorRecordTests(RemoteCase):
    def test_holder_renews_and_may_act(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01")
        holder = L.HolderClock(480, clock.monotonic)
        self.assertFalse(holder.may_act())
        self.assertIs(L.renew(a, holder), L.RenewOutcome.RENEWED)
        self.assertTrue(holder.may_act())
        self.assertEqual(self.joined("probe").lease().sequence, 1)

    def test_renew_refuses_when_this_host_is_not_the_holder(self):
        clock = FakeClock()
        b = self.joined("vadgr-macos-01")
        self.assertIs(L.renew(b, L.HolderClock(480, clock.monotonic)), L.RenewOutcome.LOST)
        self.assertEqual(b.pending(), 0)

    def test_renew_after_a_takeover_is_lost(self):
        clock = FakeClock()
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.CLAIMED)
        holder = L.HolderClock(480, clock.monotonic)
        self.assertIs(L.renew(a, holder), L.RenewOutcome.LOST)
        self.assertFalse(holder.may_act())
        self.assertEqual(a.lease().holder, "vadgr-macos-01")

    def test_conductor_record_raises_the_sequence_in_the_same_commit(self):
        a = self.joined("vadgr-win-01")
        self.assertIs(L.conductor_record(a, "assignment", {"item": "i1"}), PushOutcome.PUSHED)
        probe = self.joined("probe")
        self.assertEqual(probe.lease().sequence, 1)
        self.assertEqual([r.kind for r in probe.records("vadgr-win-01")], ["assignment"])
        files = git(a.clone, "show", "--name-only", "--format=", "HEAD").stdout.split()
        self.assertEqual(sorted(files), ["hosts/vadgr-win-01/records.jsonl", "lease.json"])

    def test_conductor_record_refuses_a_plain_kind_and_a_non_holder(self):
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        with self.assertRaises(ValueError):
            L.write_conductor_record(a, "event", {})
        with self.assertRaises(L.NotHolder):
            L.write_conductor_record(b, "assignment", {})
        self.assertEqual(a.pending() + b.pending(), 0)

    def test_a_conductor_record_whose_lease_goes_at_the_push_says_so(self):
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        push = a.push

        def raced(**kw):
            self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.CLAIMED)
            return push(**kw)
        with mock.patch.object(a, "push", raced):
            self.assertIs(L.conductor_record(a, "assignment", {"item": "i1"}), PushOutcome.LEASE_LOST)
        self.assertEqual([r.kind for r in self.remote_records("vadgr-win-01")], [])

    def test_deposed_conductor_record_never_lands(self):
        a = self.joined("vadgr-win-01")
        b = self.joined("vadgr-macos-01")
        e1 = a.append("event", {"n": 1})
        L.write_conductor_record(a, "assignment", {"item": "i1"})
        self.assertTrue(L.write_renewal(a))
        e2 = a.append("event", {"n": 2})
        self.assertIs(L.claim(b, expected_fencing=1), L.ClaimOutcome.CLAIMED)
        self.assertIs(a.push(strict=True), PushOutcome.LEASE_LOST)
        self.assertEqual(a.pending(), 2)
        self.assertIs(a.push(), PushOutcome.PUSHED)
        remote = self.remote_records("vadgr-win-01")
        self.assertEqual([r.id for r in remote], [e1.id, e2.id])
        self.assertEqual(self.joined("probe").lease().holder, "vadgr-macos-01")


class ClockTests(unittest.TestCase):
    def test_an_observer_has_no_place_before_it_saw_a_lease(self):
        obs = L.LeaseObserver(900, FakeClock().monotonic)
        self.assertIsNone(obs.place())
        obs.observe(Lease("vadgr-win-01", 1, 0, 900))
        self.assertEqual(obs.place(), (1, 0))

    def test_observer_needs_a_full_window_of_silence(self):
        clock = FakeClock()
        obs = L.LeaseObserver(900, clock.monotonic)
        self.assertFalse(obs.expired())
        first = Lease("vadgr-win-01", 1, 0, 900)
        obs.observe(first)
        clock.now = 899
        obs.observe(first)
        self.assertFalse(obs.expired())
        clock.now = 900
        self.assertTrue(obs.expired())
        obs.observe(first.bumped())
        self.assertFalse(obs.expired())
        clock.now = 1799
        self.assertFalse(obs.expired())
        clock.now = 1800
        self.assertTrue(obs.expired())

    def test_what_was_never_seen_is_not_silent_however_long_the_machine_is_up(self):
        clock = FakeClock()
        clock.now = 500000
        obs = L.LeaseObserver(900, clock.monotonic)
        self.assertEqual((obs.silent(), obs.expired()), (0, False))
        obs.observe(Lease("vadgr-win-01", 1, 0, 900))
        clock.now += 2700
        self.assertEqual(obs.silent(), 3)
        obs.forget()
        self.assertEqual((obs.silent(), obs.expired()), (0, False))

    def test_holder_may_not_act_before_its_first_renewal_or_after_the_window(self):
        clock = FakeClock()
        holder = L.HolderClock(480, clock.monotonic)
        self.assertFalse(holder.may_act())
        holder.renewed()
        clock.now = 479
        self.assertTrue(holder.may_act())
        clock.now = 480
        self.assertFalse(holder.may_act())


if __name__ == "__main__":
    unittest.main()
