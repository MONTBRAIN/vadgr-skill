import unittest
from unittest import mock

from tests import support  # noqa: F401  puts the skill on the path

from fleet.chore import Fleet
from supervisor.cycle import SAME


class ChoreTests(unittest.TestCase):
    def setUp(self):
        self.now, self.judged, self.handed = 100.0, [], []
        self.judge = mock.Mock(verdicts={"h": "v"}, hiding=[], lost_machines=[], unreadable=[])
        self.judge.step.side_effect = lambda: self.judged.append(self.now)
        self.hand = mock.Mock(without=[])
        self.hand.step.side_effect = lambda verdicts: self.handed.append(verdicts)
        self.fleet = Fleet(self.judge, self.hand, interval_s=120, monotonic=lambda: self.now)

    def test_at_the_cadence_and_the_hand_after_the_judge(self):
        for _ in range(5):
            self.fleet.step()
            self.now += 60
        self.assertEqual(self.judged, [100.0, 220.0, 340.0])
        self.assertEqual([self.fleet.step() for _ in range(2)], [None, SAME])
        self.assertEqual(self.handed, [{"h": "v"}] * 3)

    def test_what_could_not_be_read_hands_nothing_on(self):
        self.judge.step.side_effect = lambda: "no route"
        self.assertEqual(self.fleet.step(), "no route")
        self.assertEqual(self.handed, [])

    def test_what_the_owner_needs_goes_to_the_hand_after_each_pass(self):
        self.judge.hiding, self.judge.lost_machines, self.judge.unreadable = [], ["m2"], []
        self.fleet.step()
        self.hand.tell.assert_called_once_with(["machine m2 is gone"])

    def test_nothing_is_told_while_a_host_is_not_known(self):
        from fleet.verdicts import Verdict
        self.judge.verdicts = {"h": Verdict("unknown", "not watched for long enough")}
        self.judge.hiding, self.judge.lost_machines, self.judge.unreadable = [], [], []
        self.fleet.step()
        self.hand.tell.assert_not_called()

    def test_the_reason_of_the_hand_is_told(self):
        self.hand.step.side_effect = lambda verdicts: "no date"
        self.assertEqual(self.fleet.step(), "no date")

    def test_the_lines_for_the_owner(self):
        self.judge.hiding, self.judge.lost_machines, self.judge.unreadable = ["vadgr-macos-01"], ["m2"], ["vadgr-linux-01"]
        self.hand.without = ["no host for macos: item-1"]
        self.assertEqual(self.fleet.needs_you(), ["vadgr-macos-01 does not count its time past the retirement window", "machine m2 is gone",
                                                  "a record of vadgr-linux-01 cannot be read", "no host for macos: item-1"])


if __name__ == "__main__":
    unittest.main()
