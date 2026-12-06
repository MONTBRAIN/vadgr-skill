import json
import unittest

import tests.support  # noqa: F401  (puts the skill root on sys.path)

from ledger.records import CONDUCTOR_KINDS, Lease, Record, is_host_id


class RecordFormatTests(unittest.TestCase):
    def test_conductor_kinds_are_the_ones_the_design_lists(self):
        self.assertEqual(
            CONDUCTOR_KINDS,
            {"assignment", "judgement", "retirement", "first-stale", "first-silent", "first-dead", "first-outside",
             "owner-finding", "owner-request", "owner-answer", "defect", "brake"},
        )

    def test_new_record_round_trips_through_one_line(self):
        rec = Record.new("vadgr-win-01", "event", {"what": "built", "n": 3})
        line = rec.to_line()
        self.assertNotIn("\n", line)
        back = Record.from_line(line)
        self.assertEqual(back, rec)
        self.assertFalse(back.opaque)

    def test_record_id_names_the_host_and_is_unique(self):
        a = Record.new("vadgr-win-01", "event", {})
        b = Record.new("vadgr-win-01", "event", {})
        self.assertTrue(a.id.startswith("vadgr-win-01-"))
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(len(a.id) - len("vadgr-win-01-"), 32)

    def test_record_carries_schema_and_utc_time(self):
        rec = Record.new("vadgr-win-01", "event", {})
        obj = json.loads(rec.to_line())
        self.assertEqual(obj["schema"], 1)
        self.assertTrue(obj["at"].endswith("Z"))

    def test_unknown_schema_is_kept_as_opaque(self):
        line = json.dumps({"schema": 9, "id": "x-1", "host": "x", "kind": "new-thing", "body": {}})
        rec = Record.from_line(line)
        self.assertTrue(rec.opaque)
        self.assertEqual(rec.id, "x-1")
        self.assertEqual(rec.to_line(), line)

    def test_unreadable_line_is_opaque_not_an_error(self):
        rec = Record.from_line("{not json")
        self.assertTrue(rec.opaque)
        self.assertIsNone(rec.kind)
        self.assertIsNone(rec.id)


class HostIdTests(unittest.TestCase):
    def test_a_host_id_names_a_folder_every_platform_can_make(self):
        for good in ("vadgr-win-01", "abc", "a" * 40):
            self.assertTrue(is_host_id(good), good)
        for bad in ("ab", "a" * 41, "-ab", "ab-", "Vadgr", "a_b", "a.b", "con", "prn", "aux", "nul", "com1", "lpt9"):
            self.assertFalse(is_host_id(bad), bad)


class LeaseFormatTests(unittest.TestCase):
    def test_lease_round_trips(self):
        lease = Lease(holder="vadgr-win-01", fencing_number=7, sequence=112, duration_s=900)
        back = Lease.from_json(lease.to_json())
        self.assertEqual(back, lease)
        obj = json.loads(lease.to_json())
        self.assertEqual(obj["role"], "conductor")
        self.assertEqual(obj["schema"], 1)

    def test_the_lease_is_one_line(self):
        # Any two different leases then differ on their only line, so any merge conflicts.
        text = Lease(holder="vadgr-win-01", fencing_number=7, sequence=112, duration_s=900).to_json()
        self.assertEqual(text.count("\n"), 1)
        self.assertTrue(text.endswith("\n"))

    def test_next_claim_raises_fencing_and_resets_sequence(self):
        lease = Lease(holder="vadgr-win-01", fencing_number=7, sequence=112, duration_s=900)
        claim = lease.next_claim("vadgr-macos-01")
        self.assertEqual(
            (claim.holder, claim.fencing_number, claim.sequence, claim.duration_s),
            ("vadgr-macos-01", 8, 0, 900),
        )

    def test_bumped_keeps_fencing_and_raises_sequence(self):
        lease = Lease(holder="vadgr-win-01", fencing_number=7, sequence=112, duration_s=900)
        bumped = lease.bumped()
        self.assertEqual((bumped.holder, bumped.fencing_number, bumped.sequence), ("vadgr-win-01", 7, 113))


if __name__ == "__main__":
    unittest.main()
