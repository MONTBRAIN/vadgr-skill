"""What names a machine of a tailnet, and what a report of the supervisor says in its place."""

import tempfile
import unittest
from pathlib import Path

from supervisor import scan

# In parts, so that no check of this repository reads one here.
ADDRESS, OTHER = "100." + "101.102.103", "100." + "127.255.254"
SIX = "fd7a:115c:" + "a1e0::53"
NAME, WORDS = "desk-1.tail" + "0a1b2c.ts.net", "desk.blue" + "-fox.ts.net"


class TailnetTests(unittest.TestCase):
    def test_each_shape(self):
        for one in (ADDRESS, OTHER, "100." + "64.0.7", SIX, SIX.upper(), NAME, WORDS, "tail" + "0a1b2c.ts.net"):
            for text in (one, f"http://{one}:8080/x", f"at {one}.", f"({one})", f'"{one}"'):
                if ":" in one and "http" in text:
                    text = f"http://[{one}]:8080"
                self.assertEqual(scan.tailnet(text.encode()), one, text)

    def test_what_is_no_machine(self):
        for text in ("100.64.0.0/10", "fd7a:115c:a1e0::/48", "100.100.100.100", "100.63.1.1", "100.128.0.1", "1100." + "101.2.3",
                     "2.100." + "101.2", "example.ts.net", "x.ts.network", "100.101.2", "1.2.3", "", "100." + "101.102.103.4"):
            self.assertIsNone(scan.tailnet(text.encode()), text)
        for one, after in ((ADDRESS, "/32"), (ADDRESS, "/24"), (ADDRESS, "/2/status"), (SIX, "/128"), (SIX, "/64")):
            self.assertEqual(scan.tailnet(f"{one}{after}".encode()), one, after)

    def test_one_that_is_known_is_passed_over(self):
        text = f"{ADDRESS} and {OTHER}".encode()
        self.assertEqual(scan.tailnet(text, lambda one: one == ADDRESS), OTHER)
        self.assertIsNone(scan.tailnet(text, lambda one: True))

    def test_a_text_of_two_bytes_each(self):
        for code in ("utf-16", "utf-16-le", "utf-16-be"):
            self.assertEqual(scan.tailnet(f"at {ADDRESS} x".encode(code)), ADDRESS, code)

    def test_one_between_two_numbers_of_a_binary_file(self):
        self.assertEqual(scan.tailnet(b"7\0" + ADDRESS.encode() + b"\0" + b"5"), ADDRESS)


class HomeCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        (self.home / "credentials").mkdir()
        (self.home / "credentials" / "some.key").write_text("a-Plain-Looking-Value-42\n")
        self.scanner = scan.Scanner(self.home)


class FoundTests(HomeCase):
    def test_a_credential_in_a_text_of_two_bytes_each(self):
        for value in ("ghp_" + "A1" * 18, "a-Plain-Looking-Value-42"):
            why = self.scanner.found("a.txt", f"x {value} y".encode("utf-16"))
            self.assertIn("a.txt", why or "", value)


class HiddenTests(HomeCase):
    def test_nothing_that_may_not_leave_is_left(self):
        text = f"push to {NAME} failed\n{ADDRESS}, {SIX}: 'ghp_{'A1' * 18}' or a-Plain-Looking-Value-42, 100.100.100.100"
        said = self.scanner.hidden(text)
        self.assertEqual(said, "push to <tailnet address> failed\n<tailnet address>, <tailnet address>: '<credential>' or "
                               "<credential>, 100.100.100.100")
        self.assertIsNone(self.scanner.found("x", said.encode()))
        self.assertIsNone(scan.tailnet(said.encode()))

    def test_a_text_of_two_bytes_for_each_letter(self):
        self.assertEqual(self.scanner.hidden(f"wsl: {ADDRESS}".encode("utf-16-le").decode()), "wsl: <tailnet address>")

    def test_a_long_dash_is_a_hyphen_in_every_form(self):
        self.assertEqual(self.scanner.hidden("a " + chr(0x2014) + " b " + chr(0x2013) + " c &" + "MDASH; d"), "a - b - c - d")

    def test_a_key_in_lines_goes_whole(self):
        key = "-----BEGIN RSA " + "PRIVATE KEY-----\nabc\ndef\n-----END RSA " + "PRIVATE KEY-----"
        self.assertEqual(self.scanner.hidden(f"a {key} b"), "a <credential> b")
        self.assertEqual(self.scanner.hidden("a " + key.partition("-----END")[0]), "a <credential>")

    def test_a_clean_text_is_the_same(self):
        self.assertEqual(self.scanner.hidden("clone x is not sound: café"), "clone x is not sound: café")


if __name__ == "__main__":
    unittest.main()
