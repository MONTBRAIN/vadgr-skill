import unittest

from commands.probes import Call
from phone import said
from tests.control_support import VERSION_ONE

HOLD = {"host": "vadgr-linux-01", "session": "s" * 32, "nonce": "n" * 32, "cell": "M-PAIR-1", "boot": "b1"}


class SayTests(unittest.TestCase):
    def step(self, device, holder, before):
        written = []
        said.say(lambda: device, lambda: holder, lambda: before, written.append)
        return written

    def test_the_holder_and_the_reach_when_either_changes(self):
        body = {"holder": {"host": "vadgr-linux-01", "cell": "M-PAIR-1"}, "reachable": True, "why": ""}
        self.assertEqual(self.step(("SER", ""), HOLD, None), [body])
        self.assertEqual(self.step(("SER", ""), {**HOLD, "session": "t" * 32}, body), [])
        self.assertEqual(self.step((None, "the phone is unauthorized"), None, body),
                         [{"holder": None, "reachable": False, "why": "the phone is unauthorized"}])

    def test_no_session_token_nonce_or_serial_reaches_the_ledger(self):
        written = str(self.step(("SER", ""), HOLD, None))
        for secret in ("s" * 32, "n" * 32, "SER"):
            self.assertNotIn(secret, written)


class ChoreTests(unittest.TestCase):
    def test_only_the_bridge_host_says_it(self):
        written = []
        for host, n in (("vadgr-win-01", 0), ("vadgr-macos-01", 1)):
            said.chore(host, lambda: VERSION_ONE, lambda: None, lambda: ("SER", ""), lambda: None, written.append)()
            self.assertEqual(len(written), n, host)

    def test_no_map_says_nothing(self):
        written = []
        said.chore("vadgr-macos-01", lambda: None, lambda: None, lambda: ("SER", ""), lambda: None, written.append)()
        self.assertEqual(written, [])


class DeviceTests(unittest.TestCase):
    def device(self, call):
        return said.device(lambda args, timeout: call)

    def test_one_authorised_device(self):
        self.assertEqual(self.device(Call(0, "List of devices attached\nSER1\tdevice\n\n", "")), ("SER1", ""))

    def test_none_two_unauthorised_and_no_adb(self):
        self.assertEqual(self.device(Call(0, "List of devices attached\n\n", "")), (None, "no phone is attached"))
        self.assertEqual(self.device(Call(0, "List of devices attached\nA\tdevice\nB\tdevice\n", ""))[1],
                         "more than one device is attached")
        self.assertEqual(self.device(Call(0, "List of devices attached\nA\tunauthorized\n", "")),
                         (None, "the phone is unauthorized"))
        self.assertEqual(self.device(Call(1, "", "cannot connect")), (None, "the ADB server did not answer: cannot connect"))
        self.assertEqual(self.device(Call(None, "", "adb is not installed")), (None, "adb cannot be run: adb is not installed"))


if __name__ == "__main__":
    unittest.main()
