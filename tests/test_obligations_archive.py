import hashlib
import json
import os
import shutil
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests import support
from tests.control_support import VERSION_ONE
from tests.test_effects_run import HOST
from tests.test_obligations_handoff import WSL, HandoffCase, Other

from commands import shelf
from commands.probes import Call
from commands.view import LedgerView
from ledger import lease as L
from ledger.records import Record
from obligations import archive, cells, heads
from obligations.named import name_of, named
from supervisor import blocked
from verify import cells as rules

LINUX, SPARE = "vadgr-linux-01", "vadgr-linux-02"
BUILD = ("import os, sys\n"
         "if os.path.exists('E2E') or os.path.exists('.git'): sys.exit(3)\n"
         "if any(k in os.environ for k in ('GH_TOKEN', 'ANTHROPIC_API_KEY')) or not os.environ.get('TMPDIR'): sys.exit(4)\n"
         "if os.path.exists('broken'): sys.exit(5)\n"
         "os.makedirs('out')\n"
         "open('out/vadgr-' + sys.argv[1] + '.tar.gz', 'wb').write(b'archive of ' + open('src/a.rs', 'rb').read())\n")


class ArchiveCase(HandoffCase):
    def setUp(self):
        super().setUp()
        self.linux, self.wsl = Other(self, LINUX, "linux"), Other(self, WSL, "wsl")
        patch = mock.patch.dict(archive.PRODUCERS, {"vadgr": archive.Producer([sys.executable, "build.py", "{minor}"], "out/*.tar.gz")})
        patch.start()
        self.addCleanup(patch.stop)
        self.shelf = self.linux.home / "shelf"
        patch = mock.patch.object(shelf, "HOME", self.shelf)
        patch.start()
        self.addCleanup(patch.stop)
        self.copies, self.answer = [], None
        patch = mock.patch.object(archive, "copy", self.copy)
        patch.start()
        self.addCleanup(patch.stop)
        self.there = True
        patch = mock.patch.object(archive, "present", lambda peer, place: self.there)
        patch.start()
        self.addCleanup(patch.stop)
        self.head = self.write({"build.py": BUILD})
        self.publish()
        self.owes()

    def copy(self, peer, place, dest):
        """What the tailnet does: from the Linux host's artifacts, read alone."""
        self.copies.append((peer, place))
        if self.answer is not None:
            return self.answer
        source = self.shelf / place
        if not source.exists():
            return "no such file"
        shutil.copy(source, dest)
        return None

    def build(self):
        (row,) = [r for r in self.linux.open() if r["what"] == "wsl-archive"]
        return self.linux.call(archive, "build", "--id", row["id"])

    def fetch(self):
        (row,) = [r for r in self.wsl.open() if r["what"] == "cells"]
        return self.wsl.call(archive, "fetch", "--id", row["id"])

    def archives(self):
        return [r.body for r in self.linux.ledger.records(LINUX) if r.kind == "archive"]


class CopyTests(unittest.TestCase):
    def test_nobody_has_to_accept_the_key_of_a_host(self):
        asked = []
        with mock.patch.object(archive, "run_tool", lambda args, limit: asked.append(args) or Call(0, "", "")):
            self.assertIsNone(archive.copy("m4", "artifacts/a/b.tar.gz", Path("out")))
            self.assertTrue(archive.present("m4", "artifacts/a/b.tar.gz"))
        for args in asked:
            self.assertEqual({"BatchMode=yes", "StrictHostKeyChecking=no", f"UserKnownHostsFile={os.devnull}"} - set(args), set())
            self.assertTrue(any(part.startswith("vadgr-artifacts@m4") for part in args), args)


class BuildTests(ArchiveCase):
    def test_it_is_built_from_a_sealed_export_and_its_hash_is_recorded(self):
        with mock.patch.dict("os.environ", {"GH_TOKEN": "x", "ANTHROPIC_API_KEY": "x"}):
            code, got = self.build()
        self.assertEqual((code, got["result"]), (0, "built"), got)
        (one,) = self.archives()
        data = b"archive of a"
        self.assertEqual((one["sha256"], one["size"], one["head"], one["qualified"], one["name"]),
                         (hashlib.sha256(data).hexdigest(), len(data), self.head, heads.qualified(self.path, self.head), "vadgr-0.9.9.tar.gz"))
        self.assertEqual((self.shelf / one["place"]).read_bytes(), data)
        self.assertFalse((self.linux.home / "artifacts").exists())
        self.assertEqual([r for r in self.linux.open() if r["what"] == "wsl-archive"], [])

    @unittest.skipIf(os.name == "nt", "Windows has no such modes")
    def test_the_other_account_can_read_it_whatever_the_umask_is(self):
        before = os.umask(0o077)
        try:
            self.assertEqual(self.build()[1]["result"], "built")
        finally:
            os.umask(before)
        path = self.shelf / self.archives()[0]["place"]
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o644, 0o755))

    def test_a_build_that_fails_records_none_and_stays_owed(self):
        self.head = self.write({"broken": "x"})
        self.publish()
        self.owes()
        code, got = self.build()
        self.assertEqual((code, got["result"], "exit 5" in got["why"]), (1, "error", True))
        self.assertEqual(self.archives(), [])
        # Its reason is there for the host that waits, once.
        self.build()
        (failed,) = [r.body for r in self.linux.ledger.records(LINUX) if r.kind == "archive-failed"]
        self.assertEqual((failed["item"], failed["qualified"], failed["why"]),
                         ("item-1", heads.qualified(self.path, self.head), "exit 5"))
        # Another reason is new, and the first one that comes back is not.
        def reasons():
            return [r.body["why"] for r in self.linux.ledger.records(LINUX) if r.kind == "archive-failed"]
        with mock.patch.object(archive.Producer, "run", return_value="past its time limit"):
            self.build()
        self.build()
        self.assertEqual(reasons(), ["exit 5", "past its time limit"])
        # The log of each attempt stays, and the tree that it names no more does not.
        left = [path.name for work in (self.linux.home / "builds").iterdir() for path in work.iterdir()]
        self.assertEqual(set(left), {"build.log"})
        self.head = self.write({"broken": "x", "build.py": BUILD.replace("'broken'", "'other'")})
        self.publish()
        self.owes()
        self.assertEqual(self.build()[1]["result"], "built")

    def test_each_attempt_has_a_folder_of_its_own(self):
        with mock.patch.object(archive.Producer, "run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(self.build()[1]["result"], "built")

    def test_a_build_that_makes_none_or_two_is_an_error(self):
        for change in ("os.makedirs('out')\n", BUILD.split("open('out")[0] + "open('out/a.tar.gz','w').write('1'); open('out/b.tar.gz','w').write('2')\n"):
            self.head = self.write({"build.py": change if "import" in change else "import os\n" + change})
            self.publish()
            self.owes()
            self.assertEqual(self.build()[1]["result"], "error")

    def test_a_product_with_no_producer_says_so(self):
        with mock.patch.dict(archive.PRODUCERS, clear=True):
            self.assertIn("no producer", self.build()[1]["why"])

    def test_only_a_linux_host_builds(self):
        self.linux.platform = "wsl"
        with mock.patch.object(archive, "host_platform", lambda: "wsl"):
            (row,) = [r for r in self.linux.open() if r["what"] == "wsl-archive"]
            self.assertEqual(self.linux.call(archive, "build", "--id", row["id"])[1]["result"], "error")

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(archive, "host_platform", lambda: "linux")
        patch.start()
        self.addCleanup(patch.stop)


class FetchTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(archive, "host_platform", lambda: "linux")
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_bytes_that_were_recorded(self):
        self.build()
        code, got = self.fetch()
        self.assertEqual((code, got["result"]), (0, "fetched"), got)
        self.assertEqual(Path(got["path"]).read_bytes(), b"archive of a")
        self.assertEqual(self.copies, [("M1-GUEST", self.archives()[0]["place"])])

    def test_nothing_is_copied_under_halt(self):
        self.build()
        self.owner_writes("HALT", "", "stop all")
        self.assertIn("stop all", self.fetch()[1]["why"])
        self.assertEqual((self.copies, self.rebuilds()), ([], []))

    def test_a_halt_that_comes_while_the_command_runs_stops_the_copy(self):
        self.build()
        real = archive.local

        def local(home, body):
            self.owner_writes("HALT", "", "stop all")
            return real(home, body)
        with mock.patch.object(archive, "local", local):
            self.assertIn("stop all", self.fetch()[1]["why"])
        self.assertEqual(self.copies, [])

    def test_one_that_is_here_is_not_copied_again(self):
        self.build()
        self.fetch()
        self.assertEqual(self.fetch()[1]["result"], "fetched")
        self.assertEqual(len(self.copies), 1)

    def test_none_is_built_yet(self):
        self.assertEqual(self.fetch()[1]["why"], "no producer for the WSL archive")

    def test_the_word_of_a_newer_builder_is_not_read(self):
        row = {"item": "item-1", "qualified": "q", "why": "exit 2"}
        read = Record(id="1", host=LINUX, kind="archive-failed", at="2026-12-14T00:00:00Z", body=row)
        self.assertEqual(archive._failed([read, replace(read, id="2", body={**row, "why": "exit 3"}, opaque=True)], "item-1", "q"), read)

    def test_one_that_cannot_be_built_says_why_until_it_is(self):
        with mock.patch.object(archive.Producer, "run", return_value="exit 2"):
            self.build()
        self.assertEqual(self.fetch()[1]["why"], f"no producer for the WSL archive: {LINUX} says exit 2")
        with mock.patch.object(archive.Producer, "run", return_value="exit 3"):
            self.build()
        self.assertEqual(self.fetch()[1]["why"], f"no producer for the WSL archive: {LINUX} says exit 3")
        self.build()
        self.assertEqual(self.fetch()[1]["result"], "fetched")

    def rebuilds(self):
        return [r for r in self.linux.open() if r["what"] == "wsl-archive"]

    def torn(self):
        place = self.shelf / self.archives()[0]["place"]
        place.write_bytes(b"torn")

    def test_another_hash_is_refused_and_a_rebuild_is_owed(self):
        self.build()
        self.torn()
        got = self.fetch()[1]
        self.assertEqual((got["result"], "hash" in got["why"]), ("error", True))
        self.assertFalse(any((self.wsl.home / "archives").glob("**/*.tar.gz")))
        self.assertEqual(len(self.rebuilds()), 1)
        view = self.view()
        view.refresh()
        (owed,) = [r.body for r in view.all_records() if r.kind == "obligation" and r.body.get("refused")]
        self.assertIn("not what was recorded", owed["why"])
        self.assertEqual(self.build()[1]["result"], "built")
        self.assertEqual(self.fetch()[1]["result"], "fetched")

    def test_a_copy_that_is_gone_owes_a_rebuild_too(self):
        self.build()
        (self.shelf / self.archives()[0]["place"]).unlink()
        self.there = False
        self.assertEqual(self.fetch()[1]["result"], "error")
        self.assertEqual(len([r for r in self.linux.open() if r["what"] == "wsl-archive"]), 1)

    def test_no_answer_of_the_network_owes_nothing(self):
        self.build()
        self.answer, self.there = "connection timed out", None
        self.assertEqual(self.fetch()[1]["result"], "error")
        self.assertEqual([r for r in self.linux.open() if r["what"] == "wsl-archive"], [])

    def lost(self, how, record):
        self.build()
        self.answer, self.there = "connection timed out", None
        self.fetch()
        self.assertEqual(self.rebuilds(), [])
        record()
        got = self.fetch()[1]
        self.assertEqual((got["result"], how in got["why"], len(self.rebuilds())), ("error", True, 1), got)

    def test_a_dead_builder_owes_it_to_the_next_one(self):
        self.lost("dead", lambda: L.conductor_record(self.mine, "first-dead", {
            "host": LINUX, "state": "open", "date": "2026-12-13T00:00:00Z", "why": "", "ticks": 0, "by": HOST}))

    def test_a_retired_builder_owes_it_to_the_next_one(self):
        self.lost("retired", lambda: (support.retirement(self.mine, LINUX), self.mine.push()))

    def test_a_builder_off_the_host_map_owes_it_to_the_next_one(self):
        self.build()
        hosts = {**VERSION_ONE, "hosts": [h for h in VERSION_ONE["hosts"] if h["host_id"] != LINUX]}
        with mock.patch.object(LedgerView, "host_map", lambda view: hosts):
            self.assertIn("off the host map", self.fetch()[1]["why"])
        self.assertEqual((len(self.rebuilds()), self.copies), (1, []))

    def test_a_builder_that_only_restarts_is_waited_for(self):
        self.build()
        self.answer, self.there = "connection timed out", None
        for kind in ("first-stale", "first-outside", "first-silent"):
            L.conductor_record(self.mine, kind, {"host": LINUX, "state": "open", "date": "2026-11-01T00:00:00Z", "why": "", "ticks": 0, "by": HOST})
        self.assertIn("cannot be reached", self.fetch()[1]["why"])
        self.assertEqual(self.rebuilds(), [])

    def test_a_copy_that_fails_while_the_file_is_there_is_tried_again(self):
        self.build()
        self.answer = "No space left on device"
        self.assertEqual(self.fetch()[1]["result"], "error")
        self.assertEqual([r for r in self.linux.open() if r["what"] == "wsl-archive"], [])

    def test_a_rebuild_of_the_same_bytes_answers_the_refusal(self):
        # A reproducible producer makes the same hash again.
        self.build()
        self.torn()
        self.fetch()
        self.assertEqual(self.build()[1]["result"], "built")
        self.assertEqual([r for r in self.linux.open() if r["what"] == "wsl-archive"], [])
        self.assertEqual(self.fetch()[1]["result"], "fetched")

    def test_a_record_with_a_bad_hash_or_place_is_no_archive(self):
        self.build()
        good = self.archives()[0]
        for bad in ({"sha256": ".."}, {"sha256": "A" * 64}, {"place": "../../etc/passwd"}, {"name": "../x.tar.gz"}, {"place": "elsewhere/x"}):
            self.linux.ledger.append("archive", {**good, **bad})
        self.linux.ledger.push()
        got = self.fetch()[1]
        self.assertEqual((got["result"], got.get("sha256")), ("fetched", good["sha256"]), got)

    def test_a_rebuild_is_asked_by_the_host_that_owes_the_wsl_cells_and_by_no_other(self):
        self.build()
        rows = [r.body for r in self.mine.records(HOST) if r.kind == "obligation" and r.body["what"] == "wsl-archive"]
        for stranger in (self.mac.ledger, self.joined("vadgr-zzz-01")):
            stranger.append("obligation", {**rows[-1], "refused": [self.archives()[0]["sha256"]]})
            stranger.push()
            self.assertEqual([r for r in self.linux.open() if r["what"] == "wsl-archive"], [])

    def test_a_refusal_counts_whatever_the_order_of_the_records_is(self):
        self.build()
        self.torn()
        self.fetch()
        rows = self.mine.records(HOST) + self.linux.ledger.records(LINUX) + self.wsl.ledger.records(WSL)
        for records in (rows, rows[::-1]):
            self.assertEqual([a.left for a in named(records, LINUX) if a.body["what"] == "wsl-archive"], [["wsl-archive"]])

    def test_a_host_of_the_wsl_cells_asks_for_a_rebuild_only_as_a_refusal_at_the_head_that_is_asked_for(self):
        self.build()
        self.torn()
        self.fetch()
        rows = self.mine.records(HOST) + self.linux.ledger.records(LINUX) + self.wsl.ledger.records(WSL)
        wanted = lambda records, host: [a.left for a in named(records, host) if a.body["what"] == "wsl-archive"]
        (refusal,) = [r for r in rows if r.kind == "obligation" and r.body.get("refused")]
        for names, owed in ((refusal.body["refused"], [["wsl-archive"]]), ([], [])):
            order = replace(refusal, id="o", body={**refusal.body, "host": SPARE, "refused": names})
            self.assertEqual(wanted([*rows, order], SPARE), owed)
        (asked,) = [r for r in rows if r.kind == "obligation" and (r.body["what"], r.body["platform"]) == ("cells", "wsl")]
        self.assertEqual(wanted(rows, LINUX), [["wsl-archive"]])
        self.assertEqual(wanted([*rows, replace(asked, id="p", body={**asked.body, "qualified": "f" * 64})], LINUX), [[]])
        self.assertEqual(wanted([r for r in rows if r is not asked], LINUX), [[]])           # nobody asked for the cells

    def test_the_refusal_of_a_host_that_took_the_cells_over_counts(self):
        self.build()
        self.torn()
        self.fetch()
        rows = self.mine.records(HOST) + self.linux.ledger.records(LINUX) + self.wsl.ledger.records(WSL)
        (asked,) = [r for r in rows if r.kind == "obligation" and (r.body["what"], r.body["platform"]) == ("cells", "wsl")]
        first = replace(asked, body={**asked.body, "host": ""})
        rows[rows.index(asked)] = first
        wanted = lambda records: [a.left for a in named(records, LINUX) if a.body["what"] == "wsl-archive"]
        self.assertEqual(wanted(rows), [[]])
        rows.append(Record(id="m", host=HOST, kind="judgement", at="2026-12-14T00:00:00Z",
                           body={"what": "reassign", "id": name_of(first), "host": WSL, "item": "item-1", "lease": [1, 1]}))
        self.assertEqual(wanted(rows), [["wsl-archive"]])
        # The cells went on to another host. What it refused is as bad as before.
        rows.append(replace(rows[-1], id="n", body={**rows[-1].body, "host": "vadgr-wsl-09", "lease": [1, 2]}))
        self.assertEqual(wanted(rows), [["wsl-archive"]])


class BindTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(archive, "host_platform", lambda: "linux")
        patch.start()
        self.addCleanup(patch.stop)

    def run_wsl(self, artifact=None, results=("pass", "pass")):
        (row,) = [r for r in self.wsl.open() if r["what"] == "cells"]
        folder = self.wsl.home / "evidence" / "item-1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "a.txt").write_text("ran")
        path = self.tmp / "wsl.json"
        path.write_text(json.dumps({i: {"result": one, "observed": "x", "evidence": ["a.txt"]} for i, one in zip(("A1", "AW2"), results)}))
        more = ("--artifact", artifact) if artifact else ()
        return self.wsl.call(cells, "record", "--id", row["id"], "--part", "A", "--results", str(path), *more)[1]

    def unproved(self):
        from verify.parts import parse
        book = parse((self.path / f"E2E/{self.minor}/e2e.md").read_text(encoding="utf-8"))
        records = self.mine.records(HOST) + self.linux.ledger.records(LINUX) + self.wsl.ledger.records(WSL)
        return rules.unproved(book, records, "item-1", "wsl", heads.qualified(self.path, self.head), ["A"])

    def moved(self, id):
        """The conductor gives that to a second Linux host, which builds it, and WSL tests what it built."""
        spare = Other(self, SPARE, "linux")
        L.conductor_record(self.mine, "judgement", {"what": "reassign", "id": id, "host": SPARE, "item": "item-1"})
        (row,) = [r for r in spare.open() if r["what"] == "wsl-archive"]
        self.assertEqual(spare.call(archive, "build", "--id", row["id"])[1]["result"], "built")
        self.assertEqual([r for r in spare.open() if r["what"] == "wsl-archive"], [])
        self.answer, self.there = None, True
        hosts = {**VERSION_ONE, "hosts": [*VERSION_ONE["hosts"], {**VERSION_ONE["hosts"][0], "host_id": SPARE, "hostname": "spare"}]}
        with mock.patch.object(LedgerView, "host_map", lambda view: hosts):
            got = self.fetch()[1]
        self.assertEqual((got["result"], self.copies[-1][0]), ("fetched", "spare"), got)
        self.assertEqual(self.run_wsl(got["sha256"])["result"], "pass")

    def test_the_archive_of_the_host_that_took_over_from_a_dead_builder_counts(self):
        self.build()
        self.answer, self.there = "connection timed out", None
        L.conductor_record(self.mine, "first-dead", {"host": LINUX, "state": "open", "date": "2026-12-13T00:00:00Z", "why": "", "ticks": 0, "by": HOST})
        self.assertIn("dead", self.fetch()[1]["why"])
        (row,) = [r for r in self.linux.open() if r["what"] == "wsl-archive"]
        self.moved(row["id"])

    def test_the_archive_of_the_first_host_of_a_platform_that_had_none_counts(self):
        hosts = {**VERSION_ONE, "hosts": [h for h in VERSION_ONE["hosts"] if h["platform"] != "linux"]}
        with mock.patch.object(LedgerView, "host_map", lambda view: hosts):
            self.owes()
        (asked,) = [r for r in self.mine.records(HOST) if r.kind == "obligation" and (r.body["what"], r.body["host"]) == ("wsl-archive", "")]
        self.moved(name_of(asked))

    def test_a_wsl_result_names_the_archive_that_it_tested(self):
        self.build()
        self.fetch()
        sha = self.archives()[0]["sha256"]
        for artifact, want in ((None, "error"), ("f" * 64, "error"), (sha, "pass")):
            self.assertEqual(self.run_wsl(artifact)["result"], want, artifact)
        self.assertEqual(self.unproved(), [])

    def test_with_no_archive_there_is_no_result(self):
        self.assertEqual(self.run_wsl("f" * 64)["why"], "no producer for the WSL archive")
        for ends in (("pass", "pass"), ("pass", "blocked"), ("fail", "blocked")):
            self.assertEqual(self.run_wsl(results=ends)["why"], "no producer for the WSL archive", ends)

    def test_with_no_archive_the_part_is_blocked_work(self):
        self.assertEqual(self.run_wsl(results=("blocked", "blocked"))["result"], "blocked")
        records = self.mine.records(HOST) + self.linux.ledger.records(LINUX) + self.wsl.ledger.records(WSL)
        self.assertEqual([(key, r.host) for key, r in blocked.parts(records).items()], [(("item-1", "wsl", "A"), WSL)])
        self.assertEqual(self.unproved(), ["A"])
        self.build()
        self.fetch()
        self.assertEqual(self.run_wsl(self.archives()[0]["sha256"])["result"], "pass")
        self.assertEqual(self.unproved(), [])

    def test_a_rebuild_voids_what_the_old_one_proved(self):
        self.build()
        self.fetch()
        sha = self.archives()[0]["sha256"]
        self.run_wsl(sha)
        self.linux.ledger.append("archive", {**self.archives()[0], "sha256": "e" * 64})
        self.linux.ledger.push()
        self.assertEqual(self.unproved(), ["A"])

    def test_a_result_needs_the_bytes_of_the_archive_on_this_host(self):
        self.build()
        sha = self.archives()[0]["sha256"]
        got = self.run_wsl(sha)
        self.assertEqual((got["result"], "fetch" in got["why"]), ("error", True), got)
        self.fetch()
        self.assertEqual(self.run_wsl(sha)["result"], "pass")

    def test_an_archive_of_a_host_that_was_not_asked_proves_nothing(self):
        self.build()
        self.fetch()
        good = self.archives()[0]
        for stranger in (self.wsl.ledger, self.mac.ledger):
            stranger.append("archive", {**good, "sha256": "a" * 64})
            stranger.push()
        self.assertEqual(rules.archive(self.mine.records(HOST) + self.linux.ledger.records(LINUX) + self.wsl.ledger.records(WSL)
                                       + self.mac.ledger.records("vadgr-macos-01"), "item-1", good["qualified"]).body["sha256"], good["sha256"])
        self.assertEqual(self.run_wsl("a" * 64)["result"], "error")

    def test_another_platform_needs_no_archive(self):
        from ledger.records import Record
        body = {"item": "item-1", "epoch": 4, "head": "h", "qualified": "q", "part": "A", "result": "pass", "cells": {}, "definitions": {}}
        for platform, want in (("linux", ["A"]), ("wsl", [])):
            records = [Record(id="1", host=LINUX, kind="cell", at="2026-12-04T00:00:00Z", body={**body, "platform": platform})]
            self.assertEqual(list(rules.newest_results(records, "item-1", platform, "q")), want, platform)


if __name__ == "__main__":
    unittest.main()
