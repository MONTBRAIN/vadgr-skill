import json
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from tests.support import git
from tests.test_effects_run import HOST, REPO
from tests.test_supervisor_work import WorkCase

from effects import authority
from effects.kinds import Found
from fleet import keep
from ledger import lease as L
from supervisor.config import read_config

LINUX = "vadgr-linux-01"


class KeepCase(WorkCase):
    def setUp(self):
        super().setUp()
        code, got = self.open()
        self.assertEqual(code, 0, got)
        self.path, self.key, self.branch = Path(got["path"]), got["key"], got["branch"]
        git(self.path, "config", "core.autocrlf", "false")
        # The fork has what the upstream has, as a real one does.
        git(self.seed, "push", "-q", self.fork.as_uri(), "main")
        git(self.path, "fetch", "-q", "origin")

    def commit(self, name="a.txt", text="one\n"):
        (self.path / name).write_text(text, newline="\n")
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "feat: x")
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def lose(self):
        self.assign(host=LINUX, epoch=4, repos=(REPO, "ORG/docs"))

    def abandon(self):
        return self.call("abandon", "--key", self.key)

    def refs(self):
        rows = [line.split("\t") for line in git(self.tmp, "ls-remote", self.storage.as_uri()).stdout.splitlines()]
        return {ref: oid for oid, ref in rows if ref.startswith("refs/vadgr/archive/")}

    def kept(self, kind):
        return [r.body for r in self.mine.records(HOST) if r.kind == kind]


class AbandonTests(KeepCase):
    def test_the_work_of_a_lost_epoch_is_archived_with_what_was_not_committed(self):
        self.commit()
        (self.path / "b.txt").write_text("two\n", newline="\n")
        self.lose()
        code, got = self.abandon()
        self.assertEqual((code, got["state"]), (0, "abandoned"), got)
        name = f"refs/vadgr/archive/vadgr/item-1/{self.branch}/3/{HOST}"
        self.assertEqual(list(self.refs()), [name])
        for file, text in (("a.txt", "one\n"), ("b.txt", "two\n")):
            self.assertEqual(git(self.storage, "show", f"{name}:{file}").stdout, text)
        self.assertEqual(self.kept("abandoned"), [{"key": self.key, "ref": name, "commit": self.refs()[name]}])
        self.assertEqual((self.registered(), self.path.exists()), ([], False))

    def test_with_nothing_to_keep_it_is_closed(self):
        self.lose()
        self.assertEqual(self.abandon()[1]["state"], "abandoned")
        self.assertEqual((self.refs(), self.registered(), self.kept("abandoned")), ({}, [], [{"key": self.key, "ref": "", "commit": ""}]))

    def test_what_this_host_still_holds_is_not_abandoned(self):
        self.commit()
        self.assertEqual(self.abandon()[1]["state"], "refused")
        self.assertEqual((self.refs(), len(self.registered())), ({}, 1))

    def test_a_credential_stops_it_and_the_work_stays(self):
        self.commit("bad.txt", "ghp_" + "A1" * 18 + "\n")
        self.lose()
        code, got = self.abandon()
        self.assertEqual((code, got["state"], "ghp_" in got["why"]), (1, "refused", False))
        self.assertTrue(self.path.exists() and len(self.registered()) == 1)

    def test_a_store_that_does_not_answer_keeps_the_worktree(self):
        self.commit()
        self.lose()
        self.storage.rename(self.tmp / "away.git")
        self.assertEqual(self.abandon()[1]["state"], "refused")
        self.assertTrue(self.path.exists() and len(self.registered()) == 1)

    def test_a_ref_that_holds_something_else_is_not_taken_over(self):
        head = self.commit()
        self.lose()
        name = f"refs/vadgr/archive/vadgr/item-1/{self.branch}/3/{HOST}"
        other = git(self.path, "commit-tree", f"{head}^{{tree}}", "-m", "other").stdout.strip()
        git(self.path, "push", "-q", self.storage.as_uri(), f"{other}:{name}")
        self.assertEqual(self.abandon()[1]["state"], "refused")
        self.assertEqual(self.refs(), {name: other})
        self.assertTrue(self.path.exists())

    def test_a_retry_after_the_archive_was_pushed_and_nothing_recorded_finishes(self):
        # A power cut between the push of the archive and its record.
        from ledger.store import Ledger
        self.commit()
        self.lose()
        real, failed = Ledger.append, []

        def append(led, kind, body):
            if kind == "abandoned" and not failed:
                failed.append(kind)
                raise OSError("the power went")
            return real(led, kind, body)

        with mock.patch.object(Ledger, "append", append):
            self.assertNotEqual(self.abandon()[1]["state"], "abandoned")
        first = self.refs()
        self.assertEqual(len(first), 1)
        # The worktree may have changed since, so a new snapshot would be another commit.
        (self.path / "later.txt").write_text("written before the power went\n", newline="\n")
        code, got = self.abandon()
        self.assertEqual((code, got["state"]), (0, "abandoned"), got)
        self.assertEqual(self.refs(), first)
        self.assertEqual([b["commit"] for b in self.kept("abandoned")], list(first.values()))

    def test_a_retry_after_the_worktree_could_not_be_removed_finishes(self):
        # Windows refuses to remove a folder that a process still holds.
        from supervisor import work
        self.commit()
        self.lose()
        real, failed = work._git, []

        def git_(path, *args, **kw):
            if args[:2] == ("worktree", "remove") and not failed:
                failed.append(args)
                raise OSError("the folder is in use")
            return real(path, *args, **kw)

        with mock.patch.object(work, "_git", git_):
            self.abandon()
        code, got = self.abandon()
        self.assertEqual((code, got["state"]), (0, "abandoned"), got)
        self.assertEqual(len(self.kept("abandoned")), 1)
        self.assertEqual((self.registered(), self.path.exists()), ([], False))

    def test_under_halt_nothing_is_pushed(self):
        self.commit()
        self.lose()
        self.owner_writes("HALT", "", "stop all")
        self.assertEqual(self.abandon()[1]["state"], "refused")
        self.assertEqual(self.refs(), {})

    def test_the_list_names_what_is_lost(self):
        self.assertEqual([w["lost"] for w in self.call("list")[1]["worktrees"]], [False])
        self.lose()
        self.assertEqual([w["lost"] for w in self.call("list")[1]["worktrees"]], [True])

    def test_an_unreachable_ledger_calls_nothing_lost(self):
        self.lose()
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual([w["lost"] for w in self.call("list")[1]["worktrees"]], [None])


class PushedTests(KeepCase):
    """The branches that the host that is gone had pushed, kept by the conductor."""

    def setUp(self):
        super().setUp()
        self.head = self.commit()
        git(self.path, "push", "-q", "origin", f"HEAD:refs/heads/{self.branch}")
        self.config = read_config(self.home)

    def intent(self, host=None, branch=None, item="item-1", epoch=3):
        ledger = self.mine if host is None else self.joined(host)
        ledger.append("intent", {"key": "k", "kind": "push-branch", "fields": {"repo": REPO, "branch": branch or self.branch, "commit": self.head},
                                 "reason": "r", "claim": {"by": "assignment", "item": item, "epoch": epoch}})
        ledger.push()

    def records(self):
        view = self.view()
        view.refresh()
        return view.all_records()

    def step(self):
        return keep.branches(self.home, self.config, self.records())

    def test_each_one_is_kept_once_and_said(self):
        self.intent()
        self.lose()
        ((body, ref, commit),) = self.step()
        self.assertEqual(ref, f"refs/vadgr/archive/vadgr/item-1/{self.branch}/3/pushed/{HOST}")
        self.assertEqual((commit, self.refs()), (self.head, {ref: self.head}))
        L.conductor_record(self.mine, "judgement", body)
        self.assertEqual(self.step(), [])

    def gate(self, result, item="item-1", epoch=3, gate="clean-trees", ledger=None):
        ledger = ledger or self.mine
        ledger.append("gate", {"item": item, "epoch": epoch, "gate": gate, "head": self.head, "result": result, "why": ""})
        ledger.push()

    def test_one_that_its_own_host_may_not_delete_is_kept_once_its_gate_names_it(self):
        self.intent()
        other = self.joined(LINUX)                         # its records are read after or before, and never count
        for more in ({"item": "item-2"}, {"epoch": 2}, {"gate": "tracker"}, {"ledger": other}, {"item": ["item-1"]}):
            self.gate("refused", **more)
            self.assertEqual(self.step(), [], more)
        self.gate("pass")
        self.assertEqual(self.step(), [])
        self.gate("refused")
        self.gate("pass", ledger=other)
        self.gate("pass", epoch=2)
        ((body, _, commit),) = self.step()
        self.assertEqual((body["host"], commit), (HOST, self.head))

    def test_an_iteration_branch_is_kept_under_its_whole_name(self):
        git(self.path, "push", "-q", "origin", "HEAD:refs/heads/vadgr/1.14/item-1")
        self.intent(branch="vadgr/1.14/item-1")
        self.lose()
        ((body, ref, commit),) = self.step()
        self.assertEqual(ref, f"refs/vadgr/archive/vadgr/item-1/vadgr/1.14/item-1/3/pushed/{HOST}")
        self.assertEqual((commit, self.refs()), (self.head, {ref: self.head}))
        self.assertEqual(body, {"what": "archived", "item": "item-1", "host": HOST, "ref": ref, "commit": self.head})

    def test_the_push_gate_waits_for_the_same_pushes_that_are_kept(self):
        for branch in ("vadgr/1.14/item-1", "vadgr/1.14/design"):
            git(self.path, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        self.intent()
        self.intent(branch="vadgr/1.14/item-1")
        self.intent(branch="vadgr/1.14/design")
        self.intent(branch="vadgr/1.14/item-1", host="vadgr-macos-01")
        self.intent(branch="vadgr/1.14/item-1", epoch=2)
        self.intent(branch="vadgr/1.14/item-1", item="item-2")
        self.lose()
        kept = sorted(ref for _, ref, _ in self.step())
        records = self.records()
        waited = sorted(ref for branch in (self.branch, "vadgr/1.14/item-1", "vadgr/1.14/design")
                        for ref in authority.pushed_before(records, "item-1", 4, REPO, branch))
        self.assertEqual(waited, kept)
        self.assertEqual(len(kept), 3)

    def test_while_its_host_holds_the_item_nothing_is_kept(self):
        self.intent()
        self.assertEqual((self.step(), self.refs()), ([], {}))

    def test_a_branch_that_is_gone_is_said_once(self):
        self.intent()
        self.lose()
        git(self.fork, "update-ref", "-d", f"refs/heads/{self.branch}")
        ((body, ref, commit),) = self.step()
        self.assertEqual((commit, self.refs()), ("", {}))
        L.conductor_record(self.mine, "judgement", body)
        self.assertEqual(self.step(), [])

    def test_a_ref_that_holds_something_else_is_not_taken_over(self):
        self.intent()
        self.lose()
        name = f"refs/vadgr/archive/vadgr/item-1/{self.branch}/3/pushed/{HOST}"
        other = git(self.path, "commit-tree", f"{self.head}^{{tree}}", "-m", "other").stdout.strip()
        git(self.path, "push", "-q", self.storage.as_uri(), f"{other}:{name}")
        with self.assertRaises(Exception):
            self.step()
        self.assertEqual(self.refs(), {name: other})

    def test_a_push_that_is_not_of_the_epochs_own_host(self):
        self.intent(host="vadgr-macos-01")
        self.lose()
        self.assertEqual(self.step(), [])

    def test_a_fork_that_does_not_answer_says_nothing(self):
        self.intent()
        self.lose()
        self.fork.rename(self.tmp / "away.git")
        with self.assertRaises(Exception):
            self.step()
        self.assertEqual(self.refs(), {})

    def test_a_repository_that_this_host_does_not_have_is_left(self):
        self.mine.append("intent", {"key": "k2", "kind": "push-branch", "fields": {"repo": "ORG/other", "branch": "b", "commit": self.head},
                                    "reason": "r", "claim": {"by": "assignment", "item": "item-1", "epoch": 3}})
        self.mine.push()
        self.lose()
        self.assertEqual(self.step(), [])

    def test_a_branch_name_that_is_none_is_left(self):
        self.intent(branch="--upload-pack=x")
        self.lose()
        self.assertEqual(self.step(), [])


class InheritTests(KeepCase):
    def test_the_new_assignee_is_told_every_place_of_the_old_work(self):
        self.commit()
        (self.path / "b.txt").write_text("two\n", newline="\n")
        self.lose()
        self.abandon()
        L.conductor_record(self.mine, "judgement", {"what": "archived", "item": "item-1", "ref": "refs/vadgr/archive/x/pushed/y", "commit": "c" * 40,
                                                    "host": HOST})
        view = self.view()
        view.refresh()
        got = keep.inherited(view.all_records(), "item-1", 4)
        self.assertEqual([(g["what"], g["host"]) for g in got], [("archived", HOST), ("abandoned", HOST)])
        self.assertTrue(all(g["ref"].startswith("refs/vadgr/archive/") for g in got))

    def test_a_snapshot_of_the_host_that_is_gone(self):
        self.mine.append("snapshot", {"key": self.key, "slot": 0, "commit": "a" * 40, "parent": "b" * 40, "left_out": []})
        self.mine.append("snapshot", {"key": self.key, "slot": 1, "commit": "c" * 40, "parent": "b" * 40, "left_out": []})
        self.mine.append("snapshot", {"key": "vadgr/item-2/x/1", "slot": 0, "commit": "d" * 40, "parent": "b" * 40, "left_out": []})
        self.mine.push()
        self.lose()
        view = self.view()
        view.refresh()
        self.assertEqual([(g["what"], g["commit"], g["ref"]) for g in keep.inherited(view.all_records(), "item-1", 4)],
                         [("snapshot", "c" * 40, f"refs/vadgr/wip/{self.key}/{HOST}/1")])

    def test_a_branch_that_was_gone_is_no_place(self):
        L.conductor_record(self.mine, "judgement", {"what": "archived", "item": "item-1", "ref": "refs/x", "commit": "", "host": HOST})
        view = self.view()
        view.refresh()
        self.assertEqual(keep.inherited(view.all_records(), "item-1", 4), [])

    def test_the_present_epoch_inherits_nothing_of_itself(self):
        self.mine.append("snapshot", {"key": self.key, "slot": 0, "commit": "a" * 40, "parent": "b" * 40, "left_out": []})
        self.mine.push()
        view = self.view()
        view.refresh()
        self.assertEqual(keep.inherited(view.all_records(), "item-1", 3), [])

    def test_the_command(self):
        code, got = self.call("inherit", "--item", "item-1")
        self.assertEqual((code, got["state"], got["places"]), (0, "inherits", []))

    def test_an_assignment_that_cannot_be_read_makes_no_work_old(self):
        self.mine.append("snapshot", {"key": self.key, "slot": 0, "commit": "a" * 40, "parent": "b" * 40, "left_out": []})
        support.unreadable(self.mine, "assignment", {"item": "item-1", "host": HOST, "epoch": 99})
        self.assertEqual(self.call("inherit", "--item", "item-1")[1]["places"], [])


class OpenIntentTests(KeepCase):
    """An intent that a retired host left open is read, and never made."""

    def intent(self, key="k1", kind="comment", fields=None):
        self.other = getattr(self, "other", None) or self.joined(LINUX)
        self.other.append("intent", {"key": key, "kind": kind, "fields": fields or {"repo": REPO, "number": "5", "body": "b"}, "reason": "r",
                                     "claim": {"by": "assignment", "item": "item-1", "epoch": 1}})
        self.other.push()

    def settle(self, state="done", retired=True):
        self.asked = []

        def look(kind, fields):
            self.asked.append(kind)
            return Found(state, "detail")
        records = self.mine.records(HOST) + self.other.records(LINUX)
        return keep.intents(records, {LINUX} if retired else set(), look)

    def test_one_that_happened_and_one_that_did_not(self):
        self.intent()
        for state, want in (("done", "done"), ("absent", "void")):
            ((body,),) = [self.settle(state)]
            self.assertEqual((body["what"], body["key"], body["host"], body["result"]), ("reconciled", "k1", LINUX, want))

    def test_no_answer_settles_nothing(self):
        self.intent()
        self.assertEqual(self.settle("unknown"), [])

    def test_only_of_a_retired_host_and_only_once(self):
        self.intent()
        self.assertEqual(self.settle(retired=False), [])
        L.conductor_record(self.mine, "judgement", self.settle()[0])
        self.assertEqual(self.settle(), [])

    def test_one_that_it_completed_itself_is_settled(self):
        self.intent()
        self.other.append("completion", {"key": "k1", "result": "done", "detail": ""})
        self.other.push()
        self.assertEqual((self.settle(), self.asked), ([], []))

    def test_a_kind_that_nobody_knows_is_void_of_an_answer(self):
        self.intent(kind="launch")
        self.assertEqual(self.settle(), [])


if __name__ == "__main__":
    unittest.main()
