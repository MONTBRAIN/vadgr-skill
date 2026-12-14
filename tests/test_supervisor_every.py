import unittest

from supervisor.cycle import SAME
from supervisor.every import Every


class EveryTests(unittest.TestCase):
    def test_it_looks_at_the_start_and_once_for_each_interval(self):
        at, said = [0.0], iter(["wrong", None])
        every = Every(lambda: next(said), interval_s=10, monotonic=lambda: at[0])
        self.assertEqual(every.step(), "wrong")
        at[0] = 9.9
        self.assertIs(every.step(), SAME)         # what it said before holds
        at[0] = 10
        self.assertIsNone(every.step())

    def test_a_look_that_fails_waits_for_its_interval_too(self):
        at, looks = [0.0], []

        def look():
            looks.append(1)
            raise OSError("no answer")
        every = Every(look, interval_s=10, monotonic=lambda: at[0])
        self.assertRaises(OSError, every.step)
        self.assertIs(every.step(), SAME)
        self.assertEqual(len(looks), 1)
