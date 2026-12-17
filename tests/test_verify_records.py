import ast
import importlib
import importlib.util
import json
import subprocess
import sys
import unittest

from tests.reviewing_workflow import ENTRIES as REVIEW
from tests.support import SKILL_ROOT
from tests.test_effects_run import HOST, OTHER, REPO
from tests.test_oracle_brake import brake_record

from oracle.brake import OFF
from verify import records as R
from verify.cells import blob
from verify.closure import ROOT, Allow, File, closure, roots
from verify.records import STATES, TRANSITIONS, Record, is_host_id

# A copy of constants.json on the control branch, as the owner keeps it.
# The keys of the control branch's constants.json that the closure of set one reads: the interpreter,
# the set one code and the four script constants. A commit that changes any of them on the control
# branch refreshes this copy in the same change of the skill.
LIVE = SKILL_ROOT / "tests" / "live_constants.json"

# Each name that moved into set one, by the host module that still reads it to its callers.
MOVED = {
    "verify.records": {
        "ledger.records": ("SCHEMA", "is_host_id", "Record", "parse_lines"),
        "ledger.lease": ("place", "newest"),
        "gates.items": ("STATES", "TRANSITIONS", "Item", "current"),
    },
    "verify.control": {
        "ledger.control": ("CEILING", "MODE", "LEVELS", "MODES", "Ceiling", "Mode", "ceiling_of", "mode_of",
                           "validate_hosts", "DEFAULT_CONSTANTS", "SET_ONE_KEYS", "validate_constants"),
        "commands.protections": ("RECORDED", "settings"),
    },
    "verify.mode": {
        "gates.mode": ("FIVE", "Pull", "Facts", "approval", "started", "run_in_a", "released", "successful", "as_of",
                       "count", "modes", "open_iteration", "read_facts"),
    },
    "verify.cells": {
        "obligations.cells": ("CLOSINGS",),
        "obligations.heads": ("OUTSIDE",),
    },
}
NEW = ("verify/records.py", "verify/control.py", "verify/mode.py", "verify/parts.py", "verify/cells.py")


def record(host, kind, body, n=0):
    return Record(id=f"{host}-{kind}-{n}", host=host, kind=kind, at="2026-11-30T12:00:00Z", body=body)


class RecordFormatTests(unittest.TestCase):
    def test_new_record_round_trips_through_one_line(self):
        rec = Record.new("vadgr-win-01", "event", {"what": "built", "n": 3})
        line = rec.to_line()
        self.assertNotIn("\n", line)
        back = Record.from_line(line)
        self.assertEqual(back, rec)
        self.assertFalse(back.opaque)

    def test_record_id_names_the_host_and_is_unique(self):
        a = Record.new("vadgr-win-01", "event", {})
        b = Record.new("vadgr-win-01", "event", {})
        self.assertTrue(a.id.startswith("vadgr-win-01-"))
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(len(a.id) - len("vadgr-win-01-"), 32)

    def test_record_carries_schema_and_utc_time(self):
        rec = Record.new("vadgr-win-01", "event", {})
        obj = json.loads(rec.to_line())
        self.assertEqual(obj["schema"], 1)
        self.assertTrue(obj["at"].endswith("Z"))

    def test_unknown_schema_is_kept_as_opaque(self):
        line = json.dumps({"schema": 9, "id": "x-1", "host": "x", "kind": "new-thing", "body": {}})
        rec = Record.from_line(line)
        self.assertTrue(rec.opaque)
        self.assertEqual(rec.id, "x-1")
        self.assertEqual(rec.to_line(), line)

    def test_unreadable_line_is_opaque_not_an_error(self):
        for line in ("{not json", "[" * 100000 + "]" * 100000):
            rec = Record.from_line(line)
            self.assertTrue(rec.opaque)
            self.assertIsNone(rec.kind)
            self.assertIsNone(rec.id)


class HostIdTests(unittest.TestCase):
    def test_a_host_id_names_a_folder_every_platform_can_make(self):
        for good in ("vadgr-win-01", "abc", "a" * 40):
            self.assertTrue(is_host_id(good), good)
        for bad in ("ab", "a" * 41, "-ab", "ab-", "Vadgr", "a_b", "a.b", "con", "prn", "aux", "nul", "com1", "lpt9"):
            self.assertFalse(is_host_id(bad), bad)


class NewestTests(unittest.TestCase):
    def test_the_newest_brake_by_its_place_in_the_lease(self):
        rows = [brake_record(5, "off", minors=()), brake_record(2, "on")]
        self.assertEqual(R.newest(rows), OFF)
        self.assertIsNone(R.newest([]))
        unread = Record("h-9", "vadgr-win-01", "brake", "", {"state": "on", "lease": [3, 9]}, opaque=True)
        self.assertIsNone(R.newest([unread]))

    def test_minors_that_are_no_list_of_text_cannot_be_read(self):
        for minors in (5, "ab", {"a": 1}, ["r 0.1", 7]):
            row = Record("h-1", "vadgr-win-01", "brake", "", {"state": "on", "lease": [3, 9], "minors": minors})
            with self.assertRaises(ValueError, msg=minors):
                R.newest([row])
        row = Record("h-1", "vadgr-win-01", "brake", "", {"state": "on", "lease": [3, 9], "minors": ["d-1", "d-2"]})
        self.assertEqual(R.newest([row]).minors, ("d-1", "d-2"))


class InOrderTests(unittest.TestCase):
    def order(self, *rows):
        return "".join(r.id for r in R.in_order([Record(i, host, "cell", at, {}) for i, host, at in rows]))

    def test_a_host_keeps_the_order_of_its_file_when_its_clock_goes_back(self):
        self.assertEqual(self.order(("a", HOST, "T5"), ("b", HOST, "T4"), ("c", HOST, "T5"), ("d", HOST, None)), "abcd")

    def test_the_time_orders_the_records_of_two_hosts(self):
        self.assertEqual(self.order(("a", HOST, "T2"), ("b", HOST, "T4"), ("c", OTHER, "T1"), ("d", OTHER, "T3")), "cadb")

    def test_a_record_before_a_step_back_takes_the_time_after_it(self):
        # A clock that was far ahead and was set right leaves its host the newest of nothing.
        self.assertEqual(self.order(("a", HOST, "T9"), ("b", HOST, "T2"), ("c", OTHER, "T3"), ("d", HOST, "T4")), "abcd")


class MachineTests(unittest.TestCase):
    def test_the_machine_is_the_one_of_the_design(self):
        self.assertEqual(STATES, ("planned", "designed", "implementing", "gated", "proving", "ready", "merged", "released", "closed",
                                  "blocked"))
        self.assertEqual({(a, b) for a, bs in TRANSITIONS.items() for b in bs}, {
            ("planned", "designed"), ("designed", "implementing"), ("implementing", "gated"), ("gated", "proving"),
            ("proving", "ready"), ("ready", "merged"), ("merged", "released"), ("released", "closed"),
            ("gated", "implementing"), ("proving", "implementing"), ("ready", "implementing")})


class CurrentTests(unittest.TestCase):
    def now(self, *records):
        return R.current(list(records), "item-1")

    def body(self, state, epoch=1, **kw):
        return {"item": "item-1", "epoch": epoch, "state": state, "head": "", "from": "", "why": "", "phase": 1, "iteration": 14,
                "repo": REPO, "minor": "0.4.9", **kw}

    def test_the_last_one_of_the_newest_epoch(self):
        got = self.now(record(HOST, "item", self.body("planned")), record(HOST, "item", self.body("designed")),
                       record(OTHER, "item", self.body("implementing", 2)), record(HOST, "item", self.body("gated")))
        self.assertEqual((got.state, got.epoch), ("implementing", 2))

    def test_none_and_another_item(self):
        self.assertIsNone(self.now())
        self.assertIsNone(self.now(record(HOST, "item", {**self.body("planned"), "item": "item-2"})))

    def test_one_that_cannot_be_read_is_an_error(self):
        for change in ({"state": "done"}, {"epoch": "1"}, {"head": 5}, {"iteration": "x"}, {"repo": None}):
            with self.assertRaises(ValueError):
                self.now(record(HOST, "item", {**self.body("planned"), **change}))


class SameObjectTests(unittest.TestCase):
    def test_each_moved_name_read_through_its_old_module_is_the_object_of_its_new_one(self):
        for new, olds in MOVED.items():
            moved = importlib.import_module(new)
            for old, names in olds.items():
                host = importlib.import_module(old)
                for name in names:
                    with self.subTest(old=old, name=name):
                        self.assertIs(getattr(host, name), getattr(moved, name))

    def test_the_state_newest_is_the_cells_newest_results_and_not_the_brakes(self):
        from verify import cells
        self.assertIsNot(cells.newest_results, R.newest)
        self.assertFalse(hasattr(cells, "newest"))

    def test_every_module_that_checks_an_item_id_reads_the_one_pattern(self):
        for name in ("gates.items", "verify.pulls", "fleet.keep"):
            with self.subTest(module=name):
                module = importlib.import_module(name)
                self.assertIs(module.ITEM_ID, R.ITEM_ID)
                self.assertFalse(hasattr(module, "_ITEM"))

    def test_the_modules_left_with_nothing_are_gone(self):
        for name in ("obligations.runbook", "obligations.state"):
            with self.subTest(name=name):
                self.assertIsNone(importlib.util.find_spec(name))
                self.assertFalse((SKILL_ROOT / (name.replace(".", "/") + ".py")).exists())


class PureTests(unittest.TestCase):
    def imports(self, folder: str) -> dict:
        """Each module a file of the folder imports, by its first name, with the file."""
        found = {}
        for path in sorted((SKILL_ROOT / folder).glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module]
                elif isinstance(node, ast.ImportFrom):
                    names = ["(relative)"]          # no module of set one uses one, so none passes the rule
                else:
                    continue
                for name in names:
                    found.setdefault(name.partition(".")[0], set()).add(path.name)
        return found

    def test_every_import_of_verify_names_the_standard_library_verify_or_oracle(self):
        found = self.imports("verify")
        self.assertIn("oracle", found)
        self.assertEqual({k: v for k, v in found.items() if k not in sys.stdlib_module_names | {"verify", "oracle"}}, {})

    def modules_of(self, name: str) -> set:
        """Each module one file of verify imports, by its whole name."""
        tree = ast.parse((SKILL_ROOT / "verify" / name).read_text(encoding="utf-8"))
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "verify":
                found |= {f"verify.{a.name}" for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                found.add(node.module if node.level == 0 else "(relative)")
        return found

    def closure_of(self, root: str) -> list:
        """The files of verify and oracle that the closure reaches from one root."""
        files = {}
        for folder in ("verify", "oracle"):
            for path in sorted((SKILL_ROOT / folder).glob("*.py")):
                data = path.read_bytes()
                files[path.relative_to(SKILL_ROOT).as_posix()] = File("100644", data, blob(data))
        constants = json.loads(LIVE.read_text(encoding="utf-8"))
        got = closure(files, {root: ROOT}, {}, constants["python"], Allow.of(constants))
        self.assertEqual(got.refused, [])
        return sorted(got.files)

    def test_the_guard_imports_the_standard_library_and_the_api_module_alone(self):
        found = self.modules_of("guard.py")
        outside = {m for m in found if m.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(outside, {"verify.api"})
        self.assertNotIn("subprocess", found)
        self.assertEqual(self.closure_of("verify/guard.py"), ["verify/__init__.py", "verify/api.py", "verify/guard.py"])

    def test_the_act_job_imports_the_api_the_candidates_the_decision_the_guard_and_the_verdict_alone(self):
        found = self.modules_of("act.py")
        outside = {m for m in found if m.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(outside, {"verify.api", "verify.candidates", "verify.decision", "verify.guard", "verify.verdict"})
        self.assertEqual({m for m in self.modules_of("candidates.py") if m.partition(".")[0] not in sys.stdlib_module_names},
                         set())
        for name in ("act.py", "guard.py"):
            names = {m.split(".")[-1] for m in self.modules_of(name)}
            for other in ("fetch", "compute", "checks", "closure", "compare", "replay", "record", "oracle", "subprocess"):
                self.assertNotIn(other, names, f"{name} imports {other}")
        self.assertEqual(self.closure_of("verify/act.py"),
                         ["verify/__init__.py", "verify/act.py", "verify/api.py", "verify/candidates.py", "verify/decision.py",
                          "verify/guard.py", "verify/verdict.py"])

    def test_every_import_of_oracle_names_the_standard_library_or_oracle(self):
        found = self.imports("oracle")
        self.assertEqual({k: v for k, v in found.items() if k not in sys.stdlib_module_names | {"oracle"}}, {})

    def test_the_closure_of_set_one_with_the_live_constants_stays_in_it_and_refuses_nothing(self):
        constants = json.loads(LIVE.read_text(encoding="utf-8"))
        constants["script_tools"] = constants["script_tools"] + REVIEW["script_tools"]
        listed = subprocess.run(["git", "ls-files", "-s", "-z"], cwd=SKILL_ROOT, capture_output=True, check=True).stdout
        files = {}
        for row in filter(None, listed.split(b"\0")):
            meta, path = row.split(b"\t", 1)
            mode, sha = meta.split()[0].decode(), meta.split()[1].decode()
            name = path.decode("utf-8")
            files[name] = File(mode, (SKILL_ROOT / name).read_bytes() if mode in ("100644", "100755") else b"", sha)
        found, refused = roots(files, [], constants["set_one_code"]["vadgr-skill"])
        self.assertEqual(refused, [])
        got = closure(files, found, {}, constants["python"], Allow.of(constants))
        self.assertEqual(got.refused, [])
        self.assertEqual([p for p in got.files if not p.startswith(("verify/", "oracle/"))], [])
        self.assertLessEqual(set(NEW), set(got.files))


if __name__ == "__main__":
    unittest.main()
