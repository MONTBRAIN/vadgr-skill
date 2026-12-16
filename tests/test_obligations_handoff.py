import contextlib
import hashlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.support import git
from tests.test_effects_run import HOST, OTHER, PLATFORM, REPO
from tests.test_gates_plan import TOKEN
from tests.test_obligations_owed import RaiseCase

from gates import findings as F
from gates import items, review
from ledger import lease as L
from ledger.records import Lease, Record
from ledger.store import Ledger
from obligations import carry, cells, handoff, named, owed
from supervisor import children
from supervisor import machine as M
from supervisor.loop import Supervisor
from supervisor.process import Clone, Config, write_config
from supervisor.sessions import Entry, Sessions
from supervisor.state import State
from verify.cells import ATTRIBUTES

MAC, WSL = "vadgr-macos-01", "vadgr-wsl-01"


class Other:
    """Another host: its own home, ledger clone, supervisor and product clone."""

    def __init__(self, case, host_id: str, platform: str):
        self.case, self.host, self.platform = case, host_id, platform
        self.home = case.tmp / f"home-{host_id}"
        self.home.mkdir()
        (self.home / "host.json").write_text(json.dumps({"schema": 1, "host_id": host_id}))
        self.ledger = Ledger(self.home / "ledger", host_id, case.remote_url, lock_path=self.home / "ledger.lock")
        self.ledger.create_or_join(Lease(HOST, 1, 0, 900))
        clone = self.home / "repos" / "vadgr"
        git(case.tmp, "clone", "-q", case.fork.as_uri(), str(clone))
        git(clone, "remote", "add", "upstream", case.upstream.as_uri())
        git(clone, "config", "core.autocrlf", "false")
        write_config(self.home, Config(case.remote_url, "control", [Clone("repos/vadgr", case.fork.as_uri(), case.upstream.as_uri())],
                                       "ORG/vadgr-docs", case.storage.as_uri()))
        self.supervisor = Supervisor(self.home, PLATFORM)
        case.assertTrue(self.supervisor.start())
        case.addCleanup(self.supervisor.close)
        Sessions(self.home, PLATFORM, self.supervisor.nonce, None)._add(
            Entry("main", TOKEN, M.boot_id(PLATFORM), self.supervisor.nonce, "t", id="1", process=M.Process.me(PLATFORM)))
        State(self.home).write_text("main-token", TOKEN)

    def call(self, module, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(cells, "host_platform", lambda: self.platform):
            code = module.main([*argv, "--nonce", self.supervisor.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def open(self):
        code, got = self.call(handoff, "list")
        self.case.assertEqual(code, 0, got)
        return got["open"]


class HandoffCase(RaiseCase):
    def setUp(self):
        super().setUp()
        self.publish()
        self.mac = Other(self, MAC, "macos")

    def publish(self):
        git(self.path, "push", "-q", "origin", f"HEAD:refs/heads/{HOST}/p")

    def mine_(self, module, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(cells, "host_platform", lambda: "windows"):
            code = module.main([*argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def request(self, what="code-review", host=MAC):
        return self.mine_(handoff, "request", "--key", self.key, "--what", what, "--host", host)

    def take(self, host=None):
        host = host or self.mac
        (row,) = [r for r in host.open() if r["what"] == "cells"]
        code, got = host.call(handoff, "open", "--id", row["id"])
        self.assertEqual((code, got["result"]), (0, "open"), got)
        return row, Path(got["path"])

    def run_part(self, row, part="A", result="pass", text="mac said 0\n"):
        folder = self.mac.home / "evidence" / "item-1"
        folder.mkdir(parents=True, exist_ok=True)
        ids = {"A": ("A1", "AW2"), "CU": ("CU-L1", "CU-L2a")}[part]
        (folder / f"{part}.txt").write_text(text, newline="\n")
        body = {i: {"result": result, "observed": "seen", "evidence": [f"{part}.txt"]} for i in ids}
        path = self.tmp / "results.json"
        path.write_text(json.dumps(body))
        return self.mac.call(cells, "record", "--id", row["id"], "--part", part, "--results", str(path))


class ListTests(HandoffCase):
    def test_what_this_host_owes_and_nothing_of_the_others(self):
        self.owes()
        (row,) = self.mac.open()
        self.assertEqual((row["what"], row["item"], row["head"], row["left"]), ("cells", "item-1", self.head, ["A", "CU"]))

    def test_the_newest_of_a_platform_counts(self):
        self.owes()
        first = self.mac.open()[0]["id"]
        self.head = self.write({"src/a.rs": "b"})
        self.publish()
        self.owes()
        (row,) = self.mac.open()
        self.assertEqual((row["head"], row["id"] != first), (self.head, True))

    def test_owing_nothing_is_not_listed(self):
        self.owes()
        rows = [r.body for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["platform"] == "macos"]
        self.mine.append("obligation", {**rows[0], "parts": []})
        self.mine.push()
        self.assertEqual(self.mac.open(), [])

    def test_an_earlier_epoch_asks_nothing(self):
        self.owes()
        self.assign(host="vadgr-linux-01", epoch=5)
        self.assertEqual(self.mac.open(), [])

    def test_a_record_of_a_host_that_is_not_the_assignee_asks_nothing(self):
        self.owes()
        body = [r.body for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["platform"] == "macos"][0]
        stranger = self.joined("vadgr-linux-01")
        stranger.append("obligation", {**body, "head": "f" * 40})
        stranger.push()
        self.assertEqual([r["head"] for r in self.mac.open()], [self.head])

    def test_what_passed_is_closed(self):
        self.owes()
        row, _ = self.take()
        for part in ("A", "CU"):
            self.assertEqual(self.run_part(row, part)[1]["result"], "pass")
        self.assertEqual(self.mac.open(), [])

    def test_what_failed_stays_open(self):
        self.owes()
        row, _ = self.take()
        self.assertEqual(self.run_part(row, result="fail")[1]["result"], "fail")
        (row,) = self.mac.open()
        self.assertEqual(row["left"], ["A", "CU"])

    def test_an_earlier_epoch_of_the_same_host_asks_nothing(self):
        self.owes()
        self.assign(epoch=5)
        self.assertEqual(self.mac.open(), [])

    def test_a_pass_under_another_definition_of_a_cell_answers_nothing(self):
        # A runbook outside the qualified head may change a cell, and the obligation names
        # the definitions that it asks for.
        from ledger.records import Record
        head = "a" * 40
        ask = {"item": "item-9", "epoch": 4, "head": head, "qualified": "q", "what": "cells", "host": MAC, "platform": "macos",
               "parts": ["A"], "why": "x", "repo": "ORG/vadgr", "branch": "b/p", "definitions": {"A": {"A1": "new"}}}
        cell = {"item": "item-9", "epoch": 4, "platform": "macos", "head": head, "qualified": "q", "part": "A", "result": "pass",
                "cells": {"A1": {"result": "pass"}}, "definitions": {"A1": "old"}}
        rows = [("x", "assignment", {"item": "item-9", "epoch": 4, "host": HOST}), (HOST, "obligation", ask), (MAC, "cell", cell)]
        records = [Record(id=str(n), host=h, kind=k, at=f"2026-12-04T00:00:0{n}Z", body=b) for n, (h, k, b) in enumerate(rows)]
        self.assertEqual([a.left for a in named.named(records, MAC)], [["A"]])
        same = [*records[:2], Record(id="9", host=MAC, kind="cell", at="2026-12-04T00:00:09Z", body={**cell, "definitions": {"A1": "new"}})]
        self.assertEqual([a.left for a in named.named(same, MAC)], [[]])

    def test_reassignments_are_ordered_by_the_lease_and_not_by_a_clock(self):
        # The new conductor's clock may be behind the old one's.
        from ledger.records import Record
        ask = {"item": "item-9", "epoch": 4, "head": "a" * 40, "qualified": "q", "what": "code-review", "host": "vadgr-gone-01",
               "repo": "ORG/vadgr", "branch": "b/p"}
        first = Record(id="o", host=HOST, kind="request", at="2026-12-04T00:00:00Z", body=ask)
        rows = [Record(id="a", host="x", kind="assignment", at="2026-12-04T00:00:00Z", body={"item": "item-9", "epoch": 4, "host": HOST}), first]

        def moved(n, to, at, lease):
            return Record(id=n, host=n, kind="judgement", at=at, body={"what": "reassign", "id": named.name_of(first), "host": to,
                                                                      "item": "item-9", "lease": lease})
        late_clock = moved("old", MAC, "2026-12-04T10:00:00Z", [1, 5])
        early_clock = moved("new", WSL, "2026-12-04T09:00:00Z", [2, 1])
        for records in ([*rows, late_clock, early_clock], [*rows, early_clock, late_clock]):
            self.assertEqual([a.body["what"] for a in named.named(records, WSL)], ["code-review"])
            self.assertEqual(named.named(records, MAC), [])

    def test_a_newer_ask_to_another_host_ends_the_older_one(self):
        # Two hosts must not work one item: the newest ask of a place counts, whoever it went to.
        from ledger.records import Record
        base = {"item": "item-9", "epoch": 4, "qualified": "q", "repo": "ORG/vadgr", "branch": "b/p", "why": "x"}
        assigned = Record(id="a", host="x", kind="assignment", at="2026-12-04T00:00:00Z", body={"item": "item-9", "epoch": 4, "host": HOST})
        for kind, what, extra in (("obligation", "cells", {"platform": "macos", "parts": ["A"]}),):
            older = Record(id="1", host=HOST, kind=kind, at="2026-12-04T00:00:01Z", body={**base, **extra, "what": what, "head": "a" * 40, "host": MAC})
            newer = Record(id="2", host=HOST, kind=kind, at="2026-12-04T00:00:02Z", body={**base, **extra, "what": what, "head": "b" * 40, "host": WSL})
            records = [assigned, older, newer]
            self.assertEqual(named.named(records, MAC), [], kind)
            self.assertEqual([a.body["head"] for a in named.named(records, WSL)], ["b" * 40], kind)
            # A reassignment moves the older one, and the newer one still ends it.
            moved = Record(id="m", host="c", kind="judgement", at="2026-12-04T00:00:03Z",
                           body={"what": "reassign", "id": named.name_of(older), "host": "vadgr-linux-01", "item": "item-9", "lease": [1, 1]})
            self.assertEqual(named.named([*records, moved], "vadgr-linux-01"), [], kind)

    def test_an_obligation_to_another_host_that_cannot_be_read_asks_nothing(self):
        from ledger.records import Record
        good = {"item": "item-9", "epoch": 4, "qualified": "q", "repo": "ORG/vadgr", "branch": "b/p", "why": "x", "what": "cells",
                "platform": "macos", "parts": ["A"], "head": "a" * 40, "host": MAC}
        records = [Record(id="a", host="x", kind="assignment", at="2026-12-04T00:00:00Z", body={"item": "item-9", "epoch": 4, "host": HOST}),
                   Record(id="1", host=HOST, kind="obligation", at="2026-12-04T00:00:01Z", body=good),
                   Record(id="2", host=HOST, kind="obligation", at="2026-12-04T00:00:02Z", body={**good, "host": WSL, "head": "short"})]
        self.assertEqual([a.body["head"] for a in named.named(records, MAC)], ["a" * 40])
        with self.assertRaises(ValueError):
            named.named(records, WSL)

    def test_closing_passes_asked_of_two_hosts_are_both_open(self):
        # Three closing passes may run on up to three machines, so a request ends no other host's.
        from ledger.records import Record
        base = {"item": "item-9", "epoch": 4, "qualified": "q", "repo": "ORG/vadgr", "branch": "b/p", "what": "closing", "head": "a" * 40}
        records = [Record(id="a", host="x", kind="assignment", at="2026-12-04T00:00:00Z", body={"item": "item-9", "epoch": 4, "host": HOST}),
                   Record(id="1", host=HOST, kind="request", at="2026-12-04T00:00:01Z", body={**base, "host": MAC}),
                   Record(id="2", host=HOST, kind="request", at="2026-12-04T00:00:02Z", body={**base, "host": WSL})]
        self.assertEqual([len(named.named(records, h)) for h in (MAC, WSL)], [1, 1])

    def test_a_conductor_record_carries_its_place_in_the_lease(self):
        from ledger import lease as L
        L.conductor_record(self.mine, "judgement", {"what": "x"})
        L.conductor_record(self.mine, "judgement", {"what": "y"})
        places = [r.body["lease"] for r in self.mine.records(HOST) if r.kind == "judgement"]
        self.assertEqual(len(places), 2)
        self.assertLess(places[0], places[1])

    def test_an_obligation_of_no_platform_or_no_parts_is_an_error(self):
        self.owes()
        body = [r.body for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["platform"] == "macos"][0]
        for change in ({"platform": "bsd"}, {"parts": "A"}):
            self.mine.append("obligation", {**body, **change})
            self.mine.push()
            self.assertEqual(self.mac.call(handoff, "list")[1]["why"], "an obligation cannot be read")

    def test_one_that_cannot_be_read_is_an_error(self):
        self.mine.append("obligation", {"item": "item-1", "host": MAC, "epoch": 4})
        self.mine.push()
        self.assertEqual(self.mac.call(handoff, "list")[1]["why"], "a request to a host cannot be read")


class OpenTests(HandoffCase):
    def test_exactly_that_head_from_the_fork(self):
        self.owes()
        row, path = self.take()
        self.assertEqual(git(path, "rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertTrue(path.is_relative_to(self.mac.home))
        self.assertEqual((path / "src" / "a.rs").read_text(), "a")

    def test_a_clone_with_the_refs_of_an_older_skill_opens_too_and_keeps_no_more(self):
        self.owes()
        clone = self.mac.home / "repos" / "vadgr"
        for name in ("refs/vadgr-work/asked", "refs/vadgr-work/asked-base"):
            git(clone, "update-ref", name, self.head)
        self.take()
        refs = git(clone, "for-each-ref", "--format=%(refname)", "refs/vadgr-work/").stdout.split()
        self.assertEqual(sorted(refs), ["refs/vadgr-work/asked", "refs/vadgr-work/asked-base"])

    def test_two_opens_of_one_head_use_refs_of_their_own(self):
        self.owes()
        row = self.mac.open()[0]
        made = []
        real = handoff.gitcmd.run

        def run(where, *args, **kw):
            made.extend(a.rpartition(":")[2] for a in args if isinstance(a, str) and ":refs/vadgr-work/" in a)
            return real(where, *args, **kw)

        with mock.patch.object(handoff.gitcmd, "run", run):
            for _ in range(2):
                self.assertEqual(self.mac.call(handoff, "open", "--id", row["id"])[1]["result"], "open")
        self.assertEqual(len(made), 4)
        self.assertEqual(len(set(made)), 4, made)

    def test_a_head_that_the_branch_does_not_hold(self):
        self.owes()
        row = self.mac.open()[0]
        git(self.path, "push", "-q", "-f", "origin", f"HEAD^:refs/heads/{HOST}/p")
        self.assertEqual(self.mac.call(handoff, "open", "--id", row["id"])[1]["result"], "error")

    def test_a_branch_that_went_on_still_holds_it(self):
        self.owes()
        row = self.mac.open()[0]
        self.write({"more.txt": "x"})
        self.publish()
        code, got = self.mac.call(handoff, "open", "--id", row["id"])
        self.assertEqual((code, git(Path(got["path"]), "rev-parse", "HEAD").stdout.strip()), (0, self.head))

    def test_one_that_is_not_this_hosts_or_not_there(self):
        self.owes()
        theirs = named.name_of([r for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["platform"] == "linux"][0])
        for name in (theirs, "0" * 12, "x"):
            self.assertEqual(self.mac.call(handoff, "open", "--id", name)[1]["result"], "error", name)

    def test_a_branch_name_that_is_none(self):
        self.owes()
        body = [r.body for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["platform"] == "macos"][0]
        self.mine.append("obligation", {**body, "branch": "--upload-pack=x"})
        self.mine.push()
        self.assertEqual(self.mac.call(handoff, "list")[1]["result"], "error")


class RecordTests(HandoffCase):
    def test_the_result_is_this_hosts_and_the_evidence_is_in_the_store(self):
        self.owes()
        row, _ = self.take()
        code, got = self.run_part(row)
        self.assertEqual((code, got["result"]), (0, "pass"), got)
        (one,) = [r.body for r in self.mac.ledger.records(MAC) if r.kind == "cell"]
        self.assertEqual((one["platform"], one["head"], one["part"], one["epoch"]), ("macos", self.head, "A", 4))
        refs = git(self.tmp, "ls-remote", self.storage.as_uri()).stdout
        self.assertIn(f"refs/vadgr/evidence/item-1/{MAC}/A", refs)

    def test_a_platform_that_the_obligation_does_not_name(self):
        self.owes()
        row, _ = self.take()
        self.mac.platform = "linux"
        self.assertEqual(self.run_part(row)[1]["result"], "error")

    def test_a_part_that_is_not_owed(self):
        self.owes()
        body = [r.body for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["platform"] == "macos"][0]
        self.mine.append("obligation", {**body, "parts": ["CU"]})
        self.mine.push()
        row, _ = self.take()
        self.assertEqual(self.run_part(row, "A")[1]["result"], "error")

    def test_a_store_that_refuses_records_nothing(self):
        self.owes()
        row, _ = self.take()
        self.storage.rename(self.tmp / "away.git")
        self.assertEqual(self.run_part(row)[1]["result"], "error")
        self.assertEqual([r for r in self.mac.ledger.records(MAC) if r.kind == "cell"], [])

    def test_nothing_goes_to_the_store_under_halt(self):
        self.owes()
        row, _ = self.take()
        self.owner_writes("HALT", "", "stop all")
        got = self.run_part(row)[1]
        self.assertEqual((got["result"], "stop all" in got["why"]), ("error", True), got)
        self.assertNotIn("evidence", git(self.tmp, "ls-remote", self.storage.as_uri()).stdout)
        self.owner_writes("HALT", None, "go on")
        self.assertEqual(self.run_part(row)[1]["result"], "pass")

    def test_the_evidence_of_the_assignee_is_in_the_store_too(self):
        """Another host can take the item over, and then it collects what this one recorded."""
        path = self.home / "evidence" / "item-1"
        path.mkdir(parents=True)
        (path / "x.txt").write_text("x")
        results = self.tmp / "r.json"
        results.write_text(json.dumps({i: {"result": "pass", "observed": "x", "evidence": ["x.txt"]} for i in ("A1", "AW2")}))
        self.assertEqual(self.mine_(cells, "record", "--key", self.key, "--part", "A", "--results", str(results))[1]["result"], "pass")
        self.assertIn("refs/vadgr/evidence/item-1/", git(self.tmp, "ls-remote", self.storage.as_uri()).stdout)


class CollectTests(HandoffCase):
    def done(self, text="mac said 0\n"):
        self.owes()
        row, _ = self.take()
        self.run_part(row, text=text)

    def collect(self):
        return self.mine_(handoff, "collect", "--key", self.key)

    def test_each_file_arrives_with_its_hash(self):
        self.done()
        code, got = self.collect()
        self.assertEqual((code, got["result"]), (0, "done"), got)
        path = self.home / "evidence" / "item-1" / MAC / "A" / "A.txt"
        self.assertEqual(path.read_bytes(), b"mac said 0\n")
        self.assertEqual(got["files"], [str(path)])

    def test_a_file_whose_hash_is_another_is_refused(self):
        self.done()
        carry.push(self.storage.as_uri(), self.tmp / "evil.git", "item-1", MAC, "A", self.evil(), ["A.txt"])
        got = self.collect()[1]
        self.assertEqual((got["result"], "A.txt" in got["why"]), ("error", True))
        self.assertFalse((self.home / "evidence" / "item-1" / MAC).exists())

    def evil(self):
        folder = self.tmp / "evil"
        folder.mkdir()
        (folder / "A.txt").write_text("another")
        return folder

    def test_a_ref_that_is_gone_is_an_error(self):
        self.done()
        git(self.storage, "update-ref", "-d", f"refs/vadgr/evidence/item-1/{MAC}/A")
        self.assertEqual(self.collect()[1]["result"], "error")

    def test_bytes_are_kept_as_they_are(self):
        self.done(text="one\r\ntwo\r\n")
        self.assertEqual(self.collect()[1]["result"], "done")
        self.assertEqual((self.home / "evidence" / "item-1" / MAC / "A" / "A.txt").read_bytes(), b"one\r\ntwo\r\n")

    def test_this_hosts_own_results_are_not_collected(self):
        self.done()
        rows = [r.body for r in self.mac.ledger.records(MAC) if r.kind == "cell"]
        self.mine.append("cell", {**rows[0], "platform": "windows"})
        self.mine.push()
        code, got = self.collect()
        self.assertEqual((code, len(got["files"])), (0, 1), got)

    def test_no_filter_of_a_configuration_changes_the_bytes(self):
        scratch = self.mac.home / "carry.git"
        git(self.tmp, "init", "-q", "--bare", str(scratch))
        git(scratch, "config", "core.autocrlf", "true")
        self.test_bytes_are_kept_as_they_are()

    def test_a_name_that_makes_no_ref(self):
        for names in (("item/1", MAC, "A"), ("item-1", "..", "A"), ("item-1", MAC, "A.lock"), ("", MAC, "A"), ("item-1", MAC, "A*")):
            with self.assertRaises(ValueError):
                carry.ref(*names)

    def forged(self, name):
        """The other host names a file of its own choosing, and the store holds it."""
        data = b"forged"
        (body,) = [r.body for r in self.mac.ledger.records(MAC) if r.kind == "cell"][-1:]
        body = json.loads(json.dumps(body))
        for row in body["cells"].values():
            row["evidence"] = [{"name": name, "sha256": hashlib.sha256(data).hexdigest()}]
        self.mac.ledger.append("cell", body)
        self.mac.ledger.push()
        return mock.patch.object(carry, "fetch", lambda *a: {name: data})

    def test_a_name_that_leaves_the_folder_or_that_a_platform_cannot_write_is_refused(self):
        self.done()
        for name in ("../../../../outside.txt", "/abs.txt", "a:b.txt", "a\\b.txt", "a b.txt", "A.txt/"):
            with self.forged(name):
                got = self.collect()[1]
            self.assertEqual(got["result"], "error", name)
            self.assertFalse((self.home / "outside.txt").exists(), name)
            self.assertFalse((self.home / "evidence" / "item-1").exists(), name)

    def test_a_name_that_ends_as_a_staged_name_keeps_its_own_bytes(self):
        self.done()
        files = {"A.txt.partial": b"one", "A.txt": b"two"}
        (body,) = [r.body for r in self.mac.ledger.records(MAC) if r.kind == "cell"][-1:]
        body = json.loads(json.dumps(body))
        rows = list(body["cells"].values())
        rows[0]["evidence"] = [{"name": n, "sha256": hashlib.sha256(d).hexdigest()} for n, d in files.items()]
        for row in rows[1:]:
            row["evidence"] = []
        self.mac.ledger.append("cell", body)
        self.mac.ledger.push()
        with mock.patch.object(carry, "fetch", lambda *a: files):
            self.assertEqual(self.collect()[1]["result"], "done")
        folder = self.home / "evidence" / "item-1" / MAC / "A"
        for name, data in files.items():
            self.assertEqual((folder / name).read_bytes(), data, name)

    def test_two_names_that_differ_only_in_case_are_refused(self):
        # Windows and macOS write them as one file.
        self.done()
        files = {"Log.txt": b"one", "log.txt": b"two"}
        (body,) = [r.body for r in self.mac.ledger.records(MAC) if r.kind == "cell"][-1:]
        body = json.loads(json.dumps(body))
        rows = list(body["cells"].values())
        rows[0]["evidence"] = [{"name": n, "sha256": hashlib.sha256(d).hexdigest()} for n, d in files.items()]
        for row in rows[1:]:
            row["evidence"] = []
        self.mac.ledger.append("cell", body)
        self.mac.ledger.push()
        with mock.patch.object(carry, "fetch", lambda *a: files):
            self.assertEqual(self.collect()[1]["result"], "error")
        self.assertFalse((self.home / "evidence" / "item-1" / MAC).exists())

    def test_a_name_given_twice_or_in_another_case_is_one_file_twice(self):
        # Windows resolves a.txt and A.txt to one name, so the same name twice is refused too.
        for names, want in ((["a.txt", "b.txt"], None), (["a.txt", "A.txt"], "A.txt"), (["a.txt", "a.txt"], "a.txt"),
                            (["h/A/a.txt", "h/B/a.txt"], None)):
            self.assertEqual(carry.case_clash(names), want, names)

    def test_another_head_is_not_collected(self):
        self.done()
        self.write({"src/a.rs": "b"})
        self.assertEqual(self.collect()[1]["files"], [])

    # The folder's top is the top of its folder in the documents, where the gates require it.
    def test_the_folder_gets_its_gitattributes_at_its_top(self):
        self.done()
        code, got = self.collect()
        self.assertEqual((code, got["result"]), (0, "done"), got)
        self.assertEqual((self.home / "evidence" / "item-1" / ".gitattributes").read_bytes(), ATTRIBUTES)
        self.assertEqual(got["files"], [str(self.home / "evidence" / "item-1" / MAC / "A" / "A.txt")])

    def test_a_folder_that_holds_files_gets_it_too_and_other_bytes_are_replaced(self):
        self.done()
        folder = self.home / "evidence" / "item-1"
        folder.mkdir(parents=True)
        (folder / "own.txt").write_bytes(b"windows said 0\n")
        (folder / ".gitattributes").write_bytes(b"* text\n")
        self.assertEqual(self.collect()[1]["result"], "done")
        self.assertEqual((folder / ".gitattributes").read_bytes(), ATTRIBUTES)
        self.assertEqual((folder / "own.txt").read_bytes(), b"windows said 0\n")

    def test_it_is_written_when_no_host_has_a_file_of_this_head(self):
        self.done()
        self.write({"src/a.rs": "b"})
        self.assertEqual(self.collect()[1]["files"], [])
        self.assertEqual((self.home / "evidence" / "item-1" / ".gitattributes").read_bytes(), ATTRIBUTES)

    def test_a_refusal_places_no_gitattributes(self):
        self.done()
        carry.push(self.storage.as_uri(), self.tmp / "evil.git", "item-1", MAC, "A", self.evil(), ["A.txt"])
        self.assertEqual(self.collect()[1]["result"], "error")
        self.assertFalse((self.home / "evidence" / "item-1" / ".gitattributes").exists())

    def test_it_is_staged_with_the_files_so_one_failed_write_places_none(self):
        self.done()
        folder, real = self.home / "evidence" / "item-1", Path.write_bytes
        for name in (".gitattributes", "A.txt"):
            def failing(path, data, name=name):
                if path.name == name:
                    raise OSError(f"{name}: no space left on the device")
                return real(path, data)
            with mock.patch.object(Path, "write_bytes", failing):
                got = self.collect()[1]
            self.assertEqual(got["result"], "error", name)
            self.assertFalse((folder / MAC).exists(), name)
            self.assertFalse((folder / ".gitattributes").exists(), name)

    def test_no_recorded_name_can_be_the_gitattributes(self):
        self.assertFalse(carry.portable(".gitattributes"))
        self.done()
        with self.forged(".gitattributes"):
            got = self.collect()[1]
        self.assertEqual(got["result"], "error")
        self.assertFalse((self.home / "evidence" / "item-1").exists())


class RequestTests(HandoffCase):
    def test_a_review_is_asked_of_a_host_of_another_machine(self):
        for host, ok in ((MAC, True), (WSL, False), ("vadgr-linux-01", False), (HOST, False), ("vadgr-none-01", False)):
            self.assertEqual(self.request(host=host)[1]["result"], "done" if ok else "error", host)
        (row,) = self.mac.open()
        self.assertEqual((row["what"], row["head"]), ("code-review", self.head))

    def test_closing_passes_may_be_asked_of_any_host_of_the_map(self):
        for host, ok in ((MAC, True), (HOST, True), ("vadgr-none-01", False)):
            self.assertEqual(self.request("closing", host)[1]["result"], "done" if ok else "error", host)

    def approval(self):
        return self.mine_(handoff, "request", "--key", self.key, "--what", "approval")

    def test_the_conductor_approves_the_exclusions_of_an_item_that_another_host_holds(self):
        L.claim(self.mac.ledger, 1)                                          # the item stays with the host that asks
        self.assertEqual(self.approval()[1]["result"], "done")
        (row,) = self.mac.open()
        self.assertEqual((row["what"], sorted(row["left"])), ("approval", ["linux CU", "windows CU", "wsl CU"]))
        self.assertIn(["CU", "wsl", "it has no window"], row["exclusions"])
        def approve(where, part, platform, call=self.mac.call):
            return call(cells, "approve", "--id", where, "--part", part, "--platform", platform)[1]
        self.results = self.mac.home / "results.json"
        self.results.write_text("{}")
        got = self.mac.call(cells, "record", "--id", row["id"], "--part", "CU", "--results", str(self.results))[1]
        self.assertIn("was not asked for that", got["why"])
        for wrong in (("none", "CU", "wsl"), (row["id"], "A", "wsl"), (row["id"], "CU", "macos")):
            self.assertEqual(approve(*wrong)["result"], "error", wrong)
        self.assertEqual(approve(row["id"], "CU", "wsl")["result"], "done")
        (left,) = self.mac.open()
        self.assertEqual(sorted(left["left"]), ["linux CU", "windows CU"])
        for platform in ("linux", "windows"):
            self.assertEqual(approve(row["id"], "CU", platform)["result"], "done")
        self.assertEqual(self.mac.open(), [])
        self.assertIn("has its answer", self.approval()[1]["why"])                 # there is nothing more to ask
        why = self.mine_(cells, "every-platform", "--key", self.key)[1]["why"]
        self.assertTrue(why.startswith("not passed on this head"), why)

    def test_an_exclusion_that_is_not_true_is_a_finding_for_the_holder(self):
        def refuse(*more, call=self.mine_):
            return call(cells, "refuse", "--id", row["id"], "--part", "CU", "--platform", "wsl", *more)[1]
        self.approval()
        (row,) = [r for r in self.mine_(handoff, "list")[1]["open"] if r["what"] == "approval"]
        self.assertIn("say why", refuse("--why", " ")["why"])
        with mock.patch.object(cells, "conducts", lambda desk: False):
            self.assertIn("conductor", refuse("--why", "it has one")["why"])
        self.assertEqual(refuse("--why", "this WSL has a window")["result"], "done")
        (found,) = F.open_ones(self.mine.records(HOST), "item-1")
        self.assertEqual((found["gate"], found["title"], found["detail"]), ("approval", "Part CU is not excluded for wsl", "this WSL has a window"))
        (row,) = [r for r in self.mine_(handoff, "list")[1]["open"] if r["what"] == "approval"]
        self.assertEqual(sorted(row["left"]), ["linux CU", "windows CU"])          # it has its answer
        got = self.mine_(review, "close", "--key", self.key, "--finding", found["finding"], "--reply", "it has none")[1]
        self.assertEqual((got["result"], "give the fix" in got["why"]), ("error", True), got)
        for platform in ("linux", "windows"):
            self.mine_(cells, "approve", "--id", row["id"], "--part", "CU", "--platform", platform)
        self.assertIn("has its answer", self.approval()[1]["why"])
        # Another reason in the matrix is another exclusion, so it can be asked for.
        book = self.path / f"E2E/{self.minor}/e2e.md"
        self.write({f"E2E/{self.minor}/e2e.md": book.read_text(encoding="utf-8").replace("it has no window", "its window is the one of Windows")})
        self.publish()
        self.assertEqual(self.approval()[1]["result"], "done")
        (row,) = [r for r in self.mine_(handoff, "list")[1]["open"] if r["what"] == "approval"]
        self.assertEqual(row["exclusions"], [["CU", "wsl", "its window is the one of Windows"]])

    def test_exclusions_that_nobody_can_read_are_an_error(self):
        body = {"item": "item-1", "epoch": 4, "head": self.head, "qualified": "q", "what": "approval", "host": HOST, "repo": REPO, "branch": "b"}
        for given in ("all", ["CU"], [["CU", "wsl"]], [["CU", "wsl", 1]], [["CU", "wsl", "it has no window", "x"]]):
            with self.assertRaisesRegex(ValueError, "to approve", msg=given):
                named.whole(Record(id="1", host=HOST, kind="request", at="2026-12-04T00:00:00Z", body={**body, "exclusions": given}))

    def test_a_finding_that_names_no_exclusion_answers_none(self):
        for given in ("all", None, [["CU"], {"wsl": 1}]):
            got = named.answered([Record(id="1", host=HOST, kind="finding", at="2026-12-04T00:00:00Z", body={"item": "item-1", "exclusion": given})], "item-1")
            self.assertFalse(("CU", "wsl", "it has no window") in got, given)

    def test_a_host_that_does_not_conduct_any_more_approves_nothing(self):
        self.approval()
        (row,) = [r for r in self.mine_(handoff, "list")[1]["open"] if r["what"] == "approval"]
        L.claim(self.mac.ledger, 1)
        got = self.mine_(cells, "approve", "--id", row["id"], "--part", "CU", "--platform", "wsl")[1]
        self.assertEqual((got["result"], "conductor" in got["why"]), ("error", True), got)

    def test_a_head_that_is_not_pushed_cannot_be_asked_for(self):
        self.write({"src/a.rs": "b"})
        self.assertEqual(self.request()[1]["result"], "error")

    def test_the_review_of_another_host_counts_for_the_item(self):
        self.request()
        (row,) = self.mac.open()
        code, got = self.mac.call(review, "ask", "--gate", "code-review", "--id", row["id"], "--duration", "600")
        self.assertEqual((code, got["result"]), (0, "asked"), got)
        rid, state, child = got["review"], State(self.mac.home), "c" * 32
        self.assertIn(self.head, state.read(f"{children.REQUESTS}/{rid}")["brief"])
        state.write(f"{children.ANSWERS}/{rid}", {"schema": 1, "state": "started", "why": "", "token": child})
        state.write_text(f"{children.FINDINGS}/{child}", json.dumps({
            "schema": 1, "head": self.head, "answers": {n: "I read it." for n in review.questions("code-review")}, "findings": []}))
        state.write(f"{children.OUTCOMES}/{child}", {"schema": 1, "state": "ended", "models": ["claude-fable-5-2"]})
        self.assertEqual(self.mac.call(review, "take", "--review", rid)[1]["result"], "pass")
        (one,) = [r.body for r in self.mac.ledger.records(MAC) if r.kind == "gate"]
        self.assertEqual((one["gate"], one["head"], one["epoch"]), ("code-review", self.head, 4))
        self.assertEqual(self.mac.open(), [])

    def test_another_gate_or_another_head_answers_no_review(self):
        self.request()
        model = {"model": "claude-fable-5-2"}
        for body in ({"gate": "ci", "head": self.head, **model}, {"gate": "code-review", "head": "f" * 40, **model},
                     {"gate": "code-review", "head": self.head}, {"gate": "code-review", "head": self.head, "model": "claude-opus-5-5"}):
            self.mac.ledger.append("gate", {"item": "item-1", "epoch": 4, "result": "pass", "why": "", **body})
        self.mac.ledger.push()
        self.assertEqual([r["what"] for r in self.mac.open()], ["code-review"])

    def test_a_review_of_an_earlier_epoch_answers_no_request_of_a_later_one(self):
        from ledger.records import Record
        head = "a" * 40
        ask = {"item": "item-9", "head": head, "qualified": "q", "what": "code-review", "host": MAC, "repo": "ORG/vadgr", "branch": "b/p"}
        rows = [("x", "assignment", {"item": "item-9", "epoch": 4, "host": HOST}), (HOST, "request", {**ask, "epoch": 4}),
                (MAC, "gate", {"item": "item-9", "epoch": 4, "gate": "code-review", "head": head, "result": "pass", "why": ""}),
                ("x", "assignment", {"item": "item-9", "epoch": 5, "host": OTHER}), (OTHER, "request", {**ask, "epoch": 5})]
        records = [Record(id=str(n), host=h, kind=k, at=f"2026-12-04T00:00:0{n}Z", body=b) for n, (h, k, b) in enumerate(rows)]
        self.assertEqual([a.left for a in named.named(records, MAC)], [["code-review"]])

    def test_a_review_that_the_host_was_not_asked_for(self):
        self.owes()
        (row,) = self.mac.open()
        self.assertEqual(self.mac.call(review, "ask", "--gate", "code-review", "--id", row["id"], "--duration", "600")[1]["result"], "error")

    def test_a_review_whose_request_was_withdrawn_is_not_taken(self):
        self.request()
        (row,) = self.mac.open()
        rid = self.mac.call(review, "ask", "--gate", "code-review", "--id", row["id"], "--duration", "600")[1]["review"]
        self.assign(host="vadgr-linux-01", epoch=5)
        self.assertEqual(self.mac.call(review, "take", "--review", rid)[1]["result"], "live")
        state, child = State(self.mac.home), "c" * 32
        state.write(f"{children.ANSWERS}/{rid}", {"schema": 1, "state": "started", "why": "", "token": child})
        state.write(f"{children.OUTCOMES}/{child}", {"schema": 1, "state": "ended", "models": ["claude-fable-5-2"]})
        self.assertEqual(self.mac.call(review, "take", "--review", rid)[1]["result"], "error")


if __name__ == "__main__":
    unittest.main()
