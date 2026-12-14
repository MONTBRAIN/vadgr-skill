import json
import socket
import threading
import unittest
from datetime import datetime, timedelta, timezone

from tests import support  # noqa: F401  puts the skill on the path
from tests.control_support import VERSION_ONE

from commands.probes import Call, Probe
from commands.view import Halt
from ledger.records import Record
from ledger.store import LedgerUnreachable
from supervisor import preflight as P
from supervisor.preflight import Inputs, Verdict, check

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
HOST = "vadgr-win-01"


def stop(kind: str, state="set", until=None, reason="why") -> Record:
    return Record(id=f"{kind}-{state}", host=HOST, kind="stop", at="2026-11-30T11:00:00Z",
                  body={"stop": kind, "state": state, "until": until, "reason": reason})


def later(seconds: int) -> str:
    return (NOW + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    """A world in which a session may start. Each test breaks one thing."""

    def __init__(self):
        self.hosts = VERSION_ONE
        self.enabled = True
        self.out = None
        self.reachable = True
        self.halt = None
        self.records = []
        self.quota = (4000, 0)
        self.model = Probe("pass", "")
        self.agent = Probe("pass", "")

    def refresh(self):
        if not self.reachable:
            raise LedgerUnreachable("down")

    def inputs(self) -> Inputs:
        return Inputs(host_id=HOST, refresh=self.refresh, host_map=lambda: self.hosts, enabled=lambda: self.enabled,
                      halted=lambda: self.halt, records=lambda host: self.records, quota=lambda: self.quota,
                      model=lambda: self.model, agent=lambda: self.agent, now=lambda: NOW, out=lambda: self.out)


def verdict(**changes) -> Verdict:
    w = World()
    for key, value in changes.items():
        setattr(w, key, value)
    return check(w.inputs())


BROKEN = {
    5: dict(hosts={"hosts": []}), 4: dict(enabled=False), 7: dict(reachable=False), 3: dict(halt=Halt("O", "w")),
    8: dict(records=[stop("owner")]), 9: dict(records=[stop("budget")]), 10: dict(quota=(0, 1796040600)),
}
ORDER = (5, 4, 7, 3, 8, 9, 10)


class OrderTests(unittest.TestCase):
    def test_a_session_may_start(self):
        self.assertEqual(verdict(), Verdict(0, "", None))

    def test_a_retired_host_with_its_file(self):
        v = verdict(out="this host is retired")
        self.assertEqual((v.code, v.reason, v.outside), (4, "this host is retired", True))
        self.assertEqual(verdict(out="x", hosts={"hosts": []}).code, 5)
        self.assertEqual(verdict(out="x", reachable=False).code, 7)
        self.assertEqual(verdict(out="x", halt=Halt("O", "w")).code, 4)
        self.assertEqual(verdict(out="x", enabled=False).reason, "this host is not enabled")

    def test_each_code_alone(self):
        for code, change in BROKEN.items():
            v = verdict(**change)
            self.assertEqual(v.code, code)
            self.assertTrue(v.reason)

    def test_preflight_order(self):
        for i, first in enumerate(ORDER):
            for second in ORDER[i + 1:]:
                changes = {**BROKEN[second], **BROKEN[first]}
                if {first, second} == {8, 9}:
                    changes = dict(records=[stop("budget"), stop("owner")])
                self.assertEqual(verdict(**changes).code, first, (first, second))

    def test_the_model_service_and_the_login_come_last(self):
        for key in ("model", "agent"):
            v = verdict(**{key: Probe("fail", "why " + key)})
            self.assertEqual((v.code, v.reason), (P.WAIT, "why " + key))
            for code, change in BROKEN.items():
                self.assertEqual(verdict(**{key: Probe("fail", "x"), **change}).code, code)

    def test_the_rate_limit_waits_until_its_reset(self):
        v = verdict(quota=(0, 1796040600))
        self.assertEqual(v.until, datetime.fromtimestamp(1796040600, timezone.utc))
        self.assertEqual(verdict(quota=(1, 1796040600)).code, 0)

    def test_the_reason_of_halt_names_who_and_why(self):
        v = verdict(halt=Halt("The Owner", "a bad release"))
        self.assertIn("The Owner", v.reason)
        self.assertIn("a bad release", v.reason)


class UnreadableTests(unittest.TestCase):
    def test_a_fact_that_cannot_be_read_refuses(self):
        def broken(*a):
            raise OSError("cannot read")

        for name, want in (("refresh", 7), ("host_map", 7), ("halted", 7), ("records", 7), ("quota", P.WAIT),
                           ("model", P.WAIT), ("agent", P.WAIT), ("enabled", 4)):
            w = World()
            inputs = w.inputs()
            inputs = Inputs(**{**inputs.__dict__, name: broken})
            v = check(inputs)
            self.assertEqual(v.code, want, name)
            self.assertIn("cannot read", v.reason)

    def test_no_valid_host_map_is_unreadable_and_not_unnamed(self):
        self.assertEqual(verdict(hosts=None).code, 7)

    def test_an_unknown_quota_waits(self):
        self.assertEqual(verdict(quota=None).code, P.WAIT)

    def test_local_facts_win_over_an_unreadable_ledger(self):
        self.assertEqual(verdict(reachable=False, enabled=False).code, 4)
        # The last fetched map names no such host: that is a local fact too.
        self.assertEqual(verdict(reachable=False, hosts={"hosts": []}).code, 5)
        self.assertEqual(verdict(reachable=False, hosts=None).code, 7)


class StopTests(unittest.TestCase):
    def test_stops(self):
        self.assertEqual(verdict(records=[stop("owner"), stop("owner", "cleared")]).code, 0)
        self.assertEqual(verdict(records=[stop("owner", "cleared"), stop("owner")]).code, 8)
        self.assertEqual(verdict(records=[stop("owner"), stop("budget", "cleared")]).code, 8)
        self.assertEqual(verdict(records=[stop("budget"), stop("owner", "cleared")]).code, 9)

    def test_a_stop_past_its_end_no_longer_holds(self):
        self.assertEqual(verdict(records=[stop("owner", until=later(1))]).code, 8)
        self.assertEqual(verdict(records=[stop("owner", until=later(0))]).code, 0)
        self.assertEqual(verdict(records=[stop("owner", until=later(-5))]).code, 0)
        self.assertEqual(verdict(records=[stop("owner", until=later(60))]).until, NOW + timedelta(seconds=60))

    def test_an_end_that_cannot_be_read_still_holds(self):
        for until in ("soon", 5, [], "2026-11-30"):
            self.assertEqual(verdict(records=[stop("owner", until=until)]).code, 8, until)

    def test_a_malformed_stop_of_this_host_holds(self):
        # Its state is unknown, so it is not taken for cleared.
        bad = Record(id="x", host=HOST, kind="stop", at="2026-11-30T11:00:00Z", body={"stop": "owner", "state": "?"})
        self.assertEqual(verdict(records=[bad]).code, 8)

    def test_the_kinds_the_supervisor_writes_itself_start_no_wait(self):
        for kind in ("not-enabled", "usage-limit", "cannot-start"):
            self.assertEqual(verdict(records=[stop(kind)]).code, 0, kind)

    def test_other_records_are_not_stops(self):
        other = Record(id="x", host=HOST, kind="event", at="2026-11-30T11:00:00Z", body={"stop": "owner", "state": "set"})
        self.assertEqual(verdict(records=[other]).code, 0)

    def test_an_opaque_stop_is_not_acted_on(self):
        line = json.dumps({"schema": 9, "id": "x", "host": HOST, "kind": "stop", "at": "t",
                           "body": {"stop": "owner", "state": "set"}})
        self.assertEqual(verdict(records=[Record.from_line(line)]).code, 0)


class ReaderTests(unittest.TestCase):
    def test_quota(self):
        def run(out, code=0):
            return lambda args, t: Call(code, out, "why")

        good = json.dumps({"resources": {"core": {"remaining": 12, "reset": 99}}})
        self.assertEqual(P.read_quota(run(good)), (12, 99))
        for out in ("", "{}", "[]", json.dumps({"resources": {"core": {"remaining": "1", "reset": 2}}}),
                    json.dumps({"resources": {"core": {"remaining": True, "reset": 2}}})):
            self.assertIsNone(P.read_quota(run(out)), out)
        with self.assertRaisesRegex(RuntimeError, "the GitHub quota cannot be read: HTTP 401: Bad credentials"):
            P.read_quota(lambda args, t: Call(1, good, "HTTP 401: Bad credentials"))

    def test_the_model_service(self):
        with socket.create_server(("127.0.0.1", 0)) as s:
            closed = s.getsockname()
        self.assertEqual(P.read_model(closed, timeout_s=2).result, "fail")
        # Something answers the connection and speaks no TLS.
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def serve():
            conn, _ = server.accept()
            conn.sendall(b"hello, not TLS\n")
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        self.assertEqual(P.read_model(server.getsockname(), timeout_s=3).result, "fail")

    def test_a_silent_service_ends_by_its_timeout(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        probe = P.read_model(server.getsockname(), timeout_s=0.5)
        self.assertEqual(probe.result, "fail")


if __name__ == "__main__":
    unittest.main()
