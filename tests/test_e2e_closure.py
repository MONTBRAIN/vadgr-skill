"""The live driver's rule for when a refusal covers a path its text names, which E2E-CL1 relies on."""

import unittest

from tests.e2e_closure import _appears, _cl4_passes, _covered, _located

AT = "job build: step 2: "


class CoverTests(unittest.TestCase):
    def test_a_line_refused_as_a_whole(self):
        said = [f"{AT}line 3: $(x): unresolved"]
        self.assertTrue(_covered(said, f"{AT}line 3: ", AT, True, "echo $(x) t/run.sh"))
        self.assertFalse(_covered(said, f"{AT}line 4: ", AT, True, "sh t/run.sh"))

    def test_a_refusal_that_only_names_the_path_covers_nothing(self):
        said = [f"{AT}line 1: ./T/RUN.sh: differs in case from t/run.sh"]
        self.assertFalse(_covered(said, f"{AT}line 1: ", AT, True, "./T/RUN.sh"))

    def test_the_one_command_of_a_line(self):
        said = [f"{AT}line 1: pytest: runs repository files"]
        self.assertTrue(_covered(said, f"{AT}line 1: ", AT, True, "python -m pytest t/test_x.py"))
        self.assertFalse(_covered(said, f"{AT}line 1: ", AT, True, "pytest; sh t/run.sh"))

    def test_a_step_whose_text_is_never_read(self):
        for refusal in ("shell 'dash': not a shell value the script rule reads",
                        "a run step with no shell on a runner whose shell is not known",
                        "working-directory ${{ x }}: a working folder that holds an expression"):
            with self.subTest(refusal=refusal):
                self.assertTrue(_covered([AT + refusal], f"{AT}line 5: ", AT, True, "sh t/run.sh"))
        later = [f"{AT}runs Python without actions/setup-python at 3.12 before it"]
        self.assertFalse(_covered(later, f"{AT}line 1: ", AT, True, "sh t/run.sh"))
        self.assertFalse(_covered([f"job other: step 2: shell 'dash': x"], f"{AT}line 1: ", AT, True, "sh t/run.sh"))

    def test_a_step_under_a_refused_default_shell(self):
        for said in (["job build: defaults.run.shell 'dash': not a shell value the script rule reads"],
                     ["defaults.run.shell 'dash': not a shell value the script rule reads"]):
            with self.subTest(said=said):
                self.assertTrue(_covered(said, f"{AT}line 1: ", AT, True, "sh t/run.sh"))
                # A step that names its own shell is read whatever the default is.
                self.assertFalse(_covered(said, f"{AT}line 1: ", AT, True, "sh t/run.sh", default=""))
        workflow = ["defaults.run.shell 'dash': not a shell value the script rule reads"]
        # A job's own default shell stands in for the workflow's.
        self.assertFalse(_covered(workflow, f"{AT}line 1: ", AT, True, "sh t/run.sh",
                                  default="job build: defaults.run.shell "))
        other = ["job test: defaults.run.shell 'dash': not a shell value the script rule reads"]
        self.assertFalse(_covered(other, f"{AT}line 1: ", AT, True, "sh t/run.sh"))

    def test_the_default_each_step_runs_under(self):
        doc = {"defaults": {"run": {"shell": "dash"}},
               "jobs": {"build": {"steps": [{"run": "one"}, {"run": "two", "shell": "bash"}]},
                        "test": {"defaults": {"run": {"shell": "zsh"}}, "steps": [{"run": "three"}]}}}
        lines = {text: default for text, _, line, _, default in _located(doc) if line}
        self.assertEqual(lines, {"one": "defaults.run.shell ", "two": "",
                                 "three": "job test: defaults.run.shell "})

    def test_a_shell_value_or_a_script_by_its_own_refusal(self):
        self.assertTrue(_covered([f"{AT}with.script: JavaScript that no rule parses"], f"{AT}with.script", AT, False, "x"))
        self.assertFalse(_covered([], f"{AT}shell", AT, False, "bash t/wrap.sh {0}"))

    def test_where_each_text_stands(self):
        doc = {"defaults": {"run": {"shell": "dash"}},
               "jobs": {"build": {"steps": [{"uses": "a@b"}, {"run": "one\ntwo", "shell": "bash"}]}}}
        self.assertEqual(list(_located(doc)), [
            ("dash", "defaults.run.shell", False, "defaults.run.shell", ""),
            ("one", f"{AT}line 1: ", True, AT, ""), ("two", f"{AT}line 2: ", True, AT, ""),
            ("bash", f"{AT}shell", False, AT, "")])

    def test_a_path_appears_with_backslashes_and_any_case(self):
        self.assertTrue(_appears("t/run.cmd", "call T\\RUN.cmd"))
        self.assertTrue(_appears("t/run.sh", "sh ./t/run.sh --go"))
        self.assertFalse(_appears("t/run.sh", "sh t/run.sh.bak"))


SCAN = ".github/workflows/secret-scan.yml"
UNDER = ["oracle/a.py", "verify/b.py"]
STEP = "job scan: step 2: "
# The real scan step's refusals, as the closure words them; each line's text after its form is mine.
EXACT = ([(SCAN, f"{STEP}env {k}: a name script_env does not name, dynamic")
          for k in ("DEFAULT", "HEAD_SHA", "EVENT", "BEFORE", "BASE")]
         + [(SCAN, f"{STEP}line {n}: {form}: does not fit: unresolved")
            for n, form in ((12, "${ARGS[@]}"), (2, "["), (9, "("), (6, "$(x"), (8, "["), (1, "("), (11, "${ARGS[@]}"),
                            (5, "["))])


class SkillCellTests(unittest.TestCase):
    def passes(self, listed=UNDER, outside=(), refused_under=(), refusals=EXACT):
        return _cl4_passes(UNDER, list(listed), list(outside), list(refused_under), list(refusals))

    def test_the_scan_step_s_refusals_and_no_other(self):
        self.assertTrue(self.passes())
        self.assertTrue(self.passes(refusals=list(reversed(EXACT))))

    def test_what_the_cell_does_not_allow(self):
        moved = [(SCAN, w.replace("line 6: $(x", "line 7: $(x")) for _, w in EXACT]
        other_form = [(SCAN, w.replace("line 2: [", "line 2: (")) for _, w in EXACT]
        for case in ({"listed": UNDER[:1]}, {"outside": ["scripts/check_no_secrets.py"]},
                     {"refused_under": ["verify/b.py"]}, {"refusals": EXACT[1:]}, {"refusals": EXACT[:-1]},
                     {"refusals": EXACT + [EXACT[-1]]}, {"refusals": moved}, {"refusals": other_form},
                     {"refusals": EXACT + [(SCAN, f"{STEP}line 3: pytest: runs repository files")]},
                     {"refusals": EXACT + [(SCAN, f"{STEP}env PATH: a name script_env does not name, dynamic")]},
                     {"refusals": [(".github/workflows/ci.yml", w) for _, w in EXACT]},
                     {"refusals": [(SCAN, w.replace("job scan: step 2", "job scan: step 3")) for _, w in EXACT]},
                     {"refusals": [(SCAN, w.replace(": unresolved", "")) if "line 5" in w else (SCAN, w) for _, w in EXACT]}):
            with self.subTest(case=case):
                self.assertFalse(self.passes(**case))

if __name__ == "__main__":
    unittest.main()
