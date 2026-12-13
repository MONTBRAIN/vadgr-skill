"""The review check's summary: one canonical JSON object, written and read by one module."""

import unittest

from verify.verdict import Verdict, dump, read

D, E, M = "1" * 64, "2" * 64, "3" * 64
MODEL = "claude-fable-5-2"


class VerdictTests(unittest.TestCase):
    def test_dump_is_canonical_and_read_gives_it_back(self):
        v = Verdict("pass", MODEL, D, E, M)
        text = dump(v)
        self.assertEqual(text, '{"diff":"' + D + '","evidence":"' + E + '","manifest":"' + M
                         + '","model":"' + MODEL + '","on":[],"schema":2,"verdict":"pass"}')
        self.assertEqual(read(text), v)
        for v in (Verdict("fail", MODEL, D, E, M, ("diff",)), Verdict("fail", MODEL, D, E, M, ("evidence",)),
                  Verdict("fail", MODEL, D, E, M, ("diff", "evidence")), Verdict("error", "none", D, E, M),
                  Verdict("error", MODEL, D, E, M)):
            with self.subTest(v=v):
                self.assertEqual(read(dump(v)), v)

    def test_any_other_shape_is_refused(self):
        good = dump(Verdict("pass", MODEL, D, E, M))
        bad = [
            good[:-1] + ',"extra":1}',                               # an extra key
            good.replace('"model":"' + MODEL + '",', ''),                        # a missing key
            good + "\n",                                             # extra text
            good + " trailing",
            good.replace('"schema":2', '"schema":1'),
            good.replace('"schema":2', '"schema":true'),
            good.replace('"on":[],', ''),                            # schema 1's keys
            good.replace('"on":[]', '"on":["diff"]'),                # a pass on something
            good.replace('"on":[]', '"on":null'),
            good.replace('"on":[]', '"on":{}'),
            good.replace('"on":[],', '').replace('"schema":2', '"schema":1'),
            good.replace('"verdict":"pass"', '"verdict":"PASS"'),
            good.replace(MODEL, ""),
            good.replace('"' + MODEL + '"', "7"),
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
        for v in (Verdict("maybe", MODEL, D, E, M), Verdict("pass", "", D, E, M), Verdict("pass", MODEL, "x", E, M),
                  Verdict("pass", "none", D, E, M), Verdict("fail", "none", D, E, M, ("diff",)),
                  Verdict("pass", "claude-opus-5-5", D, E, M), Verdict("pass", "claude-fable-5-2\n", D, E, M),
                  Verdict("pass", "x claude-fable-5-2", D, E, M), Verdict("error", "a-model", D, E, M),
                  Verdict("fail", MODEL, D, E, M), Verdict("fail", MODEL, D, E, M, ("evidence", "diff")),
                  Verdict("fail", MODEL, D, E, M, ("diff", "diff")), Verdict("fail", MODEL, D, E, M, ("other",)),
                  Verdict("fail", MODEL, D, E, M, ["diff"]), Verdict("pass", MODEL, D, E, M, ("diff",)),
                  Verdict("error", "none", D, E, M, ("evidence",))):
            with self.subTest(v=v), self.assertRaises(ValueError):
                dump(v)


if __name__ == "__main__":
    unittest.main()
