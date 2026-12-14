"""The brake of the oracle: two events within one evidence soak, lifted by a soak with none."""

import unittest
from datetime import datetime, timedelta, timezone

from ledger.records import Record
from oracle.brake import Brake, brake
from oracle.defects import Defect

DAY = 86400
SOAK = 7 * DAY
T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)


def at(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def defect(seconds: float, minor: str = "0.7.8", weight: int = 1, key: str | None = None, again: tuple = ()) -> Defect:
    return Defect(key or f"revert:{seconds}", "vadgr", (minor,) if minor else (), at(seconds), weight,
                  ("revert",) if weight == 1 else ("quiet-fix",), (key or f"revert:{seconds}",),
                  tuple(at(s) for s in (seconds, *again)))


def run(defects, now: float) -> Brake:
    return brake(defects, at(now), 2, SOAK)


class BrakeTests(unittest.TestCase):
    def test_one_event_changes_nothing(self):
        self.assertEqual(run([defect(0)], 1).state, "off")

    def test_two_exactly_one_soak_apart_trip_it(self):
        got = run([defect(0, "0.7.8"), defect(SOAK, "0.7.9")], SOAK + 1)
        self.assertEqual(got, Brake("on", at(SOAK), at(2 * SOAK), ("vadgr 0.7.8", "vadgr 0.7.9")))

    def test_two_more_than_a_soak_apart_do_not(self):
        self.assertEqual(run([defect(0), defect(SOAK + 1)], SOAK + 2).state, "off")

    def test_a_new_signal_of_one_defect_never_lifts_a_brake_that_is_on(self):
        before = run([defect(0), defect(SOAK)], SOAK + DAY)
        after = run([defect(0), defect(SOAK, again=(SOAK + DAY / 2,))], SOAK + DAY)
        self.assertEqual((before.state, before.lifts_after), ("on", at(2 * SOAK)))
        self.assertEqual((after.state, after.tripped_at, after.lifts_after), ("on", at(SOAK), at(2 * SOAK + DAY / 2)))

    def test_a_new_signal_of_a_defect_long_over_is_an_event_now(self):
        old = defect(0, again=(9 * SOAK,))
        self.assertEqual(run([old], 9 * SOAK + 1).state, "off")
        self.assertEqual(run([old, defect(9 * SOAK + DAY)], 10 * SOAK).state, "on")

    def test_the_signals_of_one_defect_are_one_event(self):
        self.assertEqual(run([defect(0, again=(DAY, 2 * DAY))], 3 * DAY).state, "off")

    def test_a_signal_of_a_time_to_come_hides_no_earlier_one(self):
        self.assertEqual(run([defect(0), defect(DAY, again=(40 * SOAK,))], 2 * DAY).state, "on")

    def test_a_quiet_fix_alone_trips_it(self):
        got = run([defect(0, weight=2)], 1)
        self.assertEqual(got, Brake("on", at(0), at(SOAK), ("vadgr 0.7.8",)))

    def test_it_lifts_after_more_than_a_soak_and_not_at_exactly_one(self):
        two = [defect(0), defect(DAY)]
        self.assertEqual(run(two, DAY + SOAK).state, "on")
        self.assertEqual(run(two, DAY + SOAK + 1), Brake("off", None, None, ()))

    def test_a_gap_of_exactly_one_soak_keeps_it(self):
        got = run([defect(0), defect(DAY), defect(DAY + SOAK)], DAY + SOAK + 1)
        self.assertEqual((got.state, got.tripped_at), ("on", at(DAY)))

    def test_a_third_event_inside_the_soak_keeps_it_and_since_and_adds_its_minor(self):
        got = run([defect(0, "0.7.8"), defect(DAY, "0.7.8"), defect(5 * DAY, "0.6.2")], 5 * DAY + 1)
        self.assertEqual(got, Brake("on", at(DAY), at(5 * DAY + SOAK), ("vadgr 0.6.2", "vadgr 0.7.8")))

    def test_a_brake_lifted_before_an_event_starts_again(self):
        got = run([defect(0), defect(DAY), defect(DAY + SOAK + 1, "0.9.1")], DAY + SOAK + 2)
        self.assertEqual(got.state, "off")
        got = run([defect(0), defect(DAY), defect(DAY + SOAK + 1, "0.9.1"), defect(DAY + SOAK + 2, "0.9.1")], DAY + SOAK + 3)
        self.assertEqual(got, Brake("on", at(DAY + SOAK + 2), at(DAY + 2 * SOAK + 2), ("vadgr 0.9.1",)))

    def test_a_defect_after_now_does_not_count(self):
        self.assertEqual(run([defect(0), defect(DAY)], DAY / 2).state, "off")
        self.assertEqual(run([defect(0), defect(DAY), defect(2 * DAY)], DAY).tripped_at, at(DAY))

    def test_an_empty_minor_is_never_braked(self):
        got = run([defect(0, ""), defect(DAY, "0.7.8")], DAY + 1)
        self.assertEqual(got.minors, ("vadgr 0.7.8",))

    def test_a_braked_minor_names_its_repository(self):
        mobile = Defect("revert:m", "vadgr-mobile", ("0.7.8",), at(DAY), 1, ("revert",), ("revert:m",), (at(DAY),))
        self.assertEqual(run([defect(0, "0.7.8"), mobile], DAY + 1).minors, ("vadgr 0.7.8", "vadgr-mobile 0.7.8"))

    def test_order_is_by_time_then_key(self):
        a, b = defect(0, "0.7.8", key="b"), defect(0, "0.6.1", key="a")
        self.assertEqual(run([a, b], 1), run([b, a], 1))


def brake_record(n, state="on", tripped="2027-01-01T00:00:00Z", minors=("0.7.8",)):
    body = {"state": state, "tripped_at": tripped if state == "on" else None, "lifts_after": None, "minors": list(minors),
            "lease": [3, n]}
    return Record(f"h-{n}", "vadgr-win-01", "brake", "", body)


if __name__ == "__main__":
    unittest.main()
