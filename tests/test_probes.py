import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from tests import support  # noqa: F401  puts the skill on the path

from commands import probes as P
from commands.probes import Call

ABSENT = Call(None, "", "not installed")
LATE = Call(None, "", "no answer in time")
NODE = P.Node("MACBOOK", ["100.64.0.2", "fd7a::2"], True)


def answer(code: int, out="", why="") -> Call:
    return Call(code, out if isinstance(out, str) else json.dumps(out), why)


def fixed(call: Call):
    return lambda args, timeout_s, cwd=None: call


TAILNET = {"BackendState": "Running",
           "Self": {"HostName": "PC", "TailscaleIPs": ["100.64.0.1"], "Online": True},
           "Peer": {"k1": {"HostName": "MACBOOK", "TailscaleIPs": ["100.64.0.2"], "Online": True},
                    "k2": {"HostName": "PC", "TailscaleIPs": ["100.64.0.3"], "Online": False}}}


class RunToolTests(unittest.TestCase):
    def test_a_real_call(self):
        call = P.run_tool([sys.executable, "-c", "print('hi')"], 30)
        self.assertEqual((call.code, call.out.strip()), (0, "hi"))

    def test_absent_and_late_are_told_apart(self):
        absent = P.run_tool(["vadgr-no-such-tool"], 5)
        late = P.run_tool([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
        self.assertEqual((absent.code, late.code), (None, None))
        self.assertNotEqual(absent.why, late.why)

    def test_the_timeout_bounds_a_grandchild_that_holds_the_output(self):
        # A .cmd shim or a script whose own child stalls: killing the direct
        # child alone leaves the pipe open until the grandchild ends.
        grandchild = "import time; time.sleep(30)"
        child = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); print('started')"
        began = time.monotonic()
        call = P.run_tool([sys.executable, "-c", child + "; import time; time.sleep(30)"], 2)
        self.assertLess(time.monotonic() - began, 15)
        self.assertIsNone(call.code)

    def test_a_tool_that_answers_at_once_is_read_at_once_whatever_its_child_holds(self):
        # A tool that leaves a helper behind with its output open has still answered.
        grandchild = "import time; time.sleep(30)"
        child = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); print('v1.2')"
        began = time.monotonic()
        call = P.run_tool([sys.executable, "-c", child], 20)
        self.assertLess(time.monotonic() - began, 15)
        self.assertEqual((call.code, call.out.strip()), (0, "v1.2"))

    def test_no_room_for_the_output_is_an_answer_not_a_raise(self):
        def full(*args, **kwargs):
            raise OSError(28, "No space left on device")

        with mock.patch.object(P.tempfile, "TemporaryFile", full):
            call = P.run_tool([sys.executable, "-c", "print('hi')"], 30)
        self.assertIsNone(call.code)
        self.assertIn("No space left", call.why)

    def test_a_long_output_is_read_whole(self):
        call = P.run_tool([sys.executable, "-c", "print('x' * 1000000)"], 30)
        self.assertEqual((call.code, len(call.out.strip())), (0, 1000000))

    def test_a_grandchild_left_behind_by_a_finished_call_is_ended(self):
        marker = Path(tempfile.mkdtemp(prefix="vadgr-probe-")) / "late"
        self.addCleanup(__import__("shutil").rmtree, marker.parent, True)
        grandchild = f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).write_text('x')"
        child = (f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {grandchild!r}], "
                 "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print('done')")
        call = P.run_tool([sys.executable, "-c", child], 30)
        self.assertEqual(call.code, 0)
        time.sleep(5)
        self.assertFalse(marker.exists())

    def test_a_call_made_alone_leaves_what_it_started_running(self):
        # The agent's background service, started by the first call that needs it, outlives the call.
        marker = Path(tempfile.mkdtemp(prefix="vadgr-probe-")) / "late"
        self.addCleanup(__import__("shutil").rmtree, marker.parent, True)
        grandchild = f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).write_text('x')"
        child = (f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {grandchild!r}], "
                 "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print('done')")
        call = P.run_tool([sys.executable, "-c", child], 30, alone=True)
        self.assertEqual(call.code, 0)
        time.sleep(6)
        self.assertTrue(marker.exists())

    def test_a_call_made_alone_is_still_bounded_and_ends(self):
        marker = Path(tempfile.mkdtemp(prefix="vadgr-probe-")) / "late"
        self.addCleanup(__import__("shutil").rmtree, marker.parent, True)
        began = time.monotonic()
        call = P.run_tool([sys.executable, "-c", f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).write_text('x')"],
                          1, alone=True)
        self.assertLess(time.monotonic() - began, 15)
        self.assertIsNone(call.code)
        time.sleep(5)
        self.assertFalse(marker.exists())

    def test_a_call_made_alone_runs_the_tool_once(self):
        tally = Path(tempfile.mkdtemp(prefix="vadgr-probe-")) / "tally"
        self.addCleanup(__import__("shutil").rmtree, tally.parent, True)
        call = P.run_tool([sys.executable, "-c", f"open({str(tally)!r}, 'a').write('x')"], 30, alone=True)
        self.assertEqual(call.code, 0)
        time.sleep(2)
        self.assertEqual(tally.read_text(), "x")

    def test_it_never_reads_the_callers_input(self):
        caller = (f"import sys; sys.path.insert(0, {str(support.SKILL_ROOT)!r}); from commands import probes as P; "
                  "print(P.run_tool([sys.executable, '-c', 'print(input())'], 30).code)")
        r = subprocess.run([sys.executable, "-c", caller], input="the caller's text" + chr(10),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "1", r.stderr)


class TailnetTests(unittest.TestCase):
    def test_running(self):
        t = P.tailnet(fixed(answer(0, TAILNET)))
        self.assertEqual(t.probe.result, "pass")
        self.assertEqual(t.here, P.Node("PC", ["100.64.0.1"], True))
        self.assertEqual([(n.name, n.online) for n in t.peers], [("MACBOOK", True), ("PC", False)])

    def test_no_peers_is_a_tailnet_of_one(self):
        self.assertEqual(P.tailnet(fixed(answer(0, {**TAILNET, "Peer": None}))).peers, [])

    def test_failures_have_their_own_reason_and_no_nodes(self):
        bad = [ABSENT, LATE, answer(1, "", "refused"), answer(0, "not json"), answer(0, "[]"),
               answer(0, {"BackendState": "NeedsLogin"}), answer(0, {"BackendState": "Running"}),
               answer(0, {"BackendState": "Running", "Self": {"HostName": 3}})]
        for call in bad:
            t = P.tailnet(fixed(call))
            self.assertEqual((t.probe.result, t.here, t.peers), ("fail", None, []), call)
            self.assertTrue(t.probe.why)
        self.assertIn("NeedsLogin", P.tailnet(fixed(bad[5])).probe.why)

    def test_a_malformed_peer_is_left_out_alone(self):
        peers = {"a": {"HostName": "OK", "TailscaleIPs": ["1"], "Online": True}, "b": {"HostName": None}, "c": 4}
        self.assertEqual([n.name for n in P.tailnet(fixed(answer(0, {**TAILNET, "Peer": peers}))).peers], ["OK"])


class AnswersTests(unittest.TestCase):
    def test_it_pings_the_first_address_once(self):
        seen = []

        def run(args, timeout_s):
            seen.append(args)
            return answer(0)

        self.assertEqual(P.answers(run, NODE).result, "pass")
        self.assertEqual(seen, [["tailscale", "ping", "--c", "1", "--timeout", "5s", "--until-direct=false",
                                 "100.64.0.2"]])

    def test_failures(self):
        for call in (answer(1, "", "peer's node key has expired"), LATE, ABSENT):
            probe = P.answers(fixed(call), NODE)
            self.assertEqual((probe.result, probe.why), ("fail", call.why))

    def test_a_node_with_no_address_is_not_pinged(self):
        probe = P.answers(lambda *a: self.fail("pinged"), P.Node("X", [], True))
        self.assertEqual(probe.result, "fail")


class GitHubTests(unittest.TestCase):
    def test_only_the_machine_account_passes(self):
        self.assertEqual(P.github(fixed(answer(0, "vadgr-bot\n")), "vadgr-bot").result, "pass")
        self.assertEqual(P.github(fixed(answer(0, "Vadgr-Bot\n")), "vadgr-bot").result, "pass")
        for out in ("someone\n", "", "vadgr-bot2\n"):
            self.assertEqual(P.github(fixed(answer(0, out)), "vadgr-bot").result, "fail", out)

    def test_another_login_is_not_named(self):
        self.assertNotIn("someone", P.github(fixed(answer(0, "someone")), "vadgr-bot").why)

    def test_failures(self):
        for call in (ABSENT, LATE, answer(4, "", "not logged in")):
            self.assertEqual(P.github(fixed(call), "vadgr-bot"), P.Probe("fail", call.why))


class AgentTests(unittest.TestCase):
    def test_only_a_true_login_passes(self):
        self.assertEqual(P.agent(fixed(answer(0, {"loggedIn": True}))).result, "pass")
        for out in ({"loggedIn": False}, {"loggedIn": "true"}, {"loggedIn": 1}, {}, [], "x"):
            self.assertEqual(P.agent(fixed(answer(0, out))).result, "fail", out)
        self.assertEqual(P.agent(fixed(answer(1, {"loggedIn": True}))).result, "fail")

    def test_no_account_detail_leaves_the_probe(self):
        for logged_in in (True, False):
            out = {"loggedIn": logged_in, "email": "a@b.example", "orgName": "Secret Org"}
            for code in (0, 1):
                text = repr(P.agent(fixed(answer(code, out, json.dumps(out)))))
                self.assertNotIn("a@b.example", text)
                self.assertNotIn("Secret Org", text)

    def test_absent_and_late(self):
        for call in (ABSENT, LATE):
            self.assertEqual(P.agent(fixed(call)), P.Probe("fail", call.why))


class FableTests(unittest.TestCase):
    NO, OFF = "this login gets no answer from Fable", "this login cannot use Fable"

    def test_exactly_one_fable_model_passes(self):
        for used, why in (({"claude-fable-5-2": {}}, ""), ({"claude-opus-5-5": {}}, self.OFF), ({}, self.OFF),
                          ({"claude-fable-5-2": {}, "claude-haiku-5-5": {}}, self.OFF), ({"claude-fable-5-2 x": {}}, self.OFF)):
            got = P.fable(fixed(answer(0, {"is_error": False, "modelUsage": used})))
            self.assertEqual(got, P.Probe("fail" if why else "pass", why), used)

    def test_no_answer_is_not_a_login_that_cannot(self):
        good = {"is_error": False, "modelUsage": {"claude-fable-5-2": {}}}
        for call in (answer(0, "text"), answer(0, []), answer(0, {"is_error": False}), answer(0, {**good, "modelUsage": []}),
                     answer(0, {**good, "is_error": True}), answer(1, good), answer(0, {"modelUsage": good["modelUsage"]})):
            self.assertEqual(P.fable(fixed(call)), P.Probe("fail", self.NO), call)
        for call in (ABSENT, LATE):
            self.assertEqual(P.fable(fixed(call)), P.Probe("fail", call.why))

    def test_it_asks_the_alias_with_no_tool_and_keeps_no_session(self):
        seen = []
        P.fable(lambda args, timeout_s, cwd=None: (seen.append((args, cwd)), ABSENT)[1], "/empty")
        self.assertEqual(seen, [(["claude", "-p", "Answer with the one word: ready", "--model", "fable", "--output-format", "json",
                                  "--no-session-persistence", "--strict-mcp-config", "--tools", ""], "/empty")])


class FakeAdb:
    def __init__(self, reply: bytes):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.address = self.sock.getsockname()
        self.asked = b""
        self.reply = reply
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.sock.accept()
        with conn:
            self.asked = conn.recv(100)
            # In two parts, as a network may deliver it. A probe that has read
            # a refusal closes before the second part, as with a real server.
            try:
                conn.sendall(self.reply[:6])
                conn.sendall(self.reply[6:])
            except OSError:
                pass


def devices(text: str) -> bytes:
    return b"OKAY" + f"{len(text):04x}".encode() + text.encode()


class PhoneTests(unittest.TestCase):
    def probe(self, reply: bytes) -> P.Probe:
        server = FakeAdb(reply)
        try:
            probe = P.phone(server.address, timeout_s=3)
            self.assertEqual(server.asked, b"000chost:devices")
            return probe
        finally:
            server.sock.close()

    def test_one_authorised_device_passes(self):
        self.assertEqual(self.probe(devices("SERIAL1\tdevice\n")).result, "pass")

    def test_anything_else_fails_with_a_reason_and_no_serial(self):
        for reply in (devices(""), devices("SERIAL1\tunauthorized\n"), devices("SERIAL1\toffline\n"),
                      devices("SERIAL1\tdevice\nSERIAL2\tdevice\n"), b"FAIL0003bad", b"OKAYzzzz", b"OK", b"",
                      b"OKAY0040short", b"OKAY0040SERIAL1" + bytes([9]) + b"device"):
            probe = self.probe(reply)
            self.assertEqual(probe.result, "fail", reply)
            self.assertTrue(probe.why)
            self.assertNotIn("SERIAL", probe.why)

    def test_phone_starts_no_server(self):
        with socket.create_server(("127.0.0.1", 0)) as s:
            free = s.getsockname()
        self.assertEqual(P.phone(free, timeout_s=3).result, "fail")
        with self.assertRaises(OSError):
            socket.create_connection(free, timeout=1)


if __name__ == "__main__":
    unittest.main()
