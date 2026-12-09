"""The review check's summary: one canonical JSON object, written and read by one module."""

import unittest

from verify.verdict import Verdict, dump, read

D, E, M = "1" * 64, "2" * 64, "3" * 64


class VerdictTests(unittest.TestCase):
    def test_dump_is_canonical_and_read_gives_it_back(self):
        v = Verdict("pass", "a-model", D, E, M)
        text = dump(v)
        self.assertEqual(text, '{"diff":"' + D + '","evidence":"' + E + '","manifest":"' + M
                         + '","model":"a-model","schema":1,"verdict":"pass"}')
        self.assertEqual(read(text), v)
        for verdict in ("fail", "error"):
            with self.subTest(verdict=verdict):
                self.assertEqual(read(dump(Verdict(verdict, "m", D, E, M))).verdict, verdict)

    def test_any_other_shape_is_refused(self):
        good = dump(Verdict("pass", "m", D, E, M))
        bad = [
            good[:-1] + ',"extra":1}',                               # an extra key
            good.replace('"model":"m",', ''),                        # a missing key
            good + "\n",                                             # extra text
            good + " trailing",
            good.replace('"schema":1', '"schema":2'),
            good.replace('"schema":1', '"schema":true'),
            good.replace('"verdict":"pass"', '"verdict":"PASS"'),
            good.replace('"model":"m"', '"model":""'),
            good.replace('"model":"m"', '"model":7'),
            good.replace(D, "A" * 64),                               # not lower case
            good.replace(E, E[:63]),
            good.replace('"manifest":"' + M + '"', '"manifest":null'),
            '{"diff": "' + D + '"}',
            "[]", "", "not json",
            good.replace(",", ", "),                                 # not the canonical form
        ]
        for text in bad:
            with self.subTest(text=text[:80]), self.assertRaises(ValueError):
                read(text)

    def test_dump_refuses_a_verdict_read_would_refuse(self):
        for v in (Verdict("maybe", "m", D, E, M), Verdict("pass", "", D, E, M), Verdict("pass", "m", "x", E, M)):
            with self.subTest(v=v), self.assertRaises(ValueError):
                dump(v)


if __name__ == "__main__":
    unittest.main()
