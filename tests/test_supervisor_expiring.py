import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.support import RemoteCase

from commands.expiry import NAMES, Expiry
from supervisor.expiring import Expiring

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
HOST = "host-a"


class ExpiringTests(RemoteCase):
    def setUp(self):
        super().setUp()
        self.mine = self.joined(HOST, holder=HOST)
        self.mono, self.reads = 0.0, 0
        self.found = {"GitHub token": 300, "tailnet key": None, "agent login": 200}
        self.watch = self.new()

    def new(self):
        return Expiring(self.mine, self.read, now=lambda: NOW + timedelta(seconds=self.mono), monotonic=lambda: self.mono, interval_s=3600)

    def read(self):
        self.reads += 1
        out = []
        for name, left in self.found.items():
            if isinstance(left, (int, float)):
                out.append(Expiry(name, "date", NOW + timedelta(days=left)))
            else:
                out.append(Expiry(name, "unknown" if left == "?" else "none", None))
        return out

    def dates(self):
        return [r.body["dates"] for r in self.mine.records(HOST) if r.kind == "expiry"]

    def step(self, after=3600) -> dict[str, str]:
        self.mono += after
        said = {name: self.watch.of(name)() for name in NAMES}
        return {name: why for name, why in said.items() if why is not None}

    def test_the_dates_are_read_at_the_start_and_once_for_each_interval(self):
        self.assertEqual(self.step(0), {})
        self.step(3599)
        self.assertEqual(self.reads, 1)
        self.step(1)
        self.assertEqual((self.reads, len(self.dates())), (2, 1))

    def test_a_renewed_and_a_moved_date_are_recorded_and_one_of_the_same_day_is_not(self):
        self.step()
        for left in (500, 100, 100.2):
            self.found["agent login"] = left
            self.step()
        self.assertEqual([d["agent login"][:10] for d in self.dates()], ["2027-07-02", "2028-04-27", "2027-03-24"])

    def test_each_date_is_told_by_itself_from_two_weeks_before_it_until_it_is_renewed(self):
        self.found.update({"GitHub token": 14.5, "agent login": 30})
        self.assertEqual(self.step(0), {})
        self.assertEqual(self.step(86400), {"GitHub token": "the GitHub token ends on 2026-12-29"})
        self.assertEqual(self.step(60), {"GitHub token": "the GitHub token ends on 2026-12-29"})       # between two reads too
        self.found["agent login"] = -1
        self.assertEqual(self.step(), {"GitHub token": "the GitHub token ends on 2026-12-29",
                                       "agent login": "the agent login ended on 2026-12-13"})
        self.found.update({"GitHub token": 400, "agent login": 30})
        self.assertEqual(self.step(), {})

    def test_a_date_that_cannot_be_read_now_keeps_the_one_before(self):
        self.found["GitHub token"] = 10
        told = self.step()
        self.found["GitHub token"] = "?"
        self.assertEqual((self.step(), len(self.dates())), (told, 1))
        self.watch = self.new()                              # nor over a restart
        self.assertEqual((self.step(), len(self.dates())), (told, 1))

    def test_a_look_that_fails_ends_no_condition(self):
        self.found["GitHub token"] = 10
        told = self.step()
        for what in ("read", "append"):
            watch = self.watch = self.new()                  # it knows no date yet
            broken = mock.patch.object(watch, "_read", side_effect=OSError("x")) if what == "read" else \
                mock.patch.object(self.mine, "append", side_effect=OSError("disk"))
            self.found["agent login"] += 5                   # so there is something to record
            with broken, self.assertRaises(OSError):
                watch.of("GitHub token")()
            self.assertEqual(self.step(60), told, what)

    def test_one_that_nobody_ever_read_is_unknown_and_no_condition(self):
        self.found["tailnet key"] = "?"
        self.assertEqual(self.step(), {})
        self.assertEqual(self.dates()[0]["tailnet key"], "unknown")

    def test_one_that_has_no_end_any_more_is_recorded_so(self):
        self.found["GitHub token"] = 10
        self.step()
        self.found["GitHub token"] = None
        self.assertEqual(self.step(), {})
        self.assertEqual(self.dates()[-1]["GitHub token"], "none")

    def test_a_record_with_no_dates_is_none(self):
        self.mine.append("expiry", {"dates": "soon"})
        self.assertEqual(self.step(), {})
        self.assertEqual(len(self.dates()), 2)

if __name__ == "__main__":
    unittest.main()
