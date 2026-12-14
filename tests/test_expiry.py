import json
import unittest
from datetime import datetime, timedelta, timezone

from tests.control_support import VERSION_ONE
from tests.support import RemoteCase
from tests.test_status import NOW, FakeView, lines, record

from commands import expiry as E
from commands.probes import Call
from commands.protections import Answer
from commands.view import Halt

DAY = 86400
UTC = timezone.utc


class FakeApi:
    def __init__(self, header=None, status=200):
        self.headers = {} if header is None else {"github-authentication-token-expiration": header}
        self.status = status

    def get(self, path):
        return Answer(self.status, {"login": "x"}, self.headers)


class Tools:
    def __init__(self, key="2027-03-01T10:00:00Z", login="2027-01-02T03:04:05.678Z", logged_in=True, running=True):
        self.tail = {"BackendState": "Running" if running else "NeedsLogin",
                     "Self": {"HostName": "M1", "TailscaleIPs": [], "Online": True}}
        if key is not None:
            self.tail["Self"]["KeyExpiry"] = key
        self.auth = {"loggedIn": logged_in, "email": "fleet@secret.example"}
        if login is not None:
            self.auth["loginExpiresAt"] = login
        self.fail: set[str] = set()

    def __call__(self, args, timeout_s):
        if args[0] in self.fail:
            return Call(None, "", "absent")
        return Call(0, json.dumps(self.tail if args[0] == "tailscale" else self.auth), "")


def read(api=None, tools=None) -> dict[str, tuple[str, datetime | None]]:
    return {e.name: (e.state, e.at) for e in E.read(api or FakeApi(), tools or Tools())}


class ReadTests(unittest.TestCase):
    def test_read(self):
        got = read(FakeApi("2026-12-30 12:00:00 UTC"))
        self.assertEqual(got, {
            "GitHub token": ("date", datetime(2026, 12, 30, 12, tzinfo=UTC)),
            "tailnet key": ("date", datetime(2027, 3, 1, 10, tzinfo=UTC)),
            "agent login": ("date", datetime(2027, 1, 2, 3, 4, 5, 678000, tzinfo=UTC))})

    def test_a_credential_without_an_end_is_none(self):
        self.assertEqual(read(FakeApi())["GitHub token"], ("none", None))
        self.assertEqual(read(tools=Tools(key=None))["tailnet key"], ("none", None))

    def test_a_github_time_with_an_offset(self):
        self.assertEqual(read(FakeApi("2026-12-30 12:00:00 -0500"))["GitHub token"],
                         ("date", datetime(2026, 12, 30, 17, tzinfo=UTC)))

    def test_unreadable_is_unknown_and_never_none(self):
        for api in (FakeApi("soon"), FakeApi(""), FakeApi("2026-13-40 12:00:00 UTC"), FakeApi(status=500),
                    FakeApi(status=None), FakeApi("2026-12-30 12:00:00 UTC", status=401)):
            self.assertEqual(read(api)["GitHub token"], ("unknown", None))
        for key in ("", "x", 5, [], False, "2027-03-01", "2027-03-01T10:00:00"):
            self.assertEqual(read(tools=Tools(key=key))["tailnet key"], ("unknown", None), key)
        self.assertEqual(read(tools=Tools(running=False))["tailnet key"], ("unknown", None))
        for login in (None, "", "x", 5):
            self.assertEqual(read(tools=Tools(login=login))["agent login"], ("unknown", None), login)
        self.assertEqual(read(tools=Tools(logged_in=False))["agent login"], ("unknown", None))

    def test_an_absent_tool_is_unknown(self):
        tools = Tools()
        tools.fail = {"tailscale", "claude"}
        got = read(tools=tools)
        self.assertEqual((got["tailnet key"][0], got["agent login"][0]), ("unknown", "unknown"))


class PlanTests(unittest.TestCase):
    def test_the_day_that_the_owner_wrote(self):
        self.assertEqual(E.plan({"plan": {"name": "team", "renews": "2027-06-01"}}), E.Expiry("plan period", "date", datetime(2027, 6, 1, tzinfo=timezone.utc)))
        self.assertEqual(E.plan({"plan": {"renews": "20270601"}}).at, datetime(2027, 6, 1, tzinfo=timezone.utc))       # any date of ISO 8601
        for found in (None, {}, {"plan": "team"}, {"plan": {}}, {"plan": {"renews": "soon"}}, {"plan": {"renews": 3}}, {"plan": {"renews": "2027-02-30"}}):
            self.assertEqual(E.plan(found), E.Expiry("plan period", "unknown", None), found)


class RecordTests(RemoteCase):
    DATES = [E.Expiry("GitHub token", "none", None), E.Expiry("tailnet key", "date", datetime(2027, 3, 1, 10, tzinfo=UTC)),
             E.Expiry("agent login", "unknown", None)]

    def test_the_body(self):
        led = self.joined("vadgr-win-01")
        E.record(led, self.DATES)
        self.assertEqual([r.body for r in led.records("vadgr-win-01") if r.kind == "expiry"],
                         [{"dates": {"GitHub token": "none", "tailnet key": "2027-03-01T10:00:00Z",
                                     "agent login": "unknown"}}])

    def test_record_only_a_change(self):
        led = self.joined("vadgr-win-01")
        E.record(led, self.DATES)
        E.record(led, self.DATES)
        self.assertEqual(led.pending(), 1)
        E.record(led, self.DATES[:2])
        self.assertEqual(led.pending(), 2)

    def test_only_dates_are_recorded(self):
        led = self.joined("vadgr-win-01")
        E.record(led, E.read(FakeApi("2026-12-30 12:00:00 UTC"), Tools()))
        self.assertNotIn("secret.example", led.own_file().read_text(encoding="utf-8"))


def stamp(seconds: int) -> str:
    return (NOW + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


class DueTests(unittest.TestCase):
    def due(self, value, lead=60 * DAY):
        return E.due({"dates": {"tailnet key": value}}, lead, NOW)

    def test_due(self):
        self.assertEqual(self.due(stamp(60 * DAY + 1)), [])
        self.assertEqual(self.due(stamp(60 * DAY)), [("tailnet key", 60)])
        self.assertEqual(self.due(stamp(12 * DAY + 5)), [("tailnet key", 12)])
        self.assertEqual(self.due(stamp(5)), [("tailnet key", 0)])
        self.assertEqual(self.due(stamp(0)), [("tailnet key", -1)])
        self.assertEqual(self.due(stamp(-40 * DAY)), [("tailnet key", -1)])
        self.assertEqual(self.due("none"), [])
        self.assertEqual(self.due("unknown"), [("tailnet key", None)])

    def test_the_lead_is_the_one_given(self):
        self.assertEqual(self.due(stamp(12 * DAY), lead=DAY), [])

    def test_a_malformed_record_is_unknown_not_an_error(self):
        for value in (5, None, [], {}, "", "2027", True):
            self.assertEqual(self.due(value), [("tailnet key", None)], value)
        for body in ({}, {"dates": 5}, {"dates": []}, {"dates": None}):
            self.assertEqual(E.due(body, DAY, NOW), [("credentials", None)], body)
        self.assertEqual(E.due({"dates": {}}, DAY, NOW), [])


def dates(host_id: str, **values) -> dict:
    names = {"token": "GitHub token", "key": "tailnet key", "login": "agent login"}
    return {host_id: [record(host_id, "expiry", 9, {"dates": {names[k]: v for k, v in values.items()}})]}


class ExpiryView(FakeView):
    lead = 60 * DAY

    def expiry_lead_s(self):
        return self.lead


class StatusTests(unittest.TestCase):
    def test_status_needs_you(self):
        view = ExpiryView(records={**dates("vadgr-win-01", token=stamp(-5), key=stamp(12 * DAY + 5), login="none"),
                                   **dates("vadgr-macos-01", login="unknown")})
        out = lines(view)
        self.assertEqual(out[:4], ["NEEDS YOU: 3", "win-01 GitHub token ended", "win-01 tailnet key ends 12d",
                                   "macos-01 agent login end unknown"])
        self.assertEqual(out[8:], ["ceiling L4, brake -", "lessons open: 0"])

    def test_nothing_due_prints_nothing(self):
        out = lines(ExpiryView(records=dates("vadgr-win-01", key=stamp(400 * DAY), token="none")))
        self.assertFalse(any("NEEDS" in l for l in out))
        self.assertFalse(any("NEEDS" in l for l in lines(ExpiryView())))

    def test_less_than_a_day_is_today(self):
        self.assertIn("win-01 tailnet key ends today", lines(ExpiryView(records=dates("vadgr-win-01", key=stamp(50)))))

    def test_it_comes_after_halt(self):
        out = lines(ExpiryView(halt=Halt("O", "w"), records=dates("vadgr-win-01", key=stamp(50))))
        self.assertEqual((out[0][:4], out[1]), ("HALT", "NEEDS YOU: 1"))

    def test_only_the_latest_record_counts(self):
        view = ExpiryView(records={"vadgr-win-01": [
            record("vadgr-win-01", "expiry", 99, {"dates": {"tailnet key": stamp(5)}}),
            record("vadgr-win-01", "expiry", 9, {"dates": {"tailnet key": stamp(300 * DAY)}}),
            record("vadgr-win-01", "event", 1)]})
        self.assertFalse(any("NEEDS" in l for l in lines(view)))

    def test_the_cut_and_the_phone(self):
        view = ExpiryView(records={k: v for h in VERSION_ONE["hosts"]
                                   for k, v in dates(h["host_id"], token="unknown", key=stamp(5 * DAY), login=stamp(DAY + 1)).items()})
        out = lines(view)
        self.assertEqual(out[0], "NEEDS YOU: 12")
        self.assertEqual(out[1:6], ["win-01 agent login ends 1d", "wsl-01 agent login ends 1d",
                                    "linux-01 agent login ends 1d", "macos-01 agent login ends 1d", "+8 more"])
        self.assertLessEqual(len(out), 15)
        self.assertTrue(all(len(l) <= 40 for l in out))

    def test_the_lead_comes_from_the_constants(self):
        view = ExpiryView(records=dates("vadgr-win-01", key=stamp(30 * DAY)))
        view.lead = DAY
        self.assertFalse(any("NEEDS" in l for l in lines(view)))

    def test_a_name_from_a_record_cannot_reach_the_terminal(self):
        view = ExpiryView(records={"vadgr-win-01": [record("vadgr-win-01", "expiry", 9, {"dates": {
            "x" + chr(27) + "[2J": "unknown"}})]})
        self.assertTrue(all(32 <= ord(c) < 127 for l in lines(view) for c in l))


if __name__ == "__main__":
    unittest.main()
