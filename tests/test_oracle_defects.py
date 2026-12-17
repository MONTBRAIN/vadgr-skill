"""The defects of the oracle: the minor plus the chain of commits that fixed it."""

import unittest

from oracle.defects import defects
from oracle.signals import Signal


def sig(kind: str, minor: str, at: str, commits: set, source: str, repo: str = "vadgr") -> Signal:
    weight = 2 if kind == "quiet-fix" else 1
    return Signal(kind, repo, minor, at, frozenset(commits), weight, source)


REVERT = sig("revert", "0.7.8", "2027-01-02T00:00:00Z", {"c1", "r1"}, "revert:c1")
FIX = sig("quiet-fix", "0.7.8", "2027-01-01T00:00:00Z", {"r1"}, "quiet-fix:r1")
PATCH = sig("patch", "0.7.9", "2027-01-03T00:00:00Z", {"c1", "x"}, "patch:v0.7.9")


class DefectTests(unittest.TestCase):
    def test_a_revert_and_its_patch_are_one_defect_of_weight_one(self):
        (one,) = defects([REVERT, PATCH])
        self.assertEqual((one.weight, one.kinds, one.minors, one.at, one.key),
                         (1, ("patch", "revert"), ("0.7.8",), REVERT.at, "revert:c1"))

    def test_a_quiet_fix_weighs_two_and_still_two_with_its_patch_and_revert(self):
        self.assertEqual([d.weight for d in defects([FIX])], [2])
        (one,) = defects([FIX, REVERT, PATCH])
        self.assertEqual((one.weight, one.key), (2, "quiet-fix:r1"))

    def test_two_unrelated_reverts_are_two(self):
        other = sig("revert", "0.7.8", "2027-01-02T01:00:00Z", {"c2", "r2"}, "revert:c2")
        self.assertEqual(len(defects([REVERT, other])), 2)

    def test_one_commit_that_reverts_two_is_two_and_its_patch_is_taken_by_both(self):
        one = sig("revert", "0.7.8", "2027-01-02T00:00:00Z", {"c1", "r1"}, "revert:c1:r1")
        two = sig("revert", "0.8.0", "2027-01-02T00:00:00Z", {"c1", "r2"}, "revert:c1:r2")
        patch = sig("patch", "0.8.1", "2027-01-03T00:00:00Z", {"c1"}, "patch:v0.8.1")
        found = defects([one, two, patch])
        self.assertEqual([(d.key, d.minors, d.weight) for d in found],
                         [("revert:c1:r1", ("0.7.8",), 1), ("revert:c1:r2", ("0.8.0",), 1)])
        self.assertTrue(all("patch" in d.kinds for d in found))

    def test_another_signal_on_the_revert_commit_joins_its_two_signals(self):
        # A failed gate on that commit, or a quiet fix that it is, holds it as a commit of its own:
        # one defect, as before the split, and never fewer.
        one = sig("revert", "0.7.8", "2027-01-02T00:00:00Z", {"c1", "r1"}, "revert:c1:r1")
        two = sig("revert", "0.8.0", "2027-01-02T00:00:00Z", {"c1", "r2"}, "revert:c1:r2")
        gate = sig("failed-gate", "0.8.1", "2027-01-02T01:00:00Z", {"c1"}, "failed-gate:7")
        (only,) = defects([one, two, gate])
        self.assertEqual((only.key, only.minors), ("revert:c1:r1", ("0.7.8", "0.8.0", "0.8.1")))

    def test_its_minors_hold_the_newest_release_that_shipped_it(self):
        late = Signal("revert", "vadgr", "0.7.8", "2027-01-02T00:00:00Z", frozenset({"c1", "r1"}), 1, "revert:c1", "0.8.0")
        patch = sig("patch", "0.8.1", "2027-01-03T00:00:00Z", {"x"}, "patch:v0.8.1")
        (one,) = defects([late, patch])
        self.assertEqual((one.minors, "patch" in one.kinds), (("0.7.8", "0.8.0"), True))

    def test_a_revert_of_a_revert_joins_it(self):
        again = sig("revert", "0.7.8", "2027-01-04T00:00:00Z", {"c9", "c1"}, "revert:c9")
        self.assertEqual([d.key for d in defects([REVERT, again])], ["revert:c1"])

    def test_one_patch_of_two_chains_leaves_two(self):
        other = sig("revert", "0.7.8", "2027-01-02T01:00:00Z", {"c2", "r2"}, "revert:c2")
        patch = sig("patch", "0.7.9", "2027-01-03T00:00:00Z", {"c1", "c2"}, "patch:v0.7.9")
        found = defects([REVERT, other, patch])
        self.assertEqual(sorted(d.key for d in found), ["revert:c1", "revert:c2"])
        self.assertTrue(all("patch" in d.kinds for d in found))

    def test_a_patch_attaches_by_its_line_without_a_shared_commit(self):
        regression = sig("regression", "0.7.8", "2027-01-02T00:00:00Z", {"head"}, "regression:i:linux:A1")
        (one,) = defects([regression, PATCH])
        self.assertEqual(one.kinds, ("patch", "regression"))

    def test_a_patch_of_another_line_or_repository_does_not_attach(self):
        for patch in (sig("patch", "0.8.1", "2027-01-03T00:00:00Z", {"y"}, "patch:v0.8.1"),
                      sig("patch", "0.7.9", "2027-01-03T00:00:00Z", {"c1"}, "patch:v0.7.9", repo="vadgr-mobile")):
            self.assertEqual(len(defects([REVERT, patch])), 2, patch)

    def test_an_old_defect_takes_the_lowest_later_patch_and_a_second_later_patch_is_a_defect_of_its_own(self):
        second = sig("patch", "0.7.10", "2027-01-04T00:00:00Z", {"y"}, "patch:v0.7.10")
        found = {d.key: d for d in defects([REVERT, second, PATCH])}
        self.assertEqual(sorted(found), ["patch:v0.7.10", "revert:c1"])
        self.assertIn("patch:v0.7.9", found["revert:c1"].sources)

    def test_a_patch_before_the_defect_is_not_its_patch(self):
        late = sig("regression", "0.7.8", "2027-01-04T00:00:00Z", {"head"}, "regression:i:linux:A1")
        found = defects([late, PATCH])
        self.assertEqual(sorted(d.key for d in found), ["patch:v0.7.9", "regression:i:linux:A1"])

    def test_a_patch_of_another_line_with_a_higher_third_digit_does_not_attach(self):
        old = sig("revert", "0.6.1", "2027-01-02T00:00:00Z", {"c4", "r4"}, "revert:c4")
        self.assertEqual(len(defects([old, PATCH])), 2)

    def test_signals_of_two_repositories_sharing_a_commit_are_two(self):
        twin = sig("revert", "0.7.8", "2027-01-02T00:00:00Z", {"c1", "r1"}, "revert:c1", repo="vadgr-mobile")
        self.assertEqual(len(defects([REVERT, twin])), 2)

    def test_a_patch_that_a_defect_took_hides_no_patch_of_another_repository(self):
        twin = sig("patch", "0.7.9", "2027-01-03T00:00:00Z", {"z"}, "patch:v0.7.9", repo="vadgr-mobile")
        found = defects([REVERT, PATCH, twin])
        self.assertEqual([(d.repo, d.key) for d in found], [("vadgr", "revert:c1"), ("vadgr-mobile", "patch:v0.7.9")])

    def test_a_new_signal_of_an_old_defect_is_an_event_now(self):
        # A message may name any older commit, so a new revert could else take the time of a defect long over.
        late = sig("revert", "0.7.8", "2027-03-01T00:00:00Z", {"r1", "c9"}, "revert:c9")
        (one,) = defects([FIX, late])
        self.assertEqual((one.key, one.at, one.times, one.weight), ("quiet-fix:r1", FIX.at, (FIX.at, late.at), 2))

    def test_the_patch_of_a_defect_moves_neither_its_time_nor_its_key(self):
        (one,) = defects([FIX, REVERT, PATCH])
        self.assertEqual((one.key, one.at, one.times), ("quiet-fix:r1", FIX.at, (FIX.at, REVERT.at)))

    def test_a_lone_patch_is_one_defect_with_its_own_minor(self):
        (one,) = defects([PATCH])
        self.assertEqual((one.key, one.minors, one.weight, one.at, one.times), ("patch:v0.7.9", ("0.7.9",), 1, PATCH.at, (PATCH.at,)))

    def test_a_defect_that_gains_an_earlier_signal_changes_key(self):
        self.assertEqual(defects([REVERT])[0].key, "revert:c1")
        self.assertEqual(defects([REVERT, FIX])[0].key, "quiet-fix:r1")

    def test_an_empty_minor_is_not_listed(self):
        unreleased = sig("revert", "", "2027-01-02T00:00:00Z", {"c3", "r3"}, "revert:c3")
        self.assertEqual(defects([unreleased])[0].minors, ())


if __name__ == "__main__":
    unittest.main()
