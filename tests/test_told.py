import unittest
from datetime import datetime, timedelta, timezone

from commands import told as T
from ledger.records import Record

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def row(condition, age_s=60, *, why="w", opaque=False, **more) -> Record:
    at = (NOW - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return Record(id=f"{condition}-{age_s}", host="host-a", kind="escalation", at=at,
                  body={"condition": condition, "why": why, **more}, opaque=opaque)


def shown(*rows) -> list[str]:
    return [r.body["condition"] for r in T.shown(list(rows), NOW)]


class ToldTests(unittest.TestCase):
    def test_what_lasts_is_shown_until_it_ends_whatever_its_age(self):
        old = row("snapshots", 9 * 86400, state="set")
        self.assertEqual(shown(old), ["snapshots"])
        self.assertEqual(T.lasting([old]), {"snapshots": old})
        ended = row("snapshots", 60, state="cleared")
        self.assertEqual((shown(old, ended), T.lasting([old, ended])), ([], {}))
        self.assertEqual(shown(old, ended, row("snapshots", 5, state="set")), ["snapshots"])

    def test_a_report_of_one_time_is_shown_for_a_day_and_lasts_never(self):
        self.assertEqual(shown(row("canary-bad", 86400)), ["canary-bad"])
        self.assertEqual(shown(row("canary-bad", 86401)), [])
        self.assertEqual(T.lasting([row("canary-bad")]), {})

    def test_a_state_that_nobody_can_read_still_lasts(self):
        for state in (None, 5, "over", []):
            self.assertEqual(shown(row("x", 9 * 86400, state=state)), ["x"], state)

    def test_a_time_that_cannot_be_read_is_shown(self):
        bad = Record(id="b", host="host-a", kind="escalation", at="soon", body={"condition": "x", "why": "w"})
        self.assertEqual(shown(bad), ["x"])

    def test_the_newest_first_and_only_whole_escalations(self):
        other = Record(id="o", host="host-a", kind="stop", at="", body={"condition": "stop", "state": "set"})
        self.assertEqual(shown(row("a", 300), other, row("z", 200, opaque=True), row(["n"]), row("b", 100)), ["b", "a"])

    def test_the_line_for_the_owner_is_the_newest_of_a_conductor_that_the_map_names(self):
        def said(host, lines, lease):
            return Record(id=f"{9 - lease[0]}", host=host, kind="judgement", at="", body={"what": "needs-you", "lines": lines, "lease": lease})
        rows = [said("host-a", ["old"], [1, 1]), said("host-b", ["new", 5], [2, 1]), said("stranger", ["bad"], [3, 1])]
        self.assertEqual(T.for_owner(rows, ["host-a", "host-b"]), ["new"])
        self.assertEqual(T.for_owner([said("host-a", "text", [1, 1])], ["host-a"]), [])
        self.assertEqual(T.for_owner([], ["host-a"]), [])


if __name__ == "__main__":
    unittest.main()
