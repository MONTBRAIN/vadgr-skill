import json
import unittest

import tests.support  # noqa: F401  (puts the skill root on sys.path)

from ledger.records import CONDUCTOR_KINDS, Lease


class RecordFormatTests(unittest.TestCase):
    def test_conductor_kinds_are_the_ones_the_design_lists(self):
        self.assertEqual(
            CONDUCTOR_KINDS,
            {"assignment", "judgement", "retirement", "first-stale", "first-silent", "first-dead", "first-outside",
             "owner-finding", "owner-request", "owner-answer", "defect", "brake"},
        )


class LeaseFormatTests(unittest.TestCase):
    def test_lease_round_trips(self):
        lease = Lease(holder="vadgr-win-01", fencing_number=7, sequence=112, duration_s=900)
        back = Lease.from_json(lease.to_json())
        self.assertEqual(back, lease)
        obj = json.loads(lease.to_json())
        self.assertEqual(obj["role"], "conductor")
        self.assertEqual(obj["schema"], 1)

    def test_a_lease_too_deep_to_read_is_a_value_error(self):
        with self.assertRaises(ValueError):
            Lease.from_json("[" * 100000 + "]" * 100000)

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
