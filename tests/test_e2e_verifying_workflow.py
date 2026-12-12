"""The live driver of the verifying workflow's file, offline: a stand-in for the host's gh answers
from texts built from the check's test parts, so the cell's judgement runs with no host."""

import base64
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests import e2e_verifying_workflow as E
from tests.support import discard
from tests.test_verifying_workflow import CONSTANTS, OTHER, PIN, SKILL, contract, drop, other_file, text
from tests.verifying_workflow import PATH
from verify.workflow_yaml import load

REF = "feat/workflow"
SHA = "e" * 40
FOLDER = ".github/workflows"
# The upload action's input as its own file describes it, in a few words.
ACTION = "inputs:\n  if-no-files-found:\n    description: 'One of warn, error or ignore.'\n    default: warn\n"
# The suite runs where nothing is installed, so PyYAML, the live run's oracle, is stood in for by the
# subset's own reader: the cell judges the same, and only the live run compares with PyYAML.
def _read(stream) -> object:
    return load(stream.decode("utf-8") if isinstance(stream, bytes) else stream)    # PyYAML takes both


yaml = types.SimpleNamespace(BaseLoader=object(), load=lambda stream, Loader: _read(stream), safe_load=_read)


def encoded(data) -> dict:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii")}


class Host:
    """The answers gh would give, by path; every other path is a failed read."""

    def __init__(self, files: dict, settings: dict | None = None, action: str = ACTION, base: dict | None = None):
        constants = {k: v for k, v in CONSTANTS.items() if k != "set_one_workflows"}
        constants["set_one_workflows"] = {"vadgr-docs": [f"{FOLDER}/secret-scan.yml"]}
        self.asked = []
        self.answers = {f"repos/{E.DOCS}/commits/{REF}": {"sha": SHA}, f"repos/{E.DOCS}": {"default_branch": "main"},
                        f"repos/{E.DOCS}/contents/constants.json?ref=control": encoded(json.dumps(constants)),
                        f"repos/{E.DOCS}/git/trees/control?recursive=1": {"tree": [{"path": "constants.json"}]},
                        f"repos/{E.UPLOAD}/contents/action.yml?ref={PIN}": encoded(action)}
        for ref, by_path in ((SHA, files), ("main", base or {})):
            self.answers[f"repos/{E.DOCS}/contents/{FOLDER}?ref={ref}"] = [
                {"type": "file", "name": p.rpartition("/")[2]} for p in by_path]
            for p, data in by_path.items():
                self.answers[f"repos/{E.DOCS}/contents/{p}?ref={ref}"] = encoded(data)
        if settings is not None:
            self.answers[f"repos/{E.DOCS}/git/trees/control?recursive=1"]["tree"].append({"path": E.SETTINGS})
            self.answers[f"repos/{E.DOCS}/contents/{E.SETTINGS}?ref=control"] = encoded(json.dumps(settings))

    def __call__(self, path: str):
        self.asked.append(path)
        if path not in self.answers:
            raise RuntimeError(f"gh api {path}: not found")
        return self.answers[path]


FIXTURE = {"files": {E.SETTINGS: {"skill": SKILL}}}


class W1Tests(unittest.TestCase):
    def run_cell(self, host: Host, fixture: dict = FIXTURE) -> tuple[int, dict]:
        evidence = Path(tempfile.mkdtemp())
        self.addCleanup(discard, evidence)
        with mock.patch.dict(sys.modules, {"yaml": yaml}), mock.patch("sys.stdout"):
            code = E.main(evidence, REF, fixture, gh=host)
        results = json.loads(next(evidence.glob("*/results.json")).read_text(encoding="utf-8"))
        return code, results

    def test_the_contract_at_the_ref_passes_and_the_evidence_keeps_no_text_of_a_file(self):
        files = {PATH: text(contract()), OTHER: text(other_file("read"))}
        code, results = self.run_cell(Host(files))
        self.assertEqual(code, 0, results)
        observed = results["cells"][0]["observed"]
        self.assertEqual((observed["problems"], observed["set"], observed["refused"], observed["closure_refused"]), ([], 1, [], []))
        self.assertEqual((observed["parity"], observed["skill_from"], observed["command"]["exit"]), ("same", "fixture", 0))
        self.assertTrue(observed["repositories_are_the_skill"] and observed["if_no_files_found_reads_error"])
        self.assertEqual(sorted(observed["files"]), sorted(files))
        self.assertTrue(results["removed"])
        kept = json.dumps(results)
        for fragment in ("verify.compute", "RUNNER_TEMP", "*/30", "RELEASE_APP_KEY"):
            self.assertNotIn(fragment, kept)

    def test_a_file_that_breaks_a_rule_fails_with_the_rule_named(self):
        broken = contract()
        drop(broken["jobs"]["act"], "if")
        code, results = self.run_cell(Host({PATH: text(broken)}))
        self.assertEqual(code, 1)
        observed = results["cells"][0]["observed"]
        self.assertEqual({p.split(": ")[0] for p in observed["problems"]}, {"act-if"})
        self.assertEqual((observed["command"]["exit"], observed["command"]["names"]), (1, ["act-if"]))

    def test_the_skill_comes_from_the_control_branch_when_it_holds_the_settings(self):
        code, results = self.run_cell(Host({PATH: text(contract())}, settings={"skill": "MONTBRAIN/another"}))
        observed = results["cells"][0]["observed"]
        self.assertEqual((code, observed["skill_from"], observed["repositories_are_the_skill"]), (1, "control", False))
        code, results = self.run_cell(Host({PATH: text(contract())}, settings={"skill": SKILL}))
        self.assertEqual(code, 0)

    def test_a_fixture_skill_that_differs_fails(self):
        code, results = self.run_cell(Host({PATH: text(contract())}), {"files": {E.SETTINGS: json.dumps({"skill": "x/y"})}})
        self.assertEqual((code, results["cells"][0]["observed"]["repositories_are_the_skill"]), (1, False))

    def test_an_upload_action_without_the_error_value_fails(self):
        for action in ("inputs:\n  if-no-files-found:\n    description: 'One of warn or ignore.'\n", "inputs: {}\n", "runs: {}\n"):
            with self.subTest(action=action):
                code, results = self.run_cell(Host({PATH: text(contract())}, action=action))
                self.assertEqual((code, results["cells"][0]["observed"]["if_no_files_found_reads_error"]), (1, False))

    def test_the_file_on_the_default_branch_is_the_base(self):
        host = Host({PATH: text(contract())}, base={PATH: "on: push\n"})
        code, results = self.run_cell(host)
        self.assertEqual(code, 0)
        self.assertIn(f"repos/{E.DOCS}/contents/{PATH}?ref=main", host.asked)
        self.assertIsNotNone(results["cells"][0]["observed"]["base_sha256"])

    def test_no_file_or_a_failed_read_fails_the_cell_and_still_removes_the_folder(self):
        code, results = self.run_cell(Host({OTHER: text(other_file("read"))}))
        self.assertEqual((code, results["removed"]), (1, True))
        self.assertEqual({p.split(": ")[0] for p in results["cells"][0]["observed"]["problems"]}, {"set-one"})
        host = Host({PATH: text(contract())})
        del host.answers[f"repos/{E.DOCS}/contents/constants.json?ref=control"]
        code, results = self.run_cell(host)
        self.assertEqual((code, results["removed"]), (1, True))
        self.assertIn("RuntimeError", results["cells"][0]["observed"]["reason"])

    def test_a_subset_tree_that_differs_from_baseloaders_fails(self):
        real = yaml.load

        def other(stream, Loader):
            return {"on": None} if Loader is yaml.BaseLoader else real(stream, Loader=Loader)

        with mock.patch.object(yaml, "load", side_effect=other):
            code, results = self.run_cell(Host({PATH: text(contract())}))
        observed = results["cells"][0]["observed"]
        self.assertEqual((code, observed["parity"], observed["if_no_files_found_reads_error"]), (1, "different", True))

    def command(self, code: int) -> Path:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(discard, folder)
        (folder / "stand_in.py").write_text(f"import sys\nsys.exit({code})\n", encoding="utf-8")
        return folder / "stand_in.py"

    def test_the_cell_judges_the_commands_exit_and_the_problems_each_on_its_own(self):
        with mock.patch.object(E, "SCRIPT", self.command(1)):
            code, results = self.run_cell(Host({PATH: text(contract())}))
        observed = results["cells"][0]["observed"]
        self.assertEqual((code, observed["problems"], observed["command"]["exit"]), (1, [], 1))
        broken = contract()
        drop(broken["jobs"]["act"], "if")
        with mock.patch.object(E, "SCRIPT", self.command(0)):
            code, results = self.run_cell(Host({PATH: text(broken)}))
        observed = results["cells"][0]["observed"]
        self.assertEqual((code, observed["command"]["exit"], observed["set"], observed["refused"]), (1, 0, 1, []))
        self.assertTrue(observed["problems"])

    def test_the_constants_gain_the_three_entries_once(self):
        given = {"script_env": ["GH_TOKEN"], "script_modules": [], "set_one_workflows": {"vadgr-docs": ["a.yml"]}}
        out = E.with_entries(given)
        self.assertEqual(out["script_env"], ["GH_TOKEN", "ARTIFACT_SHA"])
        self.assertEqual(out["script_modules"], ["verify.fetch", "verify.compute", "verify.act"])
        self.assertEqual(out["set_one_workflows"], {"vadgr-docs": ["a.yml", PATH]})
        self.assertEqual(E.with_entries(out), out)
        self.assertEqual(given["script_env"], ["GH_TOKEN"])

    def test_every_read_is_a_get_through_the_hosts_own_gh(self):
        with mock.patch.object(E.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout='{"a": 1}', stderr="")
            self.assertEqual(E.gh_api("repos/x/y"), {"a": 1})
        self.assertEqual(run.call_args.args[0], ["gh", "api", "repos/x/y"])
        with mock.patch.object(E.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr="no")
            with self.assertRaises(RuntimeError):
                E.gh_api("repos/x/y")

    def test_the_driver_holds_no_write(self):
        source = Path(E.__file__).read_text(encoding="utf-8")
        for word in ("--method", "-X", "POST", "PATCH", "PUT", "DELETE", "--input", "-f ", "-F "):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
