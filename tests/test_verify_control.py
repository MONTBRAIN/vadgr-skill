import copy
import json
import unittest

from tests.fake_github import DOCS, PRODUCTS, RECORDED, SETTINGS
from tests.support import SET_ONE, SKILL_ROOT, full_constants

from verify.control import DEFAULT_CONSTANTS, ceiling_of, mode_of, settings, validate_constants, validate_hosts

SETTINGS_PATH = "authority/settings.json"


def text(obj) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj)


def host_map() -> dict:
    return {
        "schema": 1,
        "machine_account": "vadgr-machine",
        "phone_bridge_machine": "macbook-air",
        "machines": [
            {"machine_id": "windows-pc"},
            {"machine_id": "macbook-air"},
        ],
        "hosts": [
            {"host_id": "vadgr-win-01", "hostname": "VADGR-WINDOWS", "machine_id": "windows-pc", "platform": "windows",
             "profile": "native", "architecture": "x86_64", "role": "primary", "port_range": [20000, 20099]},
            {"host_id": "vadgr-wsl-01", "hostname": "vadgr-windows", "machine_id": "windows-pc", "platform": "wsl",
             "profile": "cli", "architecture": "x86_64", "role": "primary", "port_range": [20100, 20199]},
            {"host_id": "vadgr-linux-01", "hostname": "vadgr-linux-guest", "machine_id": "windows-pc", "platform": "linux",
             "profile": "native", "architecture": "x86_64", "role": "primary", "port_range": [20200, 20299]},
            {"host_id": "vadgr-macos-01", "hostname": "vadgr-macbook", "machine_id": "macbook-air", "platform": "macos",
             "profile": "native", "architecture": "arm64", "role": "primary", "port_range": [20000, 20099]},
        ],
    }


class ConstantsValidationTests(unittest.TestCase):
    def test_the_design_defaults_with_the_set_one_constants_are_valid(self):
        self.assertEqual(validate_constants(full_constants()), [])

    def test_the_design_defaults_carry_the_design_values(self):
        c = DEFAULT_CONSTANTS
        self.assertEqual(
            (c["lease_duration_s"], c["holder_safety_window_s"], c["observer_takeover_window_s"],
             c["lease_renewal_interval_s"], c["ledger_push_retry_s"], c["supervisor_call_timeout_s"],
             c["failed_start_limit"], c["absence_window_s"], c["canary_ticks"], c["canary_window_s"]),
            (900, 480, 900, 120, 120, 120, 3, 21 * 86400, 10, 86400),
        )

    def _problems(self, **changes) -> list:
        return validate_constants(copy.deepcopy(full_constants(**changes)))

    def test_safety_window_must_be_shorter_than_takeover_window(self):
        problems = self._problems(holder_safety_window_s=900)
        self.assertTrue(any("holder_safety_window_s" in p and "observer_takeover_window_s" in p for p in problems))

    def test_takeover_window_must_equal_lease_duration(self):
        problems = self._problems(observer_takeover_window_s=1000)
        self.assertTrue(any("lease_duration_s" in p for p in problems))

    def test_two_renewals_must_fit_in_the_safety_window(self):
        self.assertTrue(self._problems(lease_renewal_interval_s=240))
        self.assertEqual(self._problems(lease_renewal_interval_s=239), [])

    def test_heartbeat_must_be_shorter_than_stale_limit(self):
        self.assertTrue(self._problems(heartbeat_period_s=1200))

    def test_first_backoff_not_longer_than_last(self):
        self.assertTrue(self._problems(backoff_initial_s=7200))

    def test_missing_and_unknown_keys_are_problems(self):
        c = copy.deepcopy(full_constants())
        del c["stale_limit_s"]
        c["stale_limt_s"] = 1200
        problems = validate_constants(c)
        self.assertTrue(any("stale_limit_s" in p and "missing" in p for p in problems))
        self.assertTrue(any("stale_limt_s" in p and "unknown" in p for p in problems))

    def test_values_must_be_positive_integers(self):
        for bad in (0, -5, 1.5, True, "60", None):
            with self.subTest(bad=bad):
                self.assertTrue(self._problems(stuck_grace_s=bad))

    def test_not_an_object_is_a_problem(self):
        self.assertTrue(validate_constants([1, 2]))


class SetOneConstantsTests(unittest.TestCase):
    """The constants the verifying modules read, each of one shape."""

    def _problems(self, key, value) -> list:
        c = copy.deepcopy(full_constants())
        c[key] = value
        return validate_constants(c)

    def assertProblem(self, key, value):
        problems = self._problems(key, value)
        self.assertTrue(any(key in p for p in problems), (key, value, problems))

    def test_set_one_constants_the_timing_defaults_alone_lack_every_set_one_key(self):
        problems = validate_constants(copy.deepcopy(DEFAULT_CONSTANTS))
        for key in SET_ONE:
            with self.subTest(key=key):
                self.assertTrue(any(key in p and "missing" in p for p in problems))

    def test_set_one_constants_each_set_one_key_missing_is_a_problem(self):
        for key in SET_ONE:
            with self.subTest(key=key):
                c = copy.deepcopy(full_constants())
                del c[key]
                self.assertTrue(any(key in p and "missing" in p for p in validate_constants(c)))

    def test_set_one_constants_python_is_major_dot_minor_as_a_string(self):
        for bad in ("3", "3.12.1", 3.12, "3.x", " 3.12", "3..12", "", True, None):
            with self.subTest(bad=bad):
                self.assertProblem("python", bad)
        self.assertEqual(self._problems("python", "3.13"), [])

    def test_set_one_constants_lists_of_distinct_non_empty_strings(self):
        for key in ("expression_allow", "set_two_environments", "script_tools", "script_modules",
                    "script_expressions", "script_env"):
            for bad in ([""], ["a", "a"], [1], "a", None, {"a": 1}, [True]):
                with self.subTest(key=key, bad=bad):
                    self.assertProblem(key, bad)
            with self.subTest(key=key, good=True):
                self.assertEqual(self._problems(key, ["a", "b"]), [])

    def test_set_one_constants_action_pins_are_forty_lower_case_hex_characters(self):
        for bad in ({"actions/checkout": "0" * 39}, {"actions/checkout": "A" * 40},
                    {"actions/checkout": "g" * 40}, {"actions/checkout": "0" * 41},
                    {"checkout": "0" * 40}, {"actions/checkout": None}, ["actions/checkout"], {"": "0" * 40},
                    {"a/b/c": "0" * 40}, {"actions/": "0" * 40}, {"/checkout": "0" * 40}):
            with self.subTest(bad=bad):
                self.assertProblem("action_allow", bad)
        self.assertEqual(self._problems("action_allow", {"actions/setup-python": "ab" * 20}), [])

    def test_set_one_constants_repositories_is_a_non_empty_map_of_owner_and_name(self):
        for bad in ({}, {"vadgr-skill": "vadgr-skill"}, {"vadgr-skill": "a/b/c"}, {"vadgr-skill": 1},
                    ["MONTBRAIN/vadgr-skill"], {"": "MONTBRAIN/x"}, {"a/b": "MONTBRAIN/x"},
                    {"vadgr-skill": "MONTBRAIN/"}, {"vadgr-skill": "/vadgr-skill"}):
            with self.subTest(bad=bad):
                self.assertProblem("repositories", bad)

    def test_set_one_constants_path_maps_name_held_repositories_and_relative_paths(self):
        for key in ("set_one_workflows", "set_one_code", "policy_documents", "workflow_migration"):
            for bad in ({"vadgr-mobile": ["x"]}, {"vadgr-skill": ["/x"]}, {"vadgr-skill": ["a\\b"]},
                        {"vadgr-skill": ["a/../b"]}, {"vadgr-skill": ["./a"]}, {"vadgr-skill": ["a//b"]},
                        {"vadgr-skill": [""]}, {"vadgr-skill": ["x", "x"]}, {"vadgr-skill": "x"},
                        {"vadgr-skill": [1]}, ["x"], {"vadgr-skill": ["a/"*1 + "/"]}, {"vadgr-skill": [".."]}):
                with self.subTest(key=key, bad=bad):
                    self.assertProblem(key, bad)
            with self.subTest(key=key, good=True):
                self.assertEqual(self._problems(key, {"vadgr-skill": ["a/b.py", "c"]}), [])

    def test_set_one_constants_only_set_one_code_takes_a_folder(self):
        self.assertEqual(self._problems("set_one_code", {"vadgr-skill": ["verify/", "a/b.py"]}), [])
        for key in ("set_one_workflows", "policy_documents", "workflow_migration"):
            with self.subTest(key=key):
                self.assertProblem(key, {"vadgr-skill": ["verify/"]})

    def test_set_one_constants_gate_repository_is_a_held_name(self):
        for bad in ("vadgr-mobile", "", 1, None, ["vadgr-skill"]):
            with self.subTest(bad=bad):
                self.assertProblem("gate_repository", bad)

    def test_set_one_constants_decision_register_shape(self):
        good = {"repo": "vadgr-docs", "path": "PLANS.md", "heading": "# Part 2: the decision register"}
        self.assertEqual(self._problems("decision_register", dict(good, heading=None)), [])
        for bad in (dict(good, path=None), dict(good, extra=1), {"repo": "vadgr-docs", "path": "PLANS.md"},
                    dict(good, heading=""), dict(good, heading=True), dict(good, repo="vadgr-mobile"),
                    dict(good, path="/PLANS.md"), "PLANS.md", None):
            with self.subTest(bad=bad):
                self.assertProblem("decision_register", bad)

    def test_set_one_constants_plan_shape(self):
        good = {"repo": "vadgr-docs", "plans": "PLANS.md", "progress": "PROGRESS.md"}
        for bad in ({"repo": "vadgr-docs", "plans": "PLANS.md"}, dict(good, extra="x"), dict(good, plans=True),
                    dict(good, repo="vadgr-mobile"), dict(good, progress="a/../PROGRESS.md"), None):
            with self.subTest(bad=bad):
                self.assertProblem("plan", bad)

    def test_set_one_constants_review_tool_shape(self):
        good = {"version": "2.1.346", "sha256": "ab" * 32}
        self.assertEqual(self._problems("review_tool", good), [])
        for bad in (dict(good, extra="x"), {"version": "2.1.346"}, {"sha256": "ab" * 32}, dict(good, version="2.1"),
                    dict(good, version="2.1.346/../x"), dict(good, version="latest"), dict(good, version="2.1.346\n"),
                    dict(good, version=2), dict(good, sha256="AB" * 32), dict(good, sha256="ab" * 31),
                    dict(good, sha256=None), "2.1.346", None, []):
            with self.subTest(bad=bad):
                self.assertProblem("review_tool", bad)

    def test_the_review_limits_are_whole_numbers_above_zero(self):
        for key in ("review_input_limit_bytes", "review_daily_cap", "review_error_retries"):
            self.assertIn(key, DEFAULT_CONSTANTS)
            for bad in (0, -1, 1.5, "3", True, None):
                with self.subTest(key=key, bad=bad):
                    self.assertProblem(key, bad)

    def test_set_one_constants_the_keys_with_no_reader_are_gone(self):
        for key in ("canary_soak_s", "streak_length"):
            with self.subTest(key=key):
                self.assertNotIn(key, DEFAULT_CONSTANTS)
                c = copy.deepcopy(full_constants())
                c[key] = 1
                self.assertTrue(any(key in p and "unknown" in p for p in validate_constants(c)))

    def test_set_one_constants_every_key_the_verifying_modules_read_is_a_key_of_the_file(self):
        import re
        read = set()
        for path in sorted((SKILL_ROOT / "verify").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            read |= set(re.findall(r'constants\[\s*"(\w+)"\s*\]', text))
            read |= set(re.findall(r'constants\.get\(\s*"(\w+)"', text))
        self.assertTrue(read)
        self.assertEqual(read - set(full_constants()), set())

    def test_set_one_constants_every_set_one_key_is_read_by_a_verifying_module(self):
        from verify.control import SET_ONE_KEYS
        text = "".join(p.read_text(encoding="utf-8") for p in sorted((SKILL_ROOT / "verify").glob("*.py")))
        self.assertEqual([k for k in SET_ONE_KEYS if f'"{k}"' not in text], [])

    def test_set_one_constants_feed_the_verifying_modules(self):
        from verify import closure, compare, workflows

        class Facts:
            def required(self, repo, branch): return []
            def ran(self, repo, sha): return set()
            def released(self, repo, version): return False
            def newest(self, repo): return None
            def merged(self, full, number): return False

        c = copy.deepcopy(full_constants())
        self.assertEqual(validate_constants(c), [])
        workflows.Rules.of(c)
        closure.Allow.of(c)
        pin, _, _, code = closure._settings(c, "vadgr-skill")
        self.assertEqual((pin, code), ("3.12", ["verify/", "oracle/"]))
        for repo in c["repositories"]:
            with self.subTest(repo=repo):
                compare.compare(repo, {}, {}, Facts(), "main", "abc", c, "owner", None)

    def test_set_one_constants_a_wrong_shape_is_a_problem_never_an_error(self):
        for key in SET_ONE:
            for bad in (True, 1, None, [], {}, "x", [[]], {"x": {}}):
                with self.subTest(key=key, bad=bad):
                    self.assertIsInstance(self._problems(key, bad), list)

    def test_set_one_constants_a_wrong_shape_inside_the_register_or_the_plan_is_a_problem_never_an_error(self):
        for key in ("decision_register", "plan"):
            for field in SET_ONE[key]:
                for bad in ([], {}, None, 1, True, [[]], {"x": {}}):
                    if field == "heading" and bad is None:
                        continue  # a heading of null names the whole file
                    with self.subTest(key=key, field=field, bad=bad):
                        self.assertProblem(key, dict(SET_ONE[key], **{field: bad}))


class HostMapValidationTests(unittest.TestCase):
    def test_the_first_version_map_is_valid(self):
        self.assertEqual(validate_hosts(host_map()), [])

    def _with(self, change) -> list:
        m = host_map()
        change(m)
        return validate_hosts(m)

    def test_duplicate_host_id(self):
        self.assertTrue(self._with(lambda m: m["hosts"][1].update(host_id="vadgr-win-01")))

    def test_duplicate_machine_id(self):
        self.assertTrue(self._with(lambda m: m["machines"][1].update(machine_id="windows-pc")))

    def test_host_on_an_unlisted_machine(self):
        self.assertTrue(self._with(lambda m: m["hosts"][3].update(machine_id="mini-pc")))

    def test_unknown_platform(self):
        self.assertTrue(self._with(lambda m: m["hosts"][0].update(platform="freebsd")))

    def test_wsl_must_be_command_line_only(self):
        self.assertTrue(self._with(lambda m: m["hosts"][1].update(profile="native")))

    def test_other_platforms_must_be_native(self):
        self.assertTrue(self._with(lambda m: m["hosts"][2].update(profile="cli")))

    def test_two_primaries_on_one_platform(self):
        def add(m):
            m["machines"].append({"machine_id": "mini-pc"})
            m["hosts"].append({"host_id": "vadgr-linux-02", "hostname": "vadgr-mini", "machine_id": "mini-pc", "platform": "linux",
                               "profile": "native", "architecture": "x86_64", "role": "primary",
                               "port_range": [20000, 20099]})
        self.assertTrue(self._with(add))

    def test_a_backup_beside_a_primary_is_valid(self):
        def add(m):
            m["machines"].append({"machine_id": "mini-pc"})
            m["hosts"].append({"host_id": "vadgr-linux-02", "hostname": "vadgr-mini", "machine_id": "mini-pc", "platform": "linux",
                               "profile": "native", "architecture": "x86_64", "role": "backup",
                               "port_range": [20000, 20099]})
        self.assertEqual(self._with(add), [])

    def test_a_platform_with_no_primary(self):
        self.assertTrue(self._with(lambda m: m["hosts"][3].update(role="backup")))

    def test_overlapping_ports_on_one_machine(self):
        self.assertTrue(self._with(lambda m: m["hosts"][1].update(port_range=[20050, 20150])))

    def test_port_range_out_of_bounds_or_reversed(self):
        for bad in ([80, 200], [20000, 70000], [20099, 20000], [20000], "20000-20099"):
            with self.subTest(bad=bad):
                self.assertTrue(self._with(lambda m, b=bad: m["hosts"][0].update(port_range=b)))

    def test_phone_bridge_on_an_unlisted_machine(self):
        self.assertTrue(self._with(lambda m: m.update(phone_bridge_machine="phone-shelf")))

    def test_every_host_row_needs_its_own_host_name(self):
        for bad in (None, "", " ", 4):
            self.assertTrue(self._with(lambda m, b=bad: m["hosts"][2].update(hostname=b)), bad)
        self.assertTrue(self._with(lambda m: m["hosts"][2].pop("hostname")))

    def test_a_host_name_and_platform_name_one_host(self):
        # Setup finds its row by these two, ignoring case, so they must decide.
        def same(m):
            m["hosts"].append(dict(m["hosts"][2], host_id="vadgr-linux-02", role="backup",
                                   hostname="VADGR-Linux-Guest", port_range=[20300, 20399]))
        self.assertTrue(self._with(same))

    def test_a_wsl_host_shares_its_windows_name(self):
        m = host_map()
        self.assertEqual(m["hosts"][0]["hostname"].lower(), m["hosts"][1]["hostname"].lower())
        self.assertEqual(validate_hosts(m), [])

    def test_a_wrong_type_anywhere_is_a_problem_never_an_error(self):
        wrong = ([], {}, None, 1.5, True, [[]], "")
        for key in host_map():
            for value in wrong:
                self.assertTrue(self._with(lambda m, k=key, v=value: m.update({k: v})), (key, value))
        for key in host_map()["hosts"][0]:
            for value in wrong:
                self.assertTrue(self._with(lambda m, k=key, v=value: m["hosts"][0].update({k: v})), (key, value))
        for value in wrong:
            self.assertTrue(self._with(lambda m, v=value: m["machines"][0].update(machine_id=v)), value)
            self.assertTrue(self._with(lambda m, v=value: m["hosts"].append(v)), value)
            self.assertTrue(self._with(lambda m, v=value: m["machines"].append(v)), value)

    def test_missing_host_field(self):
        self.assertTrue(self._with(lambda m: m["hosts"][0].pop("architecture")))


class ConstantsTypeTests(unittest.TestCase):
    def test_a_wrong_type_anywhere_is_a_problem_never_an_error(self):
        for key in DEFAULT_CONSTANTS:
            for value in ([], {}, None, 1.5, True, "900", 0, -1):
                self.assertTrue(validate_constants(full_constants(**{key: value})), (key, value))


class RecordTests(unittest.TestCase):
    def test_an_absent_ceiling_is_L4_and_not_frozen(self):
        got = ceiling_of(None)
        self.assertEqual((got.level, got.frozen, got.why), ("L4", False, ""))

    def test_every_level_of_the_ladder(self):
        for n in range(5):
            for frozen in (False, True):
                got = ceiling_of(text({"schema": 1, "ceiling": f"L{n}", "frozen": frozen}))
                self.assertEqual((got.level, got.frozen, got.why), (f"L{n}", frozen, ""))

    def test_a_ceiling_that_cannot_be_read_is_L0_and_frozen(self):
        good = {"schema": 1, "ceiling": "L3", "frozen": False}
        for bad in ("{", "[]", "null", {}, dict(good, ceiling="L5"), dict(good, ceiling="l3"), dict(good, ceiling=3),
                    dict(good, schema=2), dict(good, schema=True), dict(good, frozen="no"), dict(good, frozen=0),
                    dict(good, extra=1), {"schema": 1, "ceiling": "L3"}):
            got = ceiling_of(text(bad))
            self.assertEqual((got.level, got.frozen), ("L0", True), bad)
            self.assertIn("cannot be read", got.why)

    def test_an_absent_mode_is_the_schedule(self):
        got = mode_of(None)
        self.assertEqual((got.mode, got.since, got.why), ("schedule", None, ""))

    def test_every_mode(self):
        for mode in ("A", "B", "schedule"):
            got = mode_of(text({"schema": 1, "mode": mode, "since": "2026-12-05T09:30:15Z"}))
            self.assertEqual((got.mode, got.since, got.why), (mode, "2026-12-05T09:30:15Z", ""))

    def test_a_mode_that_cannot_be_read_is_A(self):
        good = {"schema": 1, "mode": "B", "since": "2026-12-05T09:30:15Z"}
        for bad in ("{", "[]", "null", {}, dict(good, mode="b"), dict(good, mode="C"), dict(good, mode=None),
                    dict(good, schema=2), dict(good, schema=True), dict(good, since="2026-12-05"),
                    dict(good, since="2026-12-05T09:30:15"), dict(good, since="2026-13-05T09:30:15Z"),
                    dict(good, since=1), dict(good, extra=1), {"schema": 1, "mode": "B"}):
            got = mode_of(text(bad))
            self.assertEqual((got.mode, got.since), ("A", None), bad)
            self.assertIn("cannot be read", got.why)


class SettingsTests(unittest.TestCase):
    """The owner's settings, read from the text of authority/settings.json."""

    def test_his_settings_are_read_with_no_reason(self):
        self.assertEqual(settings(json.dumps(SETTINGS)), (SETTINGS, []))

    def test_no_file_is_no_settings_and_says_so(self):
        self.assertEqual(settings(None), (None, [f"{SETTINGS_PATH} is missing on the control branch"]))

    def test_settings_that_cannot_be_read_are_none_with_one_reason(self):
        for value in ("{", "[]", {}, dict(SETTINGS, schema=2), dict(SETTINGS, owner=""), dict(SETTINGS, owner=[]),
                      dict(SETTINGS, products=[]), dict(SETTINGS, products="x"), dict(SETTINGS, products=[3]),
                      dict(SETTINGS, docs="nodash"), dict(SETTINGS, store="a/b/c"), dict(SETTINGS, recorded=[]),
                      dict(SETTINGS, extra=1), dict(SETTINGS, docs=SETTINGS["store"]), dict(SETTINGS, products=["ORG/x?y"]),
                      {k: v for k, v in SETTINGS.items() if k != "skill"}, dict(SETTINGS, skill=None),
                      dict(SETTINGS, skill="nodash"), dict(SETTINGS, skill=DOCS), dict(SETTINGS, skill=PRODUCTS[0])):
            with self.subTest(value=value):
                got, reasons = settings(text(value))
                self.assertIsNone(got)
                self.assertEqual(len(reasons), 1)
                self.assertTrue(reasons[0].startswith(SETTINGS_PATH))

    def test_what_setup_judges_is_taken_in_any_form(self):
        for more in ({"plan": {"name": "team", "renews": "2027-06-01"}}, {"plan": "free"}, {"plan": None}, {"login_by_hand": ["a"]}, {"login_by_hand": 3}):
            with self.subTest(more=more):
                value = {**{k: v for k, v in SETTINGS.items() if k != "plan"}, **more}
                self.assertEqual(settings(json.dumps(value)), (value, []))

    def test_a_recorded_setting_with_no_date_is_a_reason_beside_the_settings(self):
        for key in RECORDED:
            recorded = {k: v for k, v in SETTINGS["recorded"].items() if k != key}
            with self.subTest(key=key):
                got, reasons = settings(json.dumps(dict(SETTINGS, recorded=recorded)))
                self.assertEqual(got["recorded"], recorded)
                self.assertEqual(len(reasons), 1)
                self.assertIn(key, reasons[0])
        got, reasons = settings(json.dumps(dict(SETTINGS, recorded=dict(SETTINGS["recorded"], unknown="2026-12-01"))))
        self.assertEqual(reasons, [f"{SETTINGS_PATH}: a recorded setting is unknown"])


if __name__ == "__main__":
    unittest.main()
