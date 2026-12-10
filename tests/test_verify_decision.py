"""The decision file: one canonical JSON document of a fixed schema, which the act job loads and
nothing else of the compute job's reasoning."""

import json
import unittest
from dataclasses import replace

from verify import decision
from verify.decision import SCHEMA, Decision, dump, load

DOCS, PRODUCT, SKILL = "ORG/docs", "ORG/vadgr", "ORG/skill"
H1, H2, H3, H4 = "a" * 40, "b" * 40, "c" * 40, "d" * 40
RUN = {"repository": DOCS, "id": 7, "attempt": 1, "sha": H4, "started": "2026-12-20T00:00:00Z"}


def entry(repo=PRODUCT, number=5, head=H1, kind="item", item="x", mode="B", evidence=None, findings=(), branch=None):
    return {"repo": repo, "number": number, "head": head, "branch": branch or f"vadgr/4.2/{item or 'design'}",
            "kind": kind, "item": item, "mode": mode, "evidence": evidence, "findings": [list(f) for f in findings]}


def merge(repo=PRODUCT, number=5, head=H1, app=77, after=None, check=2):
    return {"repo": repo, "number": number, "head": head, "review_app": app, "check": check, "after": after}


BASES = {DOCS: {"branch": "main", "tip": H4}, PRODUCT: {"branch": "main", "tip": "1" * 40},
         SKILL: {"branch": "master", "tip": "2" * 40}}


def sample(**changes) -> Decision:
    pulls = [entry(evidence={"commit": H2, "pull": 9}),
             entry(SKILL, 3, H3, kind="other", item=None, mode="A", branch="vadgr-win-01/fix"),
             entry(DOCS, 9, H2, kind="evidence"),
             entry(DOCS, 10, H3, kind="design", item=None, findings=[("merge", "held", "this run's merge into the documents is taken")])]
    merges = [merge(), merge(SKILL, 3, H3), merge(DOCS, 9, H2, after=0)]
    d = Decision(record="e" * 64, run=dict(RUN), skill=H3, control=H4, halt=False,
                 ceiling={"level": "L3", "frozen": False, "why": ""},
                 mode={"record": "schedule", "open": "4.2", "why": ""},
                 brake={"state": "on", "tripped_at": "2026-12-19T00:00:00Z", "lifts_after": "2026-12-26T00:00:00Z",
                        "minors": ["vadgr 0.7.0"]},
                 brake_why="", pulls=pulls, machine="vadgr-bot", bases={k: dict(v) for k, v in BASES.items()},
                 records=[], merges=merges)
    return replace(d, **changes)


def as_dict(d: Decision) -> dict:
    return json.loads(dump(d))


def raw(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class DumpTests(unittest.TestCase):
    def test_load_of_dump_is_the_decision(self):
        d = sample()
        self.assertEqual(load(dump(d)), d)
        idle = sample(pulls=[], merges=[], brake=None, brake_why="idle", mode={"record": "A", "open": None, "why": ""})
        self.assertEqual(load(dump(idle)), idle)

    def test_the_bytes_are_canonical_ascii_json_with_sorted_keys_and_the_schema(self):
        d = sample(ceiling={"level": "L0", "frozen": True, "why": "café cannot be read"}, merges=[])
        data = dump(d)
        self.assertIsInstance(data, bytes)
        data.decode("ascii")
        obj = json.loads(data)
        self.assertEqual(data, raw(obj))
        self.assertEqual(obj["schema"], SCHEMA)
        self.assertEqual(SCHEMA, 2)
        self.assertEqual(list(obj), sorted(obj))
        self.assertEqual(set(obj), {"schema", "record", "run", "skill", "control", "halt", "ceiling", "mode", "brake",
                                    "brake_why", "pulls", "machine", "bases", "records", "merges"})
        self.assertEqual(obj["bases"], BASES)
        self.assertEqual([m["check"] for m in as_dict(sample())["merges"]], [2, 2, 2])
        self.assertIn(b"\\u00e9", data)

    def test_dump_refuses_a_decision_load_would_refuse(self):
        with self.assertRaises(ValueError):
            dump(sample(halt="no"))
        with self.assertRaises(ValueError):
            dump(sample(merges=[merge(DOCS, 9, H2, after=0)]))


class LoadTests(unittest.TestCase):
    def refused(self, obj) -> None:
        with self.assertRaises(ValueError):
            load(raw(obj))

    def test_a_key_missing_or_extra_is_refused_at_every_level(self):
        whole = as_dict(sample())
        for key in whole:
            with self.subTest(missing=key):
                self.refused({k: v for k, v in whole.items() if k != key})
        self.refused({**whole, "extra": 1})
        for part in ("run", "ceiling", "mode", "brake"):
            for key in whole[part]:
                with self.subTest(part=part, missing=key):
                    self.refused({**whole, part: {k: v for k, v in whole[part].items() if k != key}})
            with self.subTest(part=part, extra=True):
                self.refused({**whole, part: {**whole[part], "x": 1}})
        for key in whole["pulls"][0]:
            with self.subTest(pull_missing=key):
                self.refused({**whole, "pulls": [{k: v for k, v in whole["pulls"][0].items() if k != key}] + whole["pulls"][1:]})
        for key in whole["bases"][DOCS]:
            with self.subTest(base_missing=key):
                self.refused({**whole, "bases": {**whole["bases"], DOCS: {k: v for k, v in whole["bases"][DOCS].items() if k != key}}})
        self.refused({**whole, "bases": {**whole["bases"], DOCS: {**whole["bases"][DOCS], "x": 1}}})
        for key in whole["merges"][0]:
            with self.subTest(merge_missing=key):
                self.refused({**whole, "merges": [{k: v for k, v in whole["merges"][0].items() if k != key}] + whole["merges"][1:]})
        self.refused({**whole, "pulls": [{**whole["pulls"][0], "evidence": {"commit": H2}}] + whole["pulls"][1:]})

    def test_a_type_off_its_pattern_is_refused(self):
        whole = as_dict(sample())
        top = {"schema": [1, 3, True, "2"], "record": ["e" * 63, "E" * 64, 1], "skill": ["a" * 39, None], "control": ["g" * 40],
               "halt": [0, "false", None], "brake_why": [None, 1], "pulls": [{}, None], "merges": [{}, None],
               "machine": [None, "", "  ", 3, ["vadgr-bot"]], "bases": [None, [], "x"],
               "records": [None, {}, [{"iteration": "4.2", "mode": "A"}], ["x"]]}
        for key, values in top.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.refused({**whole, key: value})
        nested = {"run": {"id": [-1, "7", True], "attempt": [2], "sha": ["x"], "started": ["2026-12-20"], "repository": ["docs"]},
                  "ceiling": {"level": ["L5", None], "frozen": [0, None], "why": [None]},
                  "mode": {"record": ["C", None], "open": ["4", "x.2", 4], "why": [None]},
                  "brake": {"state": ["maybe", None], "tripped_at": [3], "lifts_after": [3], "minors": ["vadgr 0.7.0", [1]]}}
        for part, fields in nested.items():
            for key, values in fields.items():
                for value in values:
                    with self.subTest(part=part, key=key, value=value):
                        self.refused({**whole, part: {**whole[part], key: value}})
        pull = {"repo": ["docs", None], "number": [0, -1, True, "5"], "head": ["A" * 40, None], "branch": [None, 3],
                "kind": ["feature", None], "item": [3], "mode": ["C", None], "evidence": ["x", {"commit": "x", "pull": None},
                                                                                         {"commit": H2, "pull": 0},
                                                                                         {"commit": H2, "pull": True}],
                "findings": [[["g", "fine", "t"]], [["g", "wait"]], [["g", "wait", 3]], "x", [None]]}
        for key, values in pull.items():
            for value in values:
                with self.subTest(pull=key, value=value):
                    self.refused({**whole, "pulls": [{**whole["pulls"][0], key: value}] + whole["pulls"][1:]})
        merge_ = {"repo": ["docs"], "number": [0, True], "head": ["x"], "review_app": [None, True, "77", 0], "after": ["0", True, -1],
                  "check": [None, 0, -2, True, "2", 2.0]}
        base = {"branch": [None, "", "-x", "a b", "a..b", "a/b", 3], "tip": [None, "A" * 40, H1[:39], 1]}
        for key, values in base.items():
            for value in values:
                with self.subTest(base=key, value=value):
                    self.refused({**whole, "bases": {**whole["bases"], DOCS: {**whole["bases"][DOCS], key: value}}})
        for name in ("docs", "ORG/docs/x", "", "ORG/do cs"):
            with self.subTest(base_name=name):
                self.refused({**whole, "bases": {**whole["bases"], name: {"branch": "main", "tip": H1}}})
        for key, values in merge_.items():
            for value in values:
                with self.subTest(merge=key, value=value):
                    self.refused({**whole, "merges": [{**whole["merges"][0], key: value}] + whole["merges"][1:]})

    def test_a_merge_whose_after_names_no_earlier_merge_is_refused(self):
        whole = as_dict(sample())
        for after in (2, 3, 9):
            with self.subTest(after=after):
                merges = [dict(m) for m in whole["merges"]]
                merges[2]["after"] = after
                self.refused({**whole, "merges": merges})
        merges = [dict(m) for m in whole["merges"]]
        merges[1]["after"] = 1
        self.refused({**whole, "merges": merges})
        merges = [dict(m) for m in whole["merges"]]
        merges[2]["after"] = 1
        self.assertEqual(load(raw({**whole, "merges": merges})).merges[2]["after"], 1)

    def test_a_merge_into_the_documents_that_is_not_the_last_or_two_of_them_is_refused(self):
        whole = as_dict(sample())
        m = whole["merges"]
        self.refused({**whole, "merges": [m[2], m[0], m[1]]})
        self.refused({**whole, "merges": [m[0], m[2], m[1]]})
        two = {**whole, "pulls": whole["pulls"][:3] + [{**whole["pulls"][3], "findings": []}]}
        self.assertEqual(len(load(raw(two)).pulls), 4)
        self.refused({**two, "merges": m + [merge(DOCS, 10, H3)]})
        self.refused({**two, "merges": [m[0], merge(DOCS, 10, H3), m[2]]})

    def test_a_merge_whose_pull_request_has_a_finding_or_is_not_listed_is_refused(self):
        whole = as_dict(sample())
        self.refused({**whole, "merges": whole["merges"][:2] + [merge(DOCS, 10, H3)]})
        self.refused({**whole, "merges": [merge(PRODUCT, 6, H1)] + whole["merges"][1:2]})
        self.refused({**whole, "merges": [merge(PRODUCT, 5, H3)] + whole["merges"][1:]})
        self.refused({**whole, "merges": [whole["merges"][0], whole["merges"][0]]})

    def test_a_merge_under_halt_or_a_ceiling_below_l3_is_refused_and_none_is_read(self):
        whole = as_dict(sample())
        ceiling = whole["ceiling"]
        for level in ("L0", "L1", "L2"):
            with self.subTest(level=level):
                low = {**whole, "ceiling": {**ceiling, "level": level}}
                self.refused(low)
                self.assertEqual(load(raw({**low, "merges": []})).merges, [])
        self.refused({**whole, "halt": True})
        self.assertTrue(load(raw({**whole, "halt": True, "merges": []})).halt)
        self.assertEqual(len(load(raw({**whole, "ceiling": {**ceiling, "level": "L4"}})).merges), 3)
        with self.assertRaises(ValueError):
            dump(sample(halt=True))

    def test_a_pull_request_of_a_repository_missing_from_bases_is_refused(self):
        whole = as_dict(sample())
        for name in (SKILL, PRODUCT, DOCS):
            with self.subTest(missing=name):
                self.refused({**whole, "bases": {k: v for k, v in whole["bases"].items() if k != name}})
        idle = as_dict(sample(pulls=[], merges=[]))
        self.assertEqual(load(raw({**idle, "bases": {DOCS: BASES[DOCS]}})).bases, {DOCS: BASES[DOCS]})

    def test_schema_1_is_refused_with_its_own_keys_or_with_the_new_ones(self):
        whole = as_dict(sample())
        self.refused({**whole, "schema": 1})
        old = {k: v for k, v in whole.items() if k not in ("machine", "bases", "records")}
        self.refused({**old, "schema": 1, "merges": [{k: v for k, v in m.items() if k != "check"} for m in old["merges"]]})

    def test_records_are_always_empty_until_the_mode_record_exists(self):
        self.assertEqual(load(dump(sample())).records, [])
        with self.assertRaises(ValueError):
            dump(sample(records=[{"repo": DOCS, "number": 10, "iteration": "4.2", "mode": "A"}]))

    def test_findings_out_of_order_and_a_pull_request_twice_are_refused(self):
        whole = as_dict(sample())
        two = [["merge", "held", "b"], ["ci", "wait", "a"]]
        self.refused({**whole, "pulls": whole["pulls"][:3] + [{**whole["pulls"][3], "findings": two}]})
        ordered = {**whole, "pulls": whole["pulls"][:3] + [{**whole["pulls"][3], "findings": two[::-1]}]}
        self.assertEqual(load(raw(ordered)).pulls[3]["findings"], two[::-1])
        self.refused({**whole, "pulls": whole["pulls"] + [whole["pulls"][3]]})

    def test_bytes_not_in_the_canonical_form_are_refused(self):
        data = dump(sample())
        twice = data.replace(b'{"bases"', b'{"merges":[],"bases"', 1)       # a key twice: JSON keeps the last
        self.assertNotEqual(twice, data)
        for other in (data + b"\n", b" " + data, data.replace(b'"halt":false', b'"halt": false'), twice):
            with self.subTest(other=other[:40]):
                with self.assertRaises(ValueError):
                    load(other)
        unsorted = json.dumps({"schema": 1, **as_dict(sample())}, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        self.assertNotEqual(unsorted, data)
        with self.assertRaises(ValueError):
            load(unsorted)
        for bad in ("text", None, b"\xff", b"[]", b"{", data.decode("ascii")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    load(bad)

    def test_the_module_reads_no_repository_content(self):
        self.assertEqual(sorted(n for n in vars(decision) if not n.startswith("_") and callable(vars(decision)[n])
                                and vars(decision)[n].__module__ == decision.__name__), ["Decision", "dump", "load"])


if __name__ == "__main__":
    unittest.main()
