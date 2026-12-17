import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from tests.control_support import VERSION_ONE, host, host_map
from tests.test_effects_run import HOST, TokenCase

from fleet import judge, verdicts
from fleet.beats import Beat, Unread
from fleet.watch import Seen
from ledger.control import DEFAULT_CONSTANTS as C
from unittest import mock
from ledger import lease as L
from ledger.store import PushOutcome
from ledger.records import Record
from obligations.named import name_of

MAC, LINUX, NOW = "vadgr-macos-01", "vadgr-linux-01", datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def seen(**kw) -> Seen:
    return replace(Seen(False, 0.0, None, 0.0, "running", "", 0, "c"), **kw)


def rec(kind, body, host=HOST, n=0, opaque=False):
    return Record(id=f"{host}-{kind}-{n}", host=host, kind=kind, at="2026-12-01T00:00:00Z", body=body, opaque=opaque)


class VerdictTests(unittest.TestCase):
    def of(self, owes=True, stale_for=None, dead=False, **kw):
        return verdicts.verdict(seen(**kw), owes, stale_for, dead, C).name

    def test_idle_and_healthy(self):
        self.assertEqual((self.of(owes=False), self.of()), ("idle", "healthy"))
        self.assertEqual(self.of(owes=False, silent_s=10**6), "idle")

    def test_stuck_with_nothing_declared(self):
        self.assertEqual(self.of(silent_s=C["stuck_threshold_s"] - 1), "healthy")
        self.assertEqual(self.of(silent_s=C["stuck_threshold_s"] + 1), "stuck")

    def test_a_declared_duration_postpones_stuck_until_the_grace_after_it(self):
        for left, want in ((60.0, "healthy"), (-60.0, "healthy"), (-float(C["stuck_grace_s"]) - 1, "stuck")):
            self.assertEqual(self.of(silent_s=10**5 if left > 0 else C["stuck_threshold_s"] * 2, declared_left_s=left), want, left)

    def test_dead_by_its_artifacts(self):
        limit = C["stuck_threshold_s"] + C["hung_holder_past_stuck_s"]
        self.assertEqual((self.of(silent_s=limit - 1), self.of(silent_s=limit + 1)), ("stuck", "dead"))
        past = float(C["hung_holder_past_declared_s"])
        for left, want in ((1.0, "healthy"), (-past + 1, "stuck"), (-past - 1, "dead")):
            self.assertEqual(self.of(silent_s=limit * 10, declared_left_s=left), want, left)

    def test_a_declaration_after_the_last_artifact_alone_postpones(self):
        # Silent for longer than it can have been declared: the declaration is of this silence.
        self.assertEqual(self.of(silent_s=10**6, declared_left_s=100.0), "healthy")

    def test_what_moved_after_the_declared_end_is_counted_from_there(self):
        self.assertEqual(self.of(silent_s=10.0, declared_left_s=-10.0**6), "healthy")
        self.assertEqual(self.of(silent_s=C["stuck_grace_s"] + 1.0, declared_left_s=-10.0**6), "stuck")

    def test_dead_by_its_beat_and_the_grace(self):
        grace = C["restart_grace_s"]
        for stale_for, want in ((None, "away"), (0, "away"), (grace - 1, "away"), (grace, "dead")):
            self.assertEqual(self.of(stale=True, stale_for=stale_for), want, stale_for)
            self.assertEqual(self.of(owes=False, stale=True, stale_for=stale_for), want, stale_for)

    def test_a_declared_duration_never_postpones_the_beat(self):
        self.assertEqual(self.of(stale=True, stale_for=C["restart_grace_s"], declared_left_s=10**5), "dead")

    def test_dead_stays_until_a_tick_completes(self):
        self.assertEqual(self.of(dead=True), "dead")

    def test_every_verdict_has_a_reason(self):
        for kw in ({}, {"owes": False}, {"silent_s": 10**6}, {"stale": True}):
            owes = kw.pop("owes", True)
            self.assertTrue(verdicts.verdict(seen(**kw), owes, None, False, C).why)


class OwesTests(unittest.TestCase):
    """Whether the next transition is this host's to make now."""

    def item(self, state="implementing", item="item-1", epoch=1, host=HOST, n=0):
        return rec("item", {"item": item, "epoch": epoch, "state": state, "head": "", "from": "", "why": "", "phase": 0, "iteration": 1,
                            "repo": "ORG/vadgr", "minor": "0.9.9"}, host, n)

    def assigned(self, host=HOST, item="item-1", epoch=1):
        return rec("assignment", {"item": item, "host": host, "epoch": epoch, "repos": ["ORG/vadgr"]}, n=epoch)

    def owes(self, *records, host=HOST):
        return verdicts.owes(list(records), host)

    def test_an_item_that_it_works_on(self):
        for state, want in (("planned", True), ("designed", True), ("implementing", True), ("gated", True), ("proving", True), ("ready", False),
                            ("merged", False), ("released", False), ("closed", False), ("blocked", False)):
            self.assertEqual(self.owes(self.assigned(), self.item(state)), want, state)

    def test_a_blocked_item_is_not_owed_whatever_is_open_of_it(self):
        found = rec("finding", {"item": "item-1", "finding": "f1", "title": "t", "where": "w", "detail": "d"}, MAC)
        for state, want in (("blocked", False), ("implementing", True), ("ready", True)):
            self.assertEqual(self.owes(self.assigned(), self.item(state), found), want, state)

    def test_what_was_asked_for_a_blocked_item_is_not_owed(self):
        # No new head comes, so a part that failed would be run for ever, or its host would look dead.
        failed = self.result(MAC, "A", "macos", "fail")
        for state, want in (("blocked", False), ("proving", True)):
            self.assertEqual(self.owes(self.assigned(), self.item(state), self.obligation(MAC), failed, host=MAC), want, state)

    def test_one_that_is_assigned_and_not_planned(self):
        self.assertTrue(self.owes(self.assigned()))

    def test_one_of_an_earlier_epoch_or_of_another_host(self):
        self.assertFalse(self.owes(self.assigned(), self.assigned(MAC, epoch=2)))
        self.assertTrue(self.owes(self.assigned(), self.assigned(MAC, epoch=2), host=MAC))

    def obligation(self, host, what="cells", parts=("A",), item="item-1", epoch=1, platform="macos"):
        return rec("obligation", {"item": item, "epoch": epoch, "head": "a" * 40, "qualified": "q", "what": what, "host": host, "platform": platform,
                                  "parts": list(parts), "repo": "ORG/vadgr", "branch": "b", "why": "w"}, n=host)

    def test_what_another_host_asked_of_it(self):
        self.assertTrue(self.owes(self.assigned(), self.obligation(MAC), host=MAC))
        self.assertFalse(self.owes(self.assigned(), self.obligation(MAC, parts=()), host=MAC))

    def test_proving_while_others_owe_is_a_wait(self):
        self.assertFalse(self.owes(self.assigned(), self.item("proving"), self.obligation(MAC)))
        self.assertTrue(self.owes(self.assigned(), self.item("proving"), self.obligation(MAC, parts=())))

    def test_proving_with_its_own_parts_left_is_work(self):
        self.assertTrue(self.owes(self.assigned(), self.item("proving"), self.obligation(MAC), self.obligation(HOST, platform="windows")))

    def result(self, host, part="A", platform="macos", result="blocked", n=0):
        return rec("cell", {"item": "item-1", "epoch": 1, "platform": platform, "head": "a" * 40, "qualified": "q", "part": part, "cells": {
            "A1": {"result": result, "observed": "o", "evidence": []}}, "result": result, "artifact": "", "definitions": {"A1": "d"}}, host, n=n)

    def test_a_blocked_part_is_not_owed_now_and_one_that_was_not_run_is(self):
        rows = self.assigned(), self.item("proving"), self.obligation(MAC, parts=("A", "B"))
        self.assertTrue(self.owes(*rows, self.result(MAC), host=MAC))
        self.assertFalse(self.owes(*rows, self.result(MAC), self.result(MAC, "B", n=1), host=MAC))
        self.assertTrue(self.owes(*rows, self.result(MAC), self.result(MAC, "B", "macos", "fail", n=1), host=MAC))

    def test_the_holder_waits_for_the_blocked_part_of_another_host(self):
        self.assertFalse(self.owes(self.assigned(), self.item("proving"), self.obligation(MAC), self.result(MAC)))

    def test_the_holder_whose_own_parts_are_blocked_waits(self):
        own = self.obligation(HOST, platform="windows", parts=("A", "B"))
        for state in ("gated", "proving"):
            rows = self.assigned(), self.item(state), own, self.result(HOST, platform="windows")
            self.assertTrue(self.owes(*rows), state)
            self.assertFalse(self.owes(*rows, self.result(HOST, "B", "windows", n=1)), state)
        self.assertTrue(self.owes(self.assigned(), self.item("implementing"), own, self.result(HOST, platform="windows"),
                                  self.result(HOST, "B", "windows", n=1)))

    def test_the_holder_whose_own_parts_are_blocked_waits_whatever_others_still_owe(self):
        own = self.obligation(HOST, platform="windows"), self.result(HOST, platform="windows")
        self.assertFalse(self.owes(self.assigned(), self.item("gated"), *own, self.obligation(MAC)))
        # A host of the holder's platform builds the archive, and that is no part of the holder's.
        own = self.obligation(HOST, platform="linux"), self.result(HOST, platform="linux")
        built = self.obligation(LINUX, what="wsl-archive", parts=(), platform="linux")
        self.assertFalse(self.owes(self.assigned(), self.item("gated"), *own, built))

    def test_the_holder_owes_a_part_that_it_did_not_run_though_another_host_was_asked_for_it(self):
        second = "vadgr-win-02"
        rows = self.assigned(), self.item("gated"), self.obligation(second, platform="windows", parts=("A", "B")), self.result(HOST, platform="windows")
        self.assertTrue(self.owes(*rows))
        self.assertFalse(self.owes(*rows, self.result(HOST, "B", "windows", n=1)))
        self.assertFalse(self.owes(*rows, self.result(HOST, "B", "windows", "pass", n=1)))
        # What the holder blocked is still there for the host that was asked: it can have what is missing.
        self.assertTrue(self.owes(*rows, self.result(HOST, "B", "windows", n=1), host=second))

    def test_after_a_hand_over_the_new_host_owes_what_the_old_one_blocked(self):
        asked = self.obligation(MAC)
        moved = rec("judgement", {"what": "reassign", "id": name_of(asked), "host": "vadgr-macos-02", "item": "item-1", "lease": [1, 1]})
        rows = self.assigned(), self.item("proving"), asked, moved, self.result(MAC)
        self.assertEqual((self.owes(*rows, host="vadgr-macos-02"), self.owes(*rows, host=MAC)), (True, False))

    def test_a_wsl_cell_waits_for_an_archive(self):
        wsl = self.obligation("vadgr-wsl-01", platform="wsl")
        self.assertFalse(self.owes(self.assigned(), wsl, host="vadgr-wsl-01"))
        built = rec("archive", {"item": "item-1", "epoch": 1, "head": "a" * 40, "qualified": "q", "name": "n.tar.gz",
                                "place": "artifacts/q/n.tar.gz", "sha256": "a" * 64, "size": 1}, LINUX)
        # An archive counts when the holder asked that host to build it, and only then.
        self.assertFalse(self.owes(self.assigned(), wsl, built, host="vadgr-wsl-01"))
        asked = self.obligation(LINUX, what="wsl-archive", parts=(), platform="linux")
        self.assertTrue(self.owes(self.assigned(), wsl, asked, built, host="vadgr-wsl-01"))

    def test_an_open_finding_of_its_item_is_work_at_ready_too(self):
        found = rec("finding", {"item": "item-1", "finding": "f", "title": "t", "where": "w", "detail": "d"}, MAC)
        self.assertTrue(self.owes(self.assigned(), self.item("ready"), found))

    def test_a_record_that_cannot_be_read_owes(self):
        self.assertTrue(self.owes(self.assigned(), rec("obligation", {"host": HOST, "item": "item-1"})))

    def test_a_record_that_nobody_can_read_makes_no_other_host_owe(self):
        # A false death gives real work away; a stale heartbeat still finds a host that is gone.
        unread = rec("obligation", {}, MAC, opaque=True)
        self.assertFalse(self.owes(unread, host=LINUX))

    def test_nothing_at_all(self):
        self.assertFalse(self.owes())


class ArtifactTests(unittest.TestCase):
    def test_the_newest_record_that_moved_work(self):
        rows = [rec("gate", {}, n=1), rec("spend", {}, n=2), rec("cell", {}, MAC, n=3), rec("stop", {}, n=4)]
        self.assertEqual(verdicts.artifact(rows, HOST), rows[0].id)
        self.assertEqual(verdicts.artifact(rows, MAC), rows[2].id)
        self.assertEqual(verdicts.artifact(rows, LINUX), "")

    def test_a_snapshot_with_the_same_commit_moves_nothing(self):
        one = rec("snapshot", {"key": "k", "commit": "c1", "parent": "p"}, n=1)
        two = rec("snapshot", {"key": "k", "commit": "c2", "parent": "p"}, n=2)
        self.assertNotEqual(verdicts.artifact([one], HOST), verdicts.artifact([one, two], HOST))


class JudgeCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.seen, self.when, self.holds, self.restarted = {}, NOW, True, ""
        self.read_error = None
        self.judge = judge.Judge(self.mine, self.view(), beats=self.beats, watch=self, constants=lambda: C, holds=lambda: self.holds,
                                 date=lambda: self.when)
        self.assign()
        other = self.joined(MAC)
        other.append("setup", {"state": "admitted", "reason": ""})
        other.push()

    def beats(self):
        if self.read_error:
            raise Unread(self.read_error)
        return {MAC: Beat("x", "running", "", False, 0, "", None, "c")}

    def look(self, beats, artifacts, owes):
        self.asked = owes
        return dict(self.seen)

    def step(self, **kw):
        if kw:
            self.seen = {MAC: seen(**kw)}
        self.why = self.judge.step()
        return self.judge.verdicts.get(MAC)

    def kept(self, kind):
        # Without its place in the lease, which every conductor record carries.
        return [{k: v for k, v in r.body.items() if k != "lease"} for r in self.mine.records(HOST) if r.kind == kind]


class RecordTests(JudgeCase):
    def test_one_that_setup_never_admitted_is_not_judged(self):
        self.seen = {LINUX: seen(stale=True), MAC: seen(stale=False)}
        other = self.joined(LINUX)
        other.append("setup", {"state": "waiting", "reason": "a package"})
        other.push()
        self.judge.step()
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.judge.step()
        self.assertEqual((sorted(self.judge.verdicts), sorted(self.asked), self.kept("first-stale")), ([MAC], [MAC], []))
        self.assertEqual(self.judge.lost_machines, [])

    def test_a_machine_is_gone_without_the_guest_that_was_never_set_up(self):
        guest = host("vadgr-linux-02", "m2", "linux", (20100, 20199), role="backup", hostname="M2-GUEST")
        self.owner_writes("hosts.json", json.dumps(host_map([*VERSION_ONE["hosts"], guest])), "a guest")
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.step(stale=True)
        self.assertEqual(self.judge.lost_machines, ["m2"])

    def test_the_first_stale_look_is_a_record_with_githubs_date(self):
        self.step(stale=True)
        self.step(stale=True)
        self.assertEqual(self.kept("first-stale"), [{"host": MAC, "state": "open", "date": "2026-12-01T12:00:00Z", "why": ""}])
        self.assertEqual(self.judge.verdicts[MAC].name, "away")

    def test_a_fresh_beat_closes_it_and_the_next_outage_counts_anew(self):
        self.step(stale=True)
        self.step(stale=False)
        self.when += timedelta(hours=3)
        self.step(stale=True)
        self.assertEqual([b["state"] for b in self.kept("first-stale")], ["open", "closed", "open"])
        self.assertEqual(self.judge.verdicts[MAC].name, "away")

    def test_past_the_grace_it_is_dead_and_that_is_a_record(self):
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.assertEqual(self.step(stale=True).name, "dead")
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open"])
        self.step(stale=True)
        self.assertEqual(len(self.kept("first-dead")), 1)

    def test_a_host_that_beats_again_is_not_dead(self):
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.step(stale=True)
        self.assertEqual(self.step(stale=False).name, "idle")
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open", "closed"])

    def test_dead_by_its_artifacts_stays_until_a_tick_completes(self):
        self.assign(item="item-2", host=MAC, epoch=1)
        self.assertEqual(self.step(silent_s=10**6, ticks=4).name, "dead")
        self.assertEqual(self.step(silent_s=0.0, ticks=4).name, "dead")
        self.assertEqual(self.step(silent_s=0.0, ticks=5).name, "healthy")
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open", "closed"])

    def test_a_restarted_session_lifts_it_at_its_first_tick(self):
        # A new session counts its ticks from zero.
        self.assign(item="item-2", host=MAC, epoch=1)
        self.assertEqual(self.step(silent_s=10**6, ticks=4).name, "dead")
        self.assertEqual(self.step(silent_s=0.0, ticks=0).name, "dead")
        self.assertEqual(self.step(silent_s=0.0, ticks=1).name, "healthy")

    def test_a_short_blip_of_the_heartbeat_keeps_a_death_by_its_artifacts(self):
        self.assign(item="item-2", host=MAC, epoch=1)
        self.step(silent_s=10**6, ticks=4)
        self.assertEqual(self.step(stale=True, ticks=4).name, "dead")       # a recorded death is inherited
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open"])
        self.assertEqual(self.step(silent_s=0.0, ticks=4).name, "dead")

    def test_the_silence_is_recorded_and_closed(self):
        self.assign(item="item-2", host=MAC, epoch=1)
        for silent in (0.0, C["stale_limit_s"] + 1.0, C["stale_limit_s"] + 200.0, 0.0):
            self.step(silent_s=silent)
        self.assertEqual([b["state"] for b in self.kept("first-silent")], ["open", "closed"])

    def test_a_host_that_does_not_conduct_writes_nothing(self):
        self.holds = False
        self.step(stale=True)
        self.assertEqual((self.kept("first-stale"), self.judge.verdicts), ([], {}))

    def test_no_answer_judges_nobody(self):
        self.step(stale=True)
        self.read_error = "no route"
        self.when += timedelta(days=3)
        self.seen = {MAC: seen(stale=True)}
        self.assertIn("no route", self.judge.step())
        self.assertEqual(self.kept("first-dead"), [])

    def test_no_date_of_github_records_nothing(self):
        self.when = None
        self.step(stale=True)
        self.assertEqual(self.kept("first-stale"), [])

    def test_it_never_judges_itself(self):
        self.seen = {HOST: seen(stale=True, silent_s=10**7)}
        self.judge.step()
        self.assertEqual((self.kept("first-stale"), self.judge.verdicts), ([], {}))

    def test_a_host_that_the_map_does_not_name_is_not_judged(self):
        self.seen = {"vadgr-other-09": seen(stale=True)}
        self.judge.step()
        self.assertEqual(self.kept("first-stale"), [])

    def test_the_conductor_closes_the_dates_about_itself(self):
        from ledger import lease as L
        for kind in ("first-stale", "first-dead", "first-outside"):
            L.conductor_record(self.mine, kind, {"host": HOST, "state": "open", "date": "2026-11-01T00:00:00Z", "why": "old"})
        self.step(stale=False)
        for kind in ("first-stale", "first-dead", "first-outside"):
            self.assertEqual([b["state"] for b in self.kept(kind) if b["host"] == HOST], ["open", "closed"], kind)

    def test_a_retired_host_is_not_judged(self):
        from ledger import lease as L
        L.conductor_record(self.mine, "retirement", {"host": MAC, "reason": "gone", "by": "owner"})
        self.assertIsNone(self.step(stale=True))
        self.assertEqual(self.kept("first-stale"), [])

    def test_the_newest_is_by_the_date_and_not_by_the_place(self):
        rows = [rec("first-stale", {"host": MAC, "state": "closed", "date": "2026-12-02T00:00:00Z"}),
                rec("first-stale", {"host": MAC, "state": "open", "date": "2026-12-01T00:00:00Z"}, LINUX)]
        self.assertIsNone(judge.newest(rows, "first-stale", MAC))
        self.assertIsNotNone(judge.newest([rows[0], rec("first-stale", {"host": MAC, "state": "open", "date": "2026-12-03T00:00:00Z"})], "first-stale", MAC))

    def test_a_new_conductor_inherits_the_dates(self):
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        other = judge.Judge(self.mine, self.view(), beats=self.beats, watch=self, constants=lambda: C, holds=lambda: True, date=lambda: self.when)
        other.step()
        self.assertEqual(other.verdicts[MAC].name, "dead")

    def test_a_new_observer_keeps_the_dates_until_it_has_watched_one_stale_limit(self):
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.assertEqual(self.step(stale=True).name, "dead")
        # Nothing is done on the dates until it is known: the host may have come back.
        self.assertEqual(self.step(stale=False, known=False).name, "unknown")
        self.assertEqual([b["state"] for b in self.kept("first-stale")], ["open"])
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open"])

    def test_an_observer_that_starts_again_closes_the_stale_and_silent_records_and_keeps_the_dead(self):
        self.assign(item="item-2", host=MAC, epoch=1)
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.step(stale=True)
        self.restarted = "gap"
        self.assertEqual(self.step(stale=False, known=False).name, "unknown")
        self.assertEqual([b["state"] for b in self.kept("first-stale")], ["open", "closed"])
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open"])

    def test_a_gap_closed_whole_closes_nothing_again(self):
        self.restarted = "gap"
        self.step(stale=False, known=False)
        self.restarted = ""
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.assertEqual(self.step(stale=True).name, "dead")

    def test_a_dead_host_stays_dead_across_a_gap_and_its_death_keeps_its_date(self):
        self.step(stale=True)
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.assertEqual(self.step(stale=True).name, "dead")
        self.restarted = "gap"
        self.step(stale=True, known=False)
        self.restarted = ""
        self.assertEqual(self.step(stale=True).name, "dead")
        self.assertEqual([b["state"] for b in self.kept("first-dead")], ["open"])

    def test_what_a_restart_closes_waits_for_a_date_of_github(self):
        self.step(stale=True)
        self.restarted, real, self.when = "gap", self.when, None
        self.step(stale=False, known=False)
        self.restarted, self.when = "", real
        self.step(stale=False, known=False)
        self.assertEqual([b["state"] for b in self.kept("first-stale")], ["open", "closed"])

    def test_a_late_closing_is_read_before_anyone_is_judged(self):
        # The observer had a gap, and GitHub gave no date until the host was known again.
        self.step(stale=True)
        self.restarted, real, self.when = "gap", self.when, None
        self.step(stale=True, known=False)
        self.restarted, self.when = "", real + timedelta(seconds=C["restart_grace_s"])
        self.assertEqual(self.step(stale=True).name, "away")
        self.assertEqual(self.kept("first-dead"), [])

    def test_a_host_that_takes_the_role_over_inherits_the_stale_looks(self):
        self.step(stale=True)
        self.restarted = "new"
        self.step(stale=False, known=False)
        self.assertEqual([b["state"] for b in self.kept("first-stale")], ["open"])

    def test_a_lost_role_forgets_what_it_could_not_read(self):
        self.judge.unreadable = ["vadgr-linux-01"]
        self.holds = False
        self.judge.step()
        self.assertEqual(self.judge.unreadable, [])

    def test_a_date_that_cannot_be_read_gives_no_grace_away(self):
        from ledger import lease as L
        L.conductor_record(self.mine, "first-stale", {"host": MAC, "state": "open", "date": "yesterday", "why": ""})
        self.assertEqual(self.step(stale=True).name, "away")
        self.step(stale=False)
        self.step(stale=False)
        self.assertEqual([b["state"] for b in self.kept("first-stale")], ["open", "closed"])

    def test_a_host_outside_past_the_retirement_window_is_hiding_by_githubs_dates(self):
        # The time outside is a dated record, so a new observer or a reboot does not reset it.
        self.step(outside=True, phase="waiting", reason="a usage limit")
        self.assertEqual([b["state"] for b in self.kept("first-outside")], ["open"])
        self.when += timedelta(seconds=C["retirement_window_s"] + 1)
        self.assertEqual(self.step(outside=True, phase="waiting", reason="a usage limit").name, "hiding")
        self.assertEqual(self.judge.hiding, [MAC])
        self.step(outside=False)
        self.assertEqual([b["state"] for b in self.kept("first-outside")], ["open", "closed"])

    def test_halt_and_a_wait_for_admission_are_no_hiding(self):
        for reason in ("HALT by the owner: stop", "this host is not enabled"):
            self.step(outside=False)
            self.step(outside=True, phase="waiting", reason=reason)
            self.when += timedelta(seconds=C["retirement_window_s"] + 1)
            self.assertNotEqual(self.step(outside=True, phase="waiting", reason=reason).name, "hiding", reason)
            self.assertEqual(self.judge.hiding, [], reason)

    def test_the_machines_of_the_dead(self):
        self.seen = {h: seen(stale=True) for h in ("vadgr-linux-01", "vadgr-wsl-01", MAC)}
        self.judge.step()
        self.when += timedelta(seconds=C["restart_grace_s"])
        self.judge.step()
        self.assertEqual(self.judge.lost_machines, ["m2"])          # this host still lives on m1


class StalledTests(JudgeCase):
    def test_a_gap_whose_closing_waits_is_closed_whole_in_the_next_pass(self):
        # A host whose stale look stayed open would be judged dead across the observer's outage.
        other = self.joined(LINUX)
        other.append("setup", {"state": "admitted", "reason": ""})
        other.push()
        self.seen = {LINUX: seen(stale=True), MAC: seen(stale=True)}
        self.judge.step()

        def waits(ledger, kind, body):
            L.write_conductor_record(ledger, kind, body)
            return PushOutcome.PENDING
        self.restarted, self.seen = "gap", {LINUX: seen(stale=True, known=False), MAC: seen(stale=True, known=False)}
        with mock.patch.object(judge.L, "conductor_record", waits):
            self.judge.step()
        self.restarted = ""
        self.judge.step()
        closes = {h: [r.body["state"] for r in self.mine.records(HOST) if r.kind == "first-stale" and r.body.get("host") == h]
                  for h in (LINUX, MAC)}
        self.assertEqual(closes, {LINUX: ["open", "closed"], MAC: ["open", "closed"]})

    def test_no_more_records_after_one_the_ledger_did_not_take(self):
        # Each record that waits costs a retry window: one pass must stay below the hang limit.
        calls = []

        def waits(ledger, kind, body):
            calls.append(kind)
            L.write_conductor_record(ledger, kind, body)
            return PushOutcome.PENDING
        with mock.patch.object(judge.L, "conductor_record", waits):
            self.step(outside=True, outside_s=1.0, silent_s=C["stale_limit_s"] + 1)
        self.assertEqual(calls, ["first-outside"])
        self.assertIn("pending", self.why or "")
        # Every verdict is still found.
        self.assertIn(MAC, self.judge.verdicts)
        # The next pass sees it in the clone and does not write it twice.
        self.step(outside=True, outside_s=1.0, silent_s=C["stale_limit_s"] + 1)
        self.assertEqual([b["state"] for b in self.kept("first-outside")], ["open"])
        self.assertEqual([b["state"] for b in self.kept("first-silent")], ["open"])
        self.assertIsNone(self.why)


if __name__ == "__main__":
    unittest.main()
