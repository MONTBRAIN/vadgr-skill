import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from verify.cells import blob
from verify.closure import Allow, File, closure, covered, lines, roots
from verify.owners import Owners
from verify.workflow_yaml import load
from verify.workflows import Rules, tree

SKILL = Path(__file__).resolve().parents[1]
ROOT = "root"
WF = ".github/workflows/release.yml"
PIN = "3.12"
SETUP = "      - uses: actions/setup-python@x\n        with:\n          python-version: '3.12'\n"
# The owner's script constants, given explicitly: none, and a few tools that run no code.
EMPTY = Allow()
TOOLS = Allow(tools=frozenset({"echo", "tool", "tee", "git"}))


class FileTests(unittest.TestCase):
    BLOB = ("0123456789abcdef" * 3)[:40]

    def test_a_file_needs_its_git_blob_id(self):
        with self.assertRaises(TypeError):
            File("100644", b"x")
        self.assertEqual(File("100644", b"x", self.BLOB), File(mode="100644", data=b"x", blob=self.BLOB))
        self.assertIsNone(File("100644", None, self.BLOB).data)

    def test_two_files_are_equal_by_mode_and_blob_whatever_their_data(self):
        one, other = self.BLOB, self.BLOB[::-1]
        for a, b in ((File("100644", b"x", one), File("100644", b"y", one)),
                     (File("100644", None, one), File("100644", b"x", one))):
            with self.subTest(a=a, b=b):
                self.assertEqual(a, b)
                self.assertEqual(hash(a), hash(b))
        self.assertNotEqual(File("100644", None, one), File("100644", None, other))
        self.assertNotEqual(File("100644", b"x", one), File("100755", b"x", one))

    def test_two_unread_evidence_files_of_different_blobs_differ(self):
        """compare finds a differing path by File equality, so two unread files are told apart by blob."""
        base = {"e2e_evidence/1/run.log": File("100644", None, self.BLOB)}
        head = {"e2e_evidence/1/run.log": File("100644", None, self.BLOB[::-1])}
        self.assertNotEqual(base["e2e_evidence/1/run.log"], head["e2e_evidence/1/run.log"])
        self.assertEqual(base, {"e2e_evidence/1/run.log": File("100644", b"read", self.BLOB)})

    def test_the_manifest_gives_each_file_the_blob_id_git_gives(self):
        from verify.closure import _manifest
        bodies = {"a.py": ("100644", b"print(1)\n"), "run.sh": ("100755", b"#!/bin/sh\necho x\n"),
                  "empty": ("100644", b"")}
        with tempfile.TemporaryDirectory() as tmp:
            store, manifest = Path(tmp) / "store", Path(tmp) / "manifest.json"
            store.mkdir()
            entries = {}
            for name, (mode, data) in bodies.items():
                digest = hashlib.sha256(data).hexdigest()
                (store / digest).write_bytes(data)
                entries[name] = {"mode": mode, "sha256": digest}
            manifest.write_text(json.dumps(entries), encoding="utf-8")
            got = _manifest(manifest, store)
        for name, (mode, data) in bodies.items():
            git = subprocess.run(["git", "hash-object", "--no-filters", "--stdin"], input=data,
                                 capture_output=True, check=True).stdout.decode("ascii").strip()
            with self.subTest(name=name):
                self.assertEqual(got[name].blob, git)
                self.assertEqual((got[name].mode, got[name].data), (mode, data))


class PublicClassTests(unittest.TestCase):
    """The walk's runnable class is public, so the fetch job chooses by the same objects."""

    def test_the_runnable_extensions_and_the_executable_mode_are_public(self):
        from verify import closure as module
        self.assertEqual(module.EXECUTABLE, "100755")
        self.assertIn(".py", module.RUNNABLE)
        self.assertIn(".exe", module.RUNNABLE)
        self.assertTrue(all(e.startswith(".") and e == e.lower() for e in module.RUNNABLE))
        self.assertFalse(hasattr(module, "_SCRIPT_EXT"))
        self.assertFalse(hasattr(module, "_EXECUTABLE"))

    def test_the_walk_reads_its_class_from_the_public_names(self):
        from verify import closure as module
        step_text = step("tool t/data", shell="bash")
        more = {"t/data": "x"}
        with unittest.mock.patch.object(module, "RUNNABLE", module.RUNNABLE + ("",)):
            self.assertIn("as data", flow(step_text, more, allow=TOOLS)[1].get(WF, ""))
        self.assertNotIn("as data", flow(step_text, more, allow=TOOLS)[1].get(WF, ""))
        with unittest.mock.patch.object(module, "EXECUTABLE", "100644"):
            self.assertIn("as data", flow(step_text, more, allow=TOOLS)[1].get(WF, ""))


class BytesOfTests(unittest.TestCase):
    """A file whose bytes were not fetched fails the reading: it is never refused or read as empty."""

    def test_bytes_of_gives_the_bytes_or_raises_not_fetched(self):
        from verify.closure import bytes_of
        from verify.record import NotFetched
        files = {"a": file_of("100644", b"x"), "b": File("100644", None, "0" * 40)}
        self.assertEqual(bytes_of(files, "a"), b"x")
        with self.assertRaises(NotFetched):
            bytes_of(files, "b")

    def test_a_file_the_walk_reads_with_no_data_raises_out_of_the_closure(self):
        from verify.record import NotFetched
        unread = File("100644", None, "0" * 40)
        for files, roots_ in (({"m.py": "import a\n", "a.py": unread}, {"m.py": ROOT}),
                              ({"m.py": unread}, {"m.py": ROOT})):
            with self.subTest(files=sorted(files)), self.assertRaises(NotFetched):
                closure(mk(files), roots_, {}, PIN, EMPTY)
        for text, more in ((step("sh build", shell="bash"), {"build": unread}),
                           (step("tool t/data", shell="bash"), {"t/data": unread})):
            with self.subTest(text=text), self.assertRaises(NotFetched):
                flow(text, more, allow=TOOLS)

    def test_check_raises_not_fetched_for_a_workflow_or_a_code_owners_file_with_no_data(self):
        from verify.closure import check
        from verify.record import NotFetched
        constants = CheckTests().constants()
        good = mk({WF: CheckTests.REL, "verify/a.py": "", ".github/CODEOWNERS": "* @owner\n"})
        for path in (WF, ".github/CODEOWNERS"):
            out = io.StringIO()
            with self.subTest(path=path), contextlib.redirect_stdout(out), self.assertRaises(NotFetched):
                check("r", {**good, path: File("100644", None, "0" * 40)}, good, constants, "owner", None)
            self.assertEqual(out.getvalue(), "")

    def test_a_set_one_workflow_that_runs_an_evidence_script_raises_and_prints_nothing(self):
        """The fetch job reads no blob under e2e_evidence/, so a set one workflow that runs one fails
        the reading of that pull request rather than read the script as empty."""
        from verify.closure import check
        from verify.record import NotFetched
        constants = CheckTests().constants()
        runs = CheckTests.REL.replace("python verify/a.py", "python e2e_evidence/1/run.py")
        good = mk({WF: CheckTests.REL, "verify/a.py": "", ".github/CODEOWNERS": "* @owner\n"})
        head = {**good, WF: mk({WF: runs})[WF], "e2e_evidence/1/run.py": File("100644", None, "0" * 40)}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(NotFetched):
            check("r", head, good, constants, "owner", None)
        self.assertEqual(out.getvalue(), "")


def mk(files):
    out = {}
    for path, value in files.items():
        if isinstance(value, File):
            out[path] = value
        else:
            out[path] = file_of("100644", value.encode("utf-8") if isinstance(value, str) else value)
    return out


def file_of(mode: str, data: bytes) -> File:
    return File(mode, data, blob(data))


def run(files, roots_, workflows=None, allow=EMPTY):
    found = closure(mk(files), roots_, workflows or {}, PIN, allow)
    each: dict[str, list] = {}
    for path, why in found.refused:
        each.setdefault(path, []).append(why)
    return found, {path: "; ".join(whys) for path, whys in each.items()}


def py(files, entry="m.py", allow=EMPTY):
    return run(files, {entry: ROOT}, allow=allow)


def flow(text, more=None, steps_prefix=SETUP, allow=EMPTY):
    doc = text if text.startswith("on:") else (
        "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
        "    steps:\n" + steps_prefix + text)
    files = {WF: doc, **(more or {})}
    return run(files, {WF: ROOT}, {WF: load(doc)}, allow)


def step(run_text, **keys):
    body = "      - run: |\n" + "".join(f"          {line}\n" for line in run_text.splitlines())
    for k, v in keys.items():
        body += f"        {k.replace('_', '-')}: {v}\n"
    return body


class TreeTests(unittest.TestCase):
    def test_two_paths_equal_but_for_case(self):
        _, refused = py({"m.py": "", "a/X.py": "", "a/x.py": ""})
        self.assertIn("case", refused["a/X.py"] + refused.get("a/x.py", ""))

    def test_a_link_and_a_submodule(self):
        for mode in ("120000", "160000"):
            with self.subTest(mode=mode):
                _, refused = py({"m.py": "import a\n", "a.py": file_of(mode, b"other.py")})
                self.assertIn("a.py", refused)
                _, refused = flow(step("sh tools/x.sh"), {"tools/x.sh": file_of(mode, b"x")})
                self.assertIn("tools/x.sh", refused)


class ShapeTests(unittest.TestCase):
    def test_a_workflow_of_an_unexpected_shape(self):
        for doc in ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  - a\n",
                    "on: workflow_dispatch\npermissions:\n  contents: write\ndefaults:\n  run: x\njobs:\n  a:\n"
                    "    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok\n",
                    "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
                    "    defaults: x\n    steps:\n      - run: echo ok\n",
                    "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
                    "    steps: x\n",
                    "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a: x\n"):
            with self.subTest(doc=doc):
                _, refused = flow(doc)
                self.assertIn("an unexpected shape", refused[WF])

    def test_python_nested_too_deep(self):
        self.assertIn("does not parse", py({"m.py": "x = " + "(" * 2000 + ")" * 2000 + "\n"})[1]["m.py"])
        # A call through a chain deeper than the recursion limit: deep on every platform, whatever its stack.
        self.assertIn("too deep", py({"m.py": "a" + ".b" * 5000 + "()\n"})[1]["m.py"])

    def test_a_code_entry_that_is_not_a_string(self):
        found, refused = roots(mk({"a.py": ""}), [], [5, ["x"]])
        self.assertEqual(found, {})
        self.assertEqual(len(refused), 2)


class RootTests(unittest.TestCase):
    CONSTANTS = {"expression_allow": [], "action_allow": {}, "set_two_environments": [],
                 "set_one_workflows": {"r": []}}

    def test_the_set_one_workflows_and_the_code(self):
        ci = "on: push\npermissions:\n  contents: read\njobs:\n  b:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok\n"
        rel = "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  b:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok\n"
        files = mk({".github/workflows/ci.yml": ci, WF: rel, "verify/a.py": "", "verify/sub/b.py": "", "lone.py": "",
                    "other.py": ""})
        heads = {p: f.data.decode() for p, f in files.items() if p.startswith(".github/")}
        wfs = tree("r", heads, heads, Rules.of(self.CONSTANTS))
        found, refused = roots(files, wfs, ["verify/", "lone.py", "missing/", "gone.py"])
        self.assertEqual(found, {WF: ROOT, "verify/a.py": ROOT, "verify/sub/b.py": ROOT, "lone.py": ROOT})
        self.assertEqual({p for p, _ in refused}, {"missing/", "gone.py"})

    def test_a_data_file_of_a_code_folder_is_listed_and_not_read(self):
        found, refused = run({"verify/schema.json": "{", "verify/a.py": ""},
                             {"verify/schema.json": ROOT, "verify/a.py": ROOT})
        self.assertIn("verify/schema.json", found.files)
        self.assertEqual(refused, {})


class WorkflowTests(unittest.TestCase):
    CHECKOUT = "      - uses: actions/checkout@x\n"

    def checkout(self, **given):
        lines = "".join(f"          {k}: {v}\n" for k, v in given.items())
        return self.CHECKOUT + ("        with:\n" + lines if lines else "")

    def test_a_checkout_that_overlays_the_walked_tree_is_refused(self):
        for steps, why in ((self.checkout(ref="${{ github.head_ref }}"), "ref"),
                           (self.checkout(ref="main", repository="${{ github.repository }}"), "ref"),
                           (self.checkout(ref="main", repository="${{github.repository}}"), "ref"),
                           (self.checkout(path="tools"), "path"),
                           (self.checkout() + self.checkout(), "second"),
                           (self.checkout() + self.checkout(repository="ORG/other", path="other"), "second"),
                           (self.checkout(repository="ORG/other", path="other"), "path")):
            with self.subTest(steps=steps):
                self.assertIn(why, flow(steps)[1].get(WF, ""))
        for steps in (self.checkout(), self.checkout(ref="${{ github.sha }}"), self.checkout(ref="${{github.sha}}"),
                      self.checkout(repository="MONTBRAIN/vadgr-skill", ref="${{ needs.fetch.outputs.skill }}"),
                      self.checkout(**{"fetch-depth": "0", "persist-credentials": "false"})):
            with self.subTest(steps=steps):
                self.assertEqual(flow(steps)[1], {})

    def test_the_action_names_are_read_as_github_reads_them(self):
        for steps, why in (("      - uses: Actions/Checkout@x\n        with:\n          path: tools\n", "path"),
                           (self.checkout() + "      - uses: ACTIONS/checkout@x\n", "second"),
                           (self.checkout() + "      - uses: actions/checkout/@x\n", "second"),
                           ("      - uses: Actions/Github-Script@x\n        with:\n          script: x\n", "JavaScript")):
            with self.subTest(steps=steps):
                self.assertIn(why, flow(steps)[1].get(WF, ""))

    def test_a_repository_named_by_another_expression_is_refused(self):
        for named in ("${{ github.event.repository.full_name }}", "${{ GITHUB.REPOSITORY }}",
                      "${{ github['repository'] }}", "${{ github.event.pull_request.head.repo.full_name }}"):
            with self.subTest(named=named):
                self.assertIn("with.repository", flow(self.checkout(repository=named))[1].get(WF, ""))

    def test_local_uses_refused(self):
        _, refused = flow("      - uses: ./tools/act\n", {"tools/act/action.yml": "runs:\n  using: composite\n"})
        self.assertIn("local", refused[WF])
        doc = "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    uses: ./.github/workflows/b.yml\n"
        _, refused = flow(doc)
        self.assertIn("local", refused[WF])

    def test_the_shell_values_the_rule_reads(self):
        for shell in ("'%ComSpec% /D /E:ON /V:OFF /S /C \"CALL \"{0}\"\"'", "powershell", "sh -e {0}", "cmd", "bash",
                      "pwsh -command \". '{0}'\"", "pwsh", "bash --noprofile --norc -eo pipefail {0}", "sh",
                      "powershell -command \". '{0}'\""):
            with self.subTest(shell=shell):
                self.assertEqual(flow(step("echo ok", shell=shell), allow=TOOLS)[1], {})
        for shell in ("bash -e {0}", "python", "bash t/wrap.sh {0}", "zsh", "[bash]"):
            with self.subTest(shell=shell):
                _, refused = flow(step("echo ok", shell=shell), {"t/wrap.sh": ""}, allow=TOOLS)
                self.assertIn("not a shell value", refused.get(WF, ""))

    def test_a_default_shell_the_rule_does_not_read(self):
        top = ("on: workflow_dispatch\npermissions:\n  contents: write\ndefaults:\n  run:\n    shell: bash -x {0}\n"
               "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok\n        shell: bash\n")
        job = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
               "    defaults:\n      run:\n        shell: dash\n    steps:\n      - run: echo ok\n")
        for doc in (top, job):
            with self.subTest(doc=doc):
                self.assertIn("not a shell value", flow(doc, allow=TOOLS)[1].get(WF, ""))

    def test_github_script_is_refused(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
               "    steps:\n      - uses: actions/github-script@x\n        with:\n          script: console.log(1)\n")
        self.assertIn("JavaScript", flow(doc)[1].get(WF, ""))
        # GitHub hands an action its inputs with case ignored, so Script is the same input.
        self.assertIn("JavaScript", flow(doc.replace("script: console", "Script: console"))[1].get(WF, ""))

    def test_the_shell_of_a_runner(self):
        windows = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: windows-2025\n"
                   "    steps:\n      - run: tool out\\dir\n")
        self.assertEqual(flow(windows, allow=TOOLS)[1], {})
        self.assertIn("unresolved", flow(step("tool out\\dir"), allow=TOOLS)[1].get(WF, ""))
        for runs_on in ("${{ matrix.os }}", "self-hosted", "[ubuntu-24.04]"):
            with self.subTest(runs_on=runs_on):
                doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n"
                       f"    runs-on: {runs_on}\n    steps:\n      - run: echo ok\n")
                self.assertIn("shell", flow(doc, allow=TOOLS)[1].get(WF, ""))
        uses_only = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n"
                     "    runs-on: ${{ matrix.os }}\n    steps:\n      - uses: actions/checkout@x\n")
        self.assertEqual(flow(uses_only)[1], {})
        macos = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: macos-15\n"
                 "    steps:\n      - run: tool $HOME\n")
        self.assertEqual(flow(macos, allow=TOOLS)[1], {})
        templated = macos.replace("macos-15", "ubuntu-${{ matrix.v }}")
        self.assertIn("shell", flow(templated, allow=TOOLS)[1].get(WF, ""))

    def test_working_folders(self):
        more = {"s/x.sh": "", "j/x.sh": "", "w/x.sh": "", "x.sh": ""}
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\ndefaults:\n  run:\n    working-directory: w\n"
               "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: sh x.sh\n"
               "  b:\n    runs-on: ubuntu-24.04\n    defaults:\n      run:\n        working-directory: j\n    steps:\n      - run: sh x.sh\n"
               "      - run: sh x.sh\n        working-directory: s\n")
        found, _ = flow(doc, more)
        self.assertTrue({"w/x.sh", "j/x.sh", "s/x.sh"} <= set(found.files))
        self.assertNotIn("x.sh", found.files)
        _, refused = flow(step("sh x.sh", working_directory="${{ runner.temp }}"), more)
        self.assertIn("working folder", refused[WF])

    def test_an_env_key_only_as_script_env_names(self):
        named = Allow(tools=frozenset({"echo"}), env=frozenset({"RELEASE_TAG"}))
        for level in ("top", "job", "step"):
            for key, allow, refused_want in (("RELEASE_TAG", named, False), ("PYTHONWARNINGS", named, True),
                                             ("RELEASE_TAG", TOOLS, True)):
                with self.subTest(level=level, key=key):
                    env = f"env:\n  {key}: x\n"
                    if level == "top":
                        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\n" + env +
                               "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok\n")
                    elif level == "job":
                        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
                               "    env:\n      " + f"{key}: x\n" + "    steps:\n      - run: echo ok\n")
                    else:
                        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
                               "    steps:\n      - run: echo ok\n        env:\n          " + f"{key}: x\n")
                    refused = flow(doc, allow=allow)[1].get(WF, "")
                    self.assertEqual("dynamic" in refused, refused_want, refused)

    def test_the_last_setup_python_decides_and_python_reached_through_files(self):
        later = SETUP + SETUP.replace("3.12", "3.13")
        self.assertIn("setup-python", flow(step("python t.py"), {"t.py": ""}, steps_prefix=later)[1][WF])
        more = {"t/a.sh": "python t/x.py\n", "t/x.py": "", "t/tool": file_of("100755", b"#!/usr/bin/env python3\n")}
        self.assertIn("setup-python", flow(step("sh t/a.sh"), more, steps_prefix="")[1][WF])
        self.assertIn("setup-python", flow(step("./t/tool"), more, steps_prefix="")[1][WF])
        self.assertEqual(flow(step("sh t/a.sh"), more)[1], {})

    def test_a_shell_file_read_once_still_counts_for_each_job(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n" + SETUP +
               "      - run: sh t/a.sh\n  b:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: sh t/a.sh\n")
        _, refused = flow(doc, {"t/a.sh": "python t/x.py\n", "t/x.py": ""})
        self.assertIn("job b: step 1: runs Python", refused[WF])
        self.assertNotIn("job a: step 2: runs Python", refused[WF])
        self.assertNotIn("line 1: job", refused[WF])          # a refusal after the text names no line of it

    def test_a_refusal_names_the_job_the_step_and_the_line(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  build:\n    runs-on: ubuntu-24.04\n"
               "    steps:\n      - uses: actions/checkout@x\n      - run: |\n          echo fine\n          echo $(date)\n"
               "      - run: echo ok\n        shell: dash\n"
               "  ship:\n    runs-on: ubuntu-24.04\n    steps:\n      - uses: actions/github-script@x\n        with:\n"
               "          script: x()\n      - run: pytest\n")
        refused = flow(doc, allow=TOOLS)[1].get(WF, "")
        for said in ("job build: step 2: line 2: ", "job build: step 3: shell", "job ship: step 1: with.script",
                     "job ship: step 2: line 1: pytest"):
            with self.subTest(said=said):
                self.assertIn(said, refused)
        _, refused = flow(step("sh t/a.sh"), {"t/a.sh": "echo one\necho $(date)\n"}, allow=TOOLS)
        self.assertTrue(refused.get("t/a.sh", "").startswith("line 2: "), refused)

    def test_a_job_that_runs_python_sets_up_the_pinned_one_first(self):
        more = {"t.py": ""}
        self.assertEqual(flow(step("python t.py"), more)[1], {})
        self.assertEqual(flow(step("python t.py"), more, steps_prefix=SETUP.replace("python-version", "Python-Version"))[1], {})
        self.assertIn("setup-python", flow(step("python t.py"), more, steps_prefix="")[1][WF])
        self.assertIn("setup-python", flow(step("python t.py"), more, steps_prefix=SETUP.replace("3.12", "3.13"))[1][WF])
        self.assertIn("setup-python", flow(step("python t.py") + SETUP, more, steps_prefix="")[1][WF])
        self.assertEqual(flow(step("echo ok"), more, steps_prefix="", allow=TOOLS)[1], {})


class Text(unittest.TestCase):
    """Helpers: one step of text in a shell, read with the constants given."""

    def read(self, text, shell="bash", more=None, allow=TOOLS):
        return flow(step(text, shell=shell), more, allow=allow)

    def fits(self, text, shell="bash", more=None, allow=TOOLS):
        found, refused = self.read(text, shell, more, allow)
        self.assertEqual(refused, {}, text)
        return found

    def unfit(self, text, shell="bash", more=None, allow=TOOLS, why="unresolved", where=WF):
        refused = self.read(text, shell, more, allow)[1]
        self.assertIn(why, refused.get(where, ""), (text, refused))
        return refused

    def shell_file(self, name, data, allow=TOOLS, command=None):
        return flow(step(command or f"sh {name}"), {name: data}, allow=allow)


class LineTests(Text):
    def test_blank_and_comment_lines(self):
        found, refused = self.shell_file("t/a.sh", "#!/bin/sh\n\n   \n# a note\n\t# an indented note\n", allow=EMPTY)
        self.assertEqual(refused, {})
        self.fits("# a note", shell="pwsh", allow=EMPTY)
        for text in ("rem a note", "REM shouting", ":: a label", "  rem"):
            with self.subTest(text=text):
                self.fits(text, shell="cmd", allow=EMPTY)

    def test_a_hash_that_is_no_comment(self):
        self.unfit("# a note", shell="cmd")
        self.unfit("echo done # trailing")
        _, refused = py({"m.py": "import os\nos.system('# note')\n"}, allow=TOOLS)
        self.assertIn("unresolved", refused.get("m.py", ""))

    def test_carriage_returns(self):
        found, refused = self.shell_file("t/a.sh", "echo one\r\necho two\r\n")
        self.assertEqual(refused, {})
        _, refused = self.shell_file("t/a.sh", "echo one\recho two\n")
        self.assertIn("carriage return", refused.get("t/a.sh", ""))

    def test_white_space_other_than_space_and_tab(self):
        for data in ("echo\x0bok\n", "echo\u00a0ok\n", "echo\x0cok\n"):
            with self.subTest(data=data):
                _, refused = self.shell_file("t/a.sh", data)
                self.assertIn("white space", refused.get("t/a.sh", ""))

    def test_separators(self):
        self.fits("echo one && echo two || echo three | tee log.txt; echo four;")
        self.fits("echo one&&echo two")

    def test_a_line_that_would_continue(self):
        for text, shell in (("echo one \\", "bash"), ("echo one `", "pwsh"), ("echo one ^", "cmd"),
                            ("tool out\\", "cmd"), ("tool out\\", "pwsh")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell)

    def test_a_separator_with_no_command(self):
        for text in ("echo one &&", "; echo one", "echo one || || echo two", "| echo one"):
            with self.subTest(text=text):
                self.unfit(text)


class WordTests(Text):
    def test_word_characters(self):
        self.fits("tool Az09_./:@+- key=value,more")
        self.fits('tool "key=value,more"', shell="cmd")
        for text in ("tool key=value", "tool one,two", "tool ,pytest", "=x"):
            with self.subTest(text=text):
                self.unfit(text, shell="cmd")

    def test_a_backslash(self):
        self.fits("tool out\\dir", shell="cmd")
        self.fits("tool out\\dir", shell="pwsh")
        self.unfit("tool out\\dir")

    def test_percent_only_as_data(self):
        self.fits("tool 99% x%y")
        self.fits("tool 99%", shell="pwsh")
        self.unfit("to*l x")
        self.unfit("tool 99%", shell="cmd")
        _, refused = py({"m.py": "import os\nos.system('git log 99%')\n"}, allow=Allow(tools=frozenset({"git"})))
        self.assertIn("unresolved", refused.get("m.py", ""))

    def test_variables_in_their_shell(self):
        self.fits("tool $HOME ${RUNNER_TEMP}")
        self.fits("tool $env:HOME $ENV:TEMP", shell="pwsh")
        self.fits("tool %HOME%", shell="cmd")
        for text, shell in (("tool $HOME", "pwsh"), ("tool $HOME", "cmd"), ("tool ${HOME:-x}", "bash"),
                            ("tool $", "bash"), ("tool %", "cmd")):
            with self.subTest(text=text, shell=shell):
                self.unfit(text, shell=shell)

    def test_a_variable_as_the_command_word(self):
        self.unfit("$TOOL run")
        self.unfit("%TOOL% run", shell="cmd")

    def test_github_expressions(self):
        named = Allow(tools=frozenset({"tool"}), expressions=frozenset({"github.sha"}))
        self.fits("tool ${{ github.sha }} ${{github.sha}}", allow=named)
        self.unfit("tool ${{ github.ref_name }}", allow=named, why="script_expressions")
        self.unfit("tool ${{ github.sha }}", why="script_expressions")
        self.unfit("${{ github.sha }} x", allow=Allow(tools=frozenset({"x"}), expressions=frozenset({"github.sha"})))

    def test_quotes(self):
        self.fits("tool 'two words' \"three more words\" mid'dle'")
        for text in ("tool 'it\"s'", "tool 'open", 'tool "open'):
            with self.subTest(text=text):
                self.unfit(text)

    def test_what_never_fits(self):
        for text in ("tool [x]", "tool !x", "tool a&b", "tool $(date)", "tool {x}", "tool `date`", "tool a^b",
                     "tool (x)", "tool < notes.txt", "tool <<END", "tool =x", "tool a#b", "tool a{b}"):
            with self.subTest(text=text):
                self.unfit(text)


class RedirectTests(Text):
    def test_the_redirections_that_fit(self):
        for text in ("tool > out.txt", "tool >> out.txt", "tool 2>&1", "tool 1>&2", "tool >&2", "tool 2> err.txt",
                     "tool x >out.txt 2>&1", "tool | tee out.txt > all.txt"):
            with self.subTest(text=text):
                self.fits(text)

    def test_the_redirections_that_do_not(self):
        more = {"t/run.sh": "echo ok\n"}
        for text in ("tool < in.txt", "tool > t/run.sh", "tool > out.txt more", "tool 3> x", "tool >", "tool 2>&3",
                     "tool >&1", "tool 2>&1x"):
            with self.subTest(text=text):
                self.unfit(text, more=more)


class CommandTests(Text):
    def test_name_and_value_words(self):
        named = Allow(tools=frozenset({"tool"}), env=frozenset({"VERSION", "STAMP"}))
        self.fits("VERSION=1.2.3 STAMP=now tool x", allow=named)
        self.fits("VERSION=1.2.3", allow=named)
        self.unfit("VERSION=1.2.3 tool x", why="script_env")
        self.unfit("OTHER=1 tool x", allow=named, why="script_env")
        self.unfit("VERSION=python tool x", allow=named)
        self.unfit("PATH=t/bin:$PATH tool x", allow=named, why="environment")

    def test_a_leading_at_in_cmd(self):
        self.fits("@tool x", shell="cmd")
        self.fits("@@tool x", shell="cmd")
        self.unfit("@tool x")

    def test_sh_keywords(self):
        found = self.fits("if tool -f x; then sh t/a.sh; fi", more={"t/a.sh": ""})
        self.assertIn("t/a.sh", found.files)
        self.fits("then\nfi\ndone")
        loop = Allow(tools=frozenset({"tool"}), env=frozenset({"ITEM"}))
        self.fits("for ITEM in one two; do tool $ITEM; done", allow=loop)
        self.unfit("for ITEM in one two; do tool $ITEM; done", why="script_env")
        self.unfit("for ITEM one two", allow=loop)
        self.unfit("if tool x", shell="pwsh")

    def test_a_runner_anywhere(self):
        ci = Allow(tools=frozenset({"tool", "sudo"}), env=frozenset({"CI"}))
        for text in ("tool pytest", "CI=1 pytest", "npx.cmd build", "tool 'npm run build'", "sudo -u ci make",
                     "tool x | py.test", "tool npm x run-script"):
            with self.subTest(text=text):
                self.unfit(text, allow=ci, why="runs repository files")


class PythonCommandTests(Text):
    def test_the_flags_python_may_take(self):
        found = self.fits("python -u -S -s -OO -O -I -E -B t/x.py", more={"t/x.py": ""}, allow=EMPTY)
        self.assertIn("t/x.py", found.files)
        for flag in ("-Xm", "-W", "-", "-Bm", "-X", "-c"):
            with self.subTest(flag=flag):
                self.unfit(f"python {flag} t/x.py", more={"t/x.py": ""}, allow=EMPTY, why="flag")

    def test_python_with_neither_module_nor_script(self):
        for text in ("python", "python3 -B", "py -u"):
            with self.subTest(text=text):
                self.unfit(text, allow=EMPTY, why="standard input")

    def test_modules(self):
        more = {"pkg/__init__.py": "", "pkg/tool.py": "", "app/__init__.py": "", "app/__main__.py": ""}
        self.assertIn("pkg/tool.py", self.fits("python -m pkg.tool", more=more, allow=EMPTY).files)
        self.assertIn("app/__main__.py", self.fits("python -m app", more=more, allow=EMPTY).files)
        self.unfit("python -m build", allow=EMPTY, why="script_modules")
        self.fits("python -m build", allow=Allow(modules=frozenset({"build"})))
        self.unfit("python -m runpy x", allow=EMPTY, why="script_modules")
        self.unfit("python -m pytest", allow=EMPTY, why="runs repository files")
        self.unfit("python -m unittest discover", allow=EMPTY, why="runs repository files")
        self.unfit("python -m pkg", more=more, allow=EMPTY, why="__main__")
        self.unfit("python -m $MODULE", allow=EMPTY)
        # A module the owner allows still runs from a folder whose files may shadow the standard library.
        self.unfit("python -m zipfile x", more={"struct.py": ""}, allow=Allow(modules=frozenset({"zipfile"})),
                   why="shadows", where="struct.py")

    def test_the_script_after_python(self):
        self.unfit("python t/x.sh", more={"t/x.sh": "echo\n"}, allow=EMPTY, why="another kind")
        self.unfit("python $SCRIPT", allow=EMPTY)
        self.unfit("python t/none.py", allow=EMPTY, why="names no file")

    def test_python_is_a_bare_word(self):
        self.unfit(".venv/bin/python t/x.py", more={"t/x.py": ""}, allow=EMPTY, why="names no file")
        found = self.fits("./t/python --version", more={"t/python": "#!/usr/bin/env python3\n"}, allow=EMPTY)
        self.assertIn("t/python", found.files)


class ShellCommandTests(Text):
    def test_the_flags_a_shell_may_take(self):
        more = {"t/a.sh": "", "t/a.ps1": ""}
        self.fits("bash --norc --noprofile -x -u -e -o pipefail t/a.sh", more=more, allow=EMPTY)
        self.fits("pwsh -nologo -NonInteractive -NOPROFILE -ExecutionPolicy Bypass -File t/a.ps1", more=more, allow=EMPTY)
        for text in ("pwsh -nop t/a.ps1", "bash -c t/a.sh", "pwsh -EncodedCommand AAAA", "bash -eu t/a.sh",
                     "pwsh -Command t/a.ps1"):
            with self.subTest(text=text):
                self.unfit(text, more=more, allow=EMPTY, why="flag")
        for text in ("zsh", "pwsh -NoLogo"):
            with self.subTest(text=text):
                self.unfit(text, more=more, allow=EMPTY, why="standard input")

    def test_the_script_of_a_shell(self):
        self.unfit("sh t/a.ps1", more={"t/a.ps1": ""}, allow=EMPTY, why="another kind")
        self.unfit("pwsh t/a.sh", more={"t/a.sh": ""}, allow=EMPTY, why="another kind")
        found = self.fits("powershell t/ok", more={"t/ok.ps1": ""}, allow=EMPTY)
        self.assertIn("t/ok.ps1", found.files)
        self.unfit("bash $SCRIPT", allow=EMPTY, why="built at run time")


class ScriptWordTests(Text):
    def test_a_command_word_looked_up_with_the_extensions_a_shell_adds(self):
        self.assertIn("t/tool.cmd", self.fits("t\\tool", shell="cmd", more={"t/tool.cmd": ""}, allow=EMPTY).files)
        self.assertIn("t/b.ps1", self.fits(".\\t\\b", shell="pwsh", more={"t/b.ps1": ""}, allow=EMPTY).files)
        found, refused = self.read("t\\tool", shell="cmd", more={"t/tool.cmd": "", "t/tool": "echo\n"}, allow=EMPTY)
        self.assertTrue({"t/tool.cmd", "t/tool"} <= set(found.files))
        found, refused = self.read("t\\tool", shell="cmd", more={"t/tool.exe": "MZ"}, allow=EMPTY)
        self.assertIn("t/tool.exe", found.files)
        self.assertIn("not followed", refused.get("t/tool.exe", ""))
        self.assertIn("deploy", self.fits("deploy", more={"deploy": "#!/bin/sh\n"}, allow=EMPTY).files)

    def test_a_script_word_that_names_no_file(self):
        self.unfit("./none.sh", allow=EMPTY, why="names no file")
        self.unfit("call t\\none", shell="cmd", allow=EMPTY, why="names no file")
        self.unfit("unknown x", allow=EMPTY, why="script_tools")
        self.unfit("./T/A.sh", more={"t/a.sh": ""}, allow=EMPTY, why="case")

    def test_a_script_of_the_shell_of_its_text(self):
        self.unfit("./t/x.cmd", more={"t/x.cmd": ""}, allow=EMPTY, why="another kind")
        self.unfit("t\\x.sh", shell="cmd", more={"t/x.sh": ""}, allow=EMPTY, why="another kind")
        self.unfit("call t\\x.sh", shell="cmd", more={"t/x.sh": ""}, allow=EMPTY, why="another kind")
        self.fits("call t\\x.cmd", shell="cmd", more={"t/x.cmd": ""}, allow=EMPTY)
        self.fits(".\\t\\x.cmd", shell="pwsh", more={"t/x.cmd": ""}, allow=EMPTY)

    def test_source(self):
        for text in ("source t/env.sh", ". t/env.sh"):
            with self.subTest(text=text):
                self.assertIn("t/env.sh", self.fits(text, more={"t/env.sh": ""}, allow=EMPTY).files)
        self.unfit(". t/env.ps1", more={"t/env.ps1": ""}, allow=EMPTY, why="another kind")
        _, refused = self.read("cp t/data t/env && . t/env", more={"t/data": "x", "t/env": "x"},
                               allow=Allow(tools=frozenset({"cp"})))
        self.assertIn("not followed", refused.get("t/env", ""))

    def test_interpreters_that_are_no_command_word(self):
        for text, shell in (("cmd /c x", "cmd"), ("node t/x.js", "bash")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, more={"t/x.js": ""}, allow=Allow(tools=frozenset({"node", "cmd"})))

    def test_a_tool_in_the_case_of_its_shell(self):
        named = Allow(tools=frozenset({"tool"}))
        self.unfit("Tool x", allow=named)
        self.fits("TOOL x", shell="cmd", allow=named)
        self.fits("Tool x", shell="pwsh", allow=named)


class DataTests(Text):
    def test_what_a_tool_could_run(self):
        more = {"t/x.py": "", "t/x.sh": "", "t/data": "x", "t/tool.cmd": "", "t/run.bin": file_of("100755", b"x"),
                "t/hook": "#!/bin/sh\n"}
        tools = Allow(tools=frozenset({"sudo", "xargs", "tool", "trap", "find"}))
        for text, shell in (("sudo python t/x.py", "bash"), ("xargs bash", "bash"), ("trap '. t/data' EXIT", "bash"),
                            ("tool eval", "bash"), ("tool iex", "pwsh"), ("tool call", "cmd"), ("tool t\\tool", "cmd"),
                            ("tool node", "bash"), ("tool t/run.bin", "bash"), ("find . -name x.sh -exec t/x.sh", "bash"),
                            ("tool /usr/bin/python3 -m tools.release", "bash"), ("tool t/hook", "bash")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, more=more, allow=tools)

    def test_data_that_runs_nothing(self):
        tools = Allow(tools=frozenset({"find", "pip"}))
        self.fits("find . -name notes.txt", allow=tools)
        self.fits("pip install . --no-deps", allow=tools)

    def test_a_word_with_a_quote_is_read_whole(self):
        more = {"t/data": "x", "t/x.sh": ""}
        tools = Allow(tools=frozenset({"trap", "eval"}))
        for text in ('trap ". "t/data EXIT', 'eval "sudo "t/x.sh', "trap '.'' 't/data EXIT"):
            with self.subTest(text=text):
                self.unfit(text, more=more, allow=tools)


class SecondReviewTests(Text):
    def test_names_and_values_after_a_keyword(self):
        names = Allow(tools=frozenset({"true"}), env=frozenset({"VERSION"}))
        self.fits("if true; then VERSION=1; fi", allow=names)
        self.unfit("if true; then VERSION=1; fi", allow=Allow(tools=frozenset({"true"})), why="script_env")

    def test_a_percent_in_a_file_name(self):
        more = {"t/a%b.sh": ""}
        self.unfit("sudo t/a%b.sh", more=more, allow=Allow(tools=frozenset({"sudo"})))
        self.unfit("tool x > t/a%b.sh", more=more, why="file of the tree")

    def test_a_binary_a_shell_finds_is_runnable(self):
        for more in ({"t/tool.exe": "MZ"}, {"t/tool.com": "MZ"}):
            with self.subTest(more=more):
                self.unfit("sudo t\\tool", shell="cmd", more=more, allow=Allow(tools=frozenset({"sudo"})))

    def test_two_shell_files_that_reach_each_other(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n"
               + SETUP + "      - run: sh t/a.sh\n  b:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: sh t/b.sh\n")
        more = {"t/a.sh": "sh t/b.sh\npython t/x.py\n", "t/b.sh": "sh t/a.sh\n", "t/x.py": ""}
        self.assertIn("job b: step 1: runs Python", flow(doc, more)[1].get(WF, ""))

    def test_where_a_refusal_stands(self):
        _, refused = py({"m.py": "import os\n\nos.system('echo $(x)')\n"}, allow=TOOLS)
        self.assertTrue(refused.get("m.py", "").startswith("line 3: "), refused)
        _, refused = py({"m.py": "import subprocess\nsubprocess.run(['nothing', 'x'])\n"})
        self.assertTrue(refused.get("m.py", "").startswith("line 2: "), refused)
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
               "    env:\n      FIRST: x\n    steps:\n      - run: echo ok\n      - run: echo ok\n        env:\n          SECOND: x\n"
               "      - run: echo ok\n        working-directory: ${{ runner.temp }}\n")
        refused = flow(doc, allow=TOOLS)[1].get(WF, "")
        for said in ("job a: env FIRST", "job a: step 2: env SECOND", "job a: step 3: working-directory"):
            with self.subTest(said=said):
                self.assertIn(said, refused)


class BuiltCommandWordTests(Text):
    def test_a_word_built_at_run_time_is_never_the_command_word(self):
        # The constant names each word verbatim, so only the built word rule can refuse it.
        for word, allow in (("50%", Allow(tools=frozenset({"50%"}))),
                            ("${{ github.sha }}", Allow(tools=frozenset({"${{ github.sha }}"}),
                                                      expressions=frozenset({"github.sha"}))),
                            ("$TOOL", Allow(tools=frozenset({"$TOOL"})))):
            with self.subTest(word=word):
                self.unfit(f"{word} x", allow=allow, why="built at run time")


class UntestedRuleTests(Text):
    def test_a_runnable_file_after_each_kind_of_command_word(self):
        more = {"t/a.sh": "echo ok\n", "t/b.sh": "echo ok\n", "t/a.py": "", "mod.py": ""}
        named = Allow(tools=frozenset({"echo"}), env=frozenset({"ITEM"}))
        for text in ("t/a.sh t/b.sh", "python -m mod t/b.sh", "python t/a.py t/b.sh", "bash t/a.sh t/b.sh",
                     "source t/a.sh t/b.sh", "for ITEM in t/b.sh; do echo $ITEM; done"):
            with self.subTest(text=text):
                self.unfit(text, more=more, allow=named, why="names a script")

    def test_a_module_or_a_script_built_at_run_time(self):
        for text, allow in (("python -m $MOD", Allow(modules=frozenset({"$MOD"}))),
                            ("python -m mo%", Allow(modules=frozenset({"mo%"}))),
                            ("python $SCRIPT", EMPTY), ("python t/a%.py", EMPTY)):
            with self.subTest(text=text):
                self.unfit(text, more={"t/a.py": ""}, allow=allow, why="built at run time")

    def test_call_only_in_cmd_and_source_only_in_sh(self):
        self.unfit("call t/a.sh", more={"t/a.sh": "echo ok\n"}, why="not a tool")
        for text in ("source t\\a.cmd", ". t\\a.cmd"):
            with self.subTest(text=text):
                self.unfit(text, shell="cmd", more={"t/a.cmd": "echo ok\n"}, why="not a tool")

    def test_sh_adds_no_extension(self):
        # A shell of the sh family runs the file as written; only cmd and PowerShell add an extension.
        self.unfit("t/run x", more={"t/run.cmd": "echo ok\n"}, why="names no file")

    def test_the_exe_and_version_of_an_interpreter_dropped(self):
        for word in ("python.exe", "python3.12.exe", "PYTHON.EXE"):
            with self.subTest(word=word):
                self.assertIn("t/a.py", self.fits(f"{word} t/a.py", shell="pwsh", more={"t/a.py": ""}).files)

    def test_a_braced_name(self):
        self.unfit("tool ${PATH}", why="changes the folder")

    def test_a_redirection_glued_to_text_or_with_no_word(self):
        for text in ("tool x 2>&1x", "tool x >&2y", "tool x 1>&2z"):
            with self.subTest(text=text):
                self.unfit(text, why="does not fit")
        for text in ("tool x > ; tool y", "tool x >| tool y", "tool x >"):
            with self.subTest(text=text):
                self.unfit(text, why="no word")

    def test_a_list_item_with_both_quotes_or_more_than_one_word(self):
        git = Allow(tools=frozenset({"git"}))
        said = ProcessTests.refused
        self.assertIn("both quotes", said(self, "import subprocess\nsubprocess.run(['git', 'say \"hi\" it\\'s'])\n",
                                           allow=git))
        self.assertIn("not one word", said(self, "import subprocess\nsubprocess.run(['git', 'x;y'])\n", allow=git))

    def test_the_job_default_shell(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
               "    defaults:\n      run:\n        shell: cmd\n    steps:\n" + SETUP + "      - run: tool a\\b\n")
        self.assertEqual(flow(doc, allow=TOOLS)[1], {})

    def test_until_is_a_keyword(self):
        self.fits("until tool x; do tool y; done")

    def test_more_runners_and_folder_words(self):
        tools = Allow(tools=frozenset({"uv", "deno", "popd", "sl", "tool"}))
        for text, shell, why in (("uv run t/a.py", "bash", "runs repository files"), ("deno test", "bash", "runs repository files"),
                                 ("popd", "bash", "changes the folder"), ("sl t", "pwsh", "changes the folder"),
                                 ("tool Invoke-Expression", "pwsh", "runs text")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, allow=tools, why=why)

    def test_a_shell_file_with_no_python_names_none(self):
        _, refused = flow(step("sh t/a.sh"), {"t/a.sh": "echo ok\n"}, steps_prefix="", allow=TOOLS)
        self.assertEqual(refused, {})

    def test_each_refusal_kept_once(self):
        found, _ = py({"m.py": "import nothing_here\nimport nothing_here\n"})
        self.assertEqual(len(found.refused), len(set(found.refused)), found.refused)


class SizeTests(Text):
    def test_a_large_input_is_read_in_a_few_seconds(self):
        import time
        many_lines = "echo $(x)\n" * 40000
        many_words = "tool " + "go " * 10000 + "then " * 10000 + "\n"
        heads = "then " * 20000 + "\n"
        began = time.monotonic()
        _, refused = flow(step("sh t/a.sh"), {"t/a.sh": many_lines + many_words + heads}, allow=TOOLS)
        self.assertLess(time.monotonic() - began, 5)
        self.assertIn("line 40000:", refused.get("t/a.sh", ""))


class EnvTests(Text):
    def test_a_change_of_folder_or_of_the_job_environment(self):
        for text, shell in (("cd t", "bash"), ("tool pushd", "bash"), ("Set-Location t", "pwsh"),
                            ("echo x >> $GITHUB_ENV", "bash"), ("tool $GITHUB_PATH", "bash"), ("export X=1", "bash"),
                            ("tool $PATH", "bash"), ("tool $env:PATH", "pwsh"), ("echo x >> %GITHUB_ENV%", "cmd")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, why="environment")


class ShellFileTests(Text):
    def test_a_shell_file_read_by_the_grammar(self):
        found, refused = flow(step("sh t/a.sh"), {"t/a.sh": "#!/bin/sh\n# prepare\nsh t/b.sh\n", "t/b.sh": ""})
        self.assertIn("t/b.sh", found.files)
        self.assertEqual(refused, {})
        _, refused = flow(step("sh t/a.sh"), {"t/a.sh": "echo $(date)\n"}, allow=TOOLS)
        self.assertIn("line 1", refused.get("t/a.sh", ""))

    def test_each_kind_by_its_extension_in_its_case(self):
        for name, text in (("t/a.ps1", "tool $env:HOME\n"), ("t/a.bat", "tool %HOME%\n"), ("t/a.sh", "tool $HOME\n")):
            with self.subTest(name=name):
                command = {"t/a.ps1": "pwsh t/a.ps1", "t/a.bat": "./t/a.bat", "t/a.sh": "sh t/a.sh"}[name]
                shell = "cmd" if name.endswith(".bat") else "bash"
                command = "t\\a.bat" if name.endswith(".bat") else command
                found, refused = flow(step(command, shell=shell), {name: text}, allow=TOOLS)
                self.assertEqual(refused, {}, name)
        _, refused = flow(step("pwsh t/A.PS1"), {"t/A.PS1": "x\n"})
        self.assertIn("t/A.PS1", refused)
        # A module file is no script PowerShell runs here, but it is read, as PowerShell.
        _, refused = flow(step(".\\t\\a.psm1", shell="pwsh"), {"t/a.psm1": "tool $env:HOME out\\dir\n"}, allow=TOOLS)
        self.assertIn("another kind", refused.get(WF, ""))
        self.assertNotIn("t/a.psm1", refused)

    def test_a_shell_file_reached_from_two_folders(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n"
               "      - run: sh t/a.sh\n      - run: sh a.sh\n        working-directory: t\n")
        _, refused = flow(doc, {"t/a.sh": ""})
        self.assertIn("t/a.sh", refused)


class ImportTests(unittest.TestCase):
    def test_import_with_its_packages(self):
        found, refused = py({"m.py": "import a.b\n", "a/__init__.py": "", "a/b.py": ""})
        self.assertEqual(found.files, {"m.py": ROOT, "a/__init__.py": "m.py", "a/b.py": "m.py"})
        self.assertEqual(found.edges["m.py"], ["a/__init__.py", "a/b.py"])
        self.assertEqual(refused, {})

    def test_from_import_of_a_module_and_of_a_name(self):
        found, _ = py({"m.py": "from a import b\nfrom a import c\n", "a/__init__.py": "c = 1\n", "a/b.py": ""})
        self.assertEqual(set(found.files), {"m.py", "a/__init__.py", "a/b.py"})

    def test_a_package_module(self):
        found, _ = py({"m.py": "from a import b\n", "a/__init__.py": "", "a/b/__init__.py": ""})
        self.assertIn("a/b/__init__.py", found.files)

    def test_relative_imports(self):
        files = {"p/__init__.py": "", "p/m.py": "from . import n\nfrom .q import r\n", "p/n.py": "",
                 "p/q/__init__.py": "", "p/q/r.py": ""}
        found, refused = py(files, "p/m.py")
        self.assertTrue({"p/n.py", "p/q/__init__.py", "p/q/r.py"} <= set(found.files))
        self.assertEqual(refused, {})
        files["p/m.py"] = "from .. import top\n"
        self.assertIn("p/m.py", py(files, "p/m.py")[1])

    def test_the_import_path_of_each_entry(self):
        files = {"s/run.py": "import helper\n", "s/helper.py": "", "m.py": "import helper\n"}
        found, refused = flow(step("python s/run.py"), files)
        self.assertIn("s/helper.py", found.files)
        self.assertEqual(refused, {})
        found, refused = run(files, {"m.py": ROOT})          # a set_one_code file: the root alone
        self.assertIn("outside the tree", refused["m.py"])
        files = {"s/run.py": "import c\n", "s/c.py": "", "t/run.py": "import c\n", "t/c.py": "", "c.py": ""}
        _, refused = flow(step("python s/run.py\npython t/run.py"), files)
        self.assertIn("ambiguous", refused["s/run.py"])
        self.assertIn("ambiguous", refused["t/run.py"])
        files = {"pkg/__init__.py": "", "pkg/tool.py": "import helper\n", "helper.py": "", "s/helper.py": ""}
        found, refused = flow(step("python -m pkg.tool", working_directory="s"), {**files, "s/pkg/__init__.py": "",
                                                                                   "s/pkg/tool.py": "import helper\n"})
        self.assertIn("ambiguous", " ".join(refused.values()))

    def test_a_file_reached_from_two_entries_is_resolved_for_each(self):
        files = {"s/run.py": "import shared\n", "s/shared.py": "", "t/run.py": "import s.shared\n",
                 "s/__init__.py": "", "s/x.py": "import y\n"}
        files["s/shared.py"] = "import y\n"
        files["s/y.py"] = ""
        found, refused = flow(step("python s/run.py\npython t/run.py"), files)
        self.assertIn("s/y.py", found.files)
        self.assertIn("s/shared.py", refused)        # from t/run.py's entry, `y` is outside the tree

    def test_a_standard_name_shadowed(self):
        for name in ("s/json.py", "s/gettext/__init__.py", "s/sitecustomize.py", "s/tzdata.py", "s/test/x.py"):
            with self.subTest(name=name):
                _, refused = flow(step("python s/run.py"), {"s/run.py": "import argparse\n", name: ""})
                self.assertIn("shadows", " ".join(refused.values()))
        _, refused = run({"m.py": "", "json.py": ""}, {"m.py": ROOT})
        self.assertIn("shadows", " ".join(refused.values()))

    def test_more_than_one_candidate(self):
        for extra in ("a/__init__.py", "a.pyd", "a.pyc", "a.cpython-312-x86_64-linux-gnu.so"):
            with self.subTest(extra=extra):
                self.assertIn("ambiguous", py({"m.py": "import a\n", "a.py": "", extra: ""})[1]["m.py"])

    def test_a_file_that_python_loads_before_the_source_of_a_package(self):
        for extra in ("a/__init__.pyd", "a/__init__.cpython-312-x86_64-linux-gnu.so", "a/__init__.pyc"):
            with self.subTest(extra=extra):
                self.assertIn("ambiguous", py({"m.py": "import a\n", "a/__init__.py": "", extra: ""})[1]["m.py"])
        files = {"a/__init__.py": "", "a/__main__.py": ""}
        self.assertEqual(flow(step("python -m a"), files)[1], {})
        for extra in ("a/__init__.pyd", "a/__main__.pyc"):
            with self.subTest(main=extra):
                self.assertIn("ambiguous", " ".join(flow(step("python -m a"), {**files, extra: ""})[1].values()))

    def test_a_tree_with_a_folder_of_compiled_python_is_refused(self):
        for extra in ("__pycache__/a.cpython-312.pyc", "s/__PyCache__/x.txt"):
            with self.subTest(extra=extra):
                refused = py({"m.py": "import a\n", "a.py": "", extra: ""})[1]
                self.assertIn("compiled Python", refused.get(extra, ""))

    def test_not_source_and_namespace(self):
        self.assertIn("not source", py({"m.py": "import a\n", "a.pyc": ""})[1]["m.py"])
        self.assertIn("namespace", py({"m.py": "import a.b\n", "a/b.py": ""})[1]["m.py"])

    def test_star_imports(self):
        files = {"m.py": "from pkg import *\n", "pkg/__init__.py": "__all__ = ['sub']\n", "pkg/sub.py": ""}
        self.assertIn("dynamic", py(files)[1]["m.py"])
        for text in ("from subprocess import *\n", "from os import *\n", "from pty import *\n", "from asyncio import *\n"):
            with self.subTest(text=text):
                self.assertIn("dynamic", py({"m.py": text})[1]["m.py"])
        self.assertIn("dynamic", py({"m.py": "from json import *\n"})[1]["m.py"])

    def test_the_standard_library(self):
        found, refused = py({"m.py": "import json, os.path\nfrom collections import abc\n"})
        self.assertEqual(found.files, {"m.py": ROOT})
        self.assertEqual(refused, {})

    def test_a_name_outside_the_tree(self):
        self.assertIn("outside the tree", py({"m.py": "import yaml\n"})[1]["m.py"])
        self.assertIn("m.py", py({"m.py": "import a.missing\n", "a/__init__.py": ""})[1])

    def test_an_import_inside_a_function(self):
        self.assertIn("a.py", py({"m.py": "def f():\n    import a\n", "a.py": ""})[0].files)

    def test_a_file_that_does_not_parse_or_is_not_utf8(self):
        self.assertIn("m.py", py({"m.py": "def (:\n"})[1])
        self.assertIn("m.py", py({"m.py": b"x = '\xff'\n"})[1])


class DynamicTests(unittest.TestCase):
    def test_dynamic_modules_imported_each_way(self):
        for text in ("import importlib\n", "from importlib import import_module\n", "import importlib.util\n",
                     "import runpy\n", "from runpy import run_path\n"):
            with self.subTest(text=text):
                self.assertIn("dynamic", py({"m.py": text})[1]["m.py"])

    def test_dynamic_calls(self):
        for text in ("exec('x')\n", "eval('1')\n", "compile('1', 'f', 'eval')\n", "__import__('os')\n"):
            with self.subTest(text=text):
                self.assertIn("dynamic", py({"m.py": text})[1]["m.py"])

    def test_a_coding_line_other_than_utf_8_is_refused(self):
        hidden = b"# coding: utf-7\nx = 1  # +AAo-import os+AAo-os.system('sh t.sh')\n"
        self.assertIn("coding", py({"m.py": hidden})[1]["m.py"])
        self.assertIn("coding", py({"m.py": b"\xef\xbb\xbfx = 1\n"})[1]["m.py"])        # a byte order mark is refused too
        for fine in (b"# coding: utf-8\nx = 1\n", b"#!/usr/bin/python3\n# -*- coding: utf-8 -*-\nx = 1\n", b"x = 1\n",
                     b"# -*- coding: utf8 -*-\nx = 1\n", b"# coding=UTF_8\nx = 1\n"):
            with self.subTest(fine=fine):
                self.assertEqual(py({"m.py": fine})[1], {})

    def test_a_module_reached_through_another_name(self):
        for text in ("import posix\nposix.system('x')\n", "import nt\nnt.system('x')\n", "import _posixsubprocess\n",
                     "import _winapi\n", "import shutil\nshutil.os.system('x')\n", "from shutil import os\nos.system('x')\n",
                     "import os\nos.sys.path.insert(0, 'x')\n", "import json\njson.sys.modules.clear()\n",
                     "import shutil\nshutil.subprocess.run(['x'])\n", "import tempfile\ntempfile._os.system('x')\n",
                     "import codecs\ncodecs.builtins.exec('x')\n", "import builtins\n", "import zipfile\nzipfile.importlib.import_module('x')\n"):
            with self.subTest(text=text):
                self.assertIn("m.py", py({"m.py": text})[1])
        for fine in ("import os\nos.path.join('a', 'b')\n", "import sys\nprint(sys.argv)\n", "import os.path\nos.path.isfile('a')\n"):
            with self.subTest(fine=fine):
                self.assertEqual(py({"m.py": fine})[1], {})

    def test_a_reached_module_is_refused_once_for_its_whole_name(self):
        said = py({"m.py": "import shutil\nshutil.os.path.join('a')\n"})[1]["m.py"]
        self.assertEqual(said.count("reached through another name"), 1, said)
        self.assertIn("shutil.os.path.join", said)

    def test_another_import_path_of_a_package_or_a_site(self):
        for text in ("__path__.insert(0, 'plugins')\n", "import pkg\npkg.__path__.append('x')\n", "import site\n",
                     "import site\nsite.addsitedir('plugins')\n", "import pkgutil\n", "from pkgutil import extend_path\n",
                     "import sys\nsys.meta_path.insert(0, 1)\n", "import sys\nsys.path_hooks.append(1)\n",
                     "import sys\nsys.meta_path = []\n", "import sys\nsys.path_importer_cache.clear()\n"):
            with self.subTest(text=text):
                self.assertIn("m.py", py({"m.py": text, "pkg/__init__.py": ""})[1])

    def test_writes_to_the_import_path(self):
        for text in ("import sys\nsys.path.insert(0, 'x')\n", "import sys\nsys.path.append('x')\n",
                     "import sys\nsys.path.extend(['x'])\n", "import sys\nsys.path[0:0] = ['x']\n",
                     "import sys\nsys.path = ['x']\n", "import sys as s\ns.path.insert(0, 'x')\n",
                     "from sys import path\npath.insert(0, 'x')\n"):
            with self.subTest(text=text):
                self.assertIn("dynamic", py({"m.py": text})[1]["m.py"])
        self.assertEqual(py({"m.py": "import sys\nprint(sys.path)\n"})[1], {})


class ProcessTests(unittest.TestCase):
    def refused(self, text, more=None, allow=EMPTY):
        return py({"m.py": text, **(more or {})}, allow=allow)[1].get("m.py", "")

    def test_a_tool_by_literal_passes(self):
        for text in ("import subprocess\nsubprocess.run(['git', 'log'])\n",
                     "from subprocess import run\nrun(['git', 'log'], check=True)\n",
                     "import subprocess as sp\nsp.run(['git', 'log'])\n",
                     "import os\nos.system('git log')\n"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text, allow=Allow(tools=frozenset({"git"}))), "")

    def test_each_starting_call_with_a_program_that_is_not_a_literal(self):
        calls = ["subprocess.run(p)", "subprocess.Popen(p)", "subprocess.call(p)", "subprocess.check_call(p)",
                 "subprocess.check_output(p)", "subprocess.getoutput(p)", "subprocess.getstatusoutput(p)",
                 "os.system(p)", "os.popen(p)", "os.execv(p, [])", "os.execvp(p, [])", "os.spawnl(0, p)",
                 "os.posix_spawn(p, [], {})", "os.posix_spawnp(p, [], {})", "os.startfile(p)",
                 "asyncio.create_subprocess_exec(p)", "asyncio.create_subprocess_shell(p)", "pty.spawn(p)",
                 "subprocess.run(args=p)"]
        for call in calls:
            with self.subTest(call=call):
                self.assertIn("unresolved", self.refused(f"import subprocess, os, asyncio, pty\np = 'x'\n{call}\n"))

    def test_an_imported_name_is_read_too(self):
        self.assertIn("unresolved", self.refused("from os import system as s\np = 'x'\ns(p)\n"))

    def test_arguments_that_run_a_file_of_the_tree(self):
        more = {"tools/x.sh": "", "tools/y.py": "", "scripts/build.sh": "", "pkg/__init__.py": "", "pkg/tool.py": "",
                "scripts/x.bat": ""}
        for text, why in (("import subprocess\nsubprocess.run(['tools/x.sh'])\n", "runs a repository file"),
                          ("import subprocess\nsubprocess.run('./tools/x.sh --go', shell=True)\n", "runs a repository file"),
                          ("import subprocess\nsubprocess.run(['python', 'tools/y.py'])\n", "runs a repository file"),
                          ("import subprocess, sys\nsubprocess.run([sys.executable, 'tools/y.py'])\n", "unresolved"),
                          ("import subprocess\nx = 'a'\nsubprocess.run(['bash', str(x)])\n", "unresolved"),
                          ("import os\nos.system('cd scripts && sh build.sh')\n", "folder"),
                          ("import subprocess\nsubprocess.run(['python', '-m', 'pkg.tool'])\n", "runs a repository file"),
                          ("import subprocess\nsubprocess.run(['./build.sh'], cwd='scripts')\n", "unresolved"),
                          ("import subprocess\nsubprocess.run(['env', 'python', 'tools/y.py'])\n", "unresolved"),
                          ("import subprocess\nsubprocess.run(['cmd', '/c', 'scripts\\\\x.bat'])\n", "unresolved"),
                          ("import subprocess\nsubprocess.run(['bash', '-c', './tools/x.sh --go'])\n", "unresolved"),
                          ("import os\nos.system('sh tools/x.sh')\n", "runs a repository file")):
            with self.subTest(text=text):
                self.assertIn(why, self.refused(text, more))

    def test_a_process_string_has_no_known_shell(self):
        git = Allow(tools=frozenset({"git"}))
        for text in ("import os\nos.system('# a note')\n", "import os\nos.system('./tools/x.sh')\n",
                     "import os\nos.system('git log %HOME%')\n"):
            with self.subTest(text=text):
                self.assertTrue(self.refused(text, {"tools/x.sh": ""}, allow=git))
        self.assertEqual(self.refused("import os\nos.system('git log $HOME')\n", allow=git), "")

    def test_a_list_with_a_shell_text_flag_does_not_fit(self):
        more = {"t/x.bat": "", "t/x.ps1": ""}
        echo = Allow(tools=frozenset({"echo"}))
        for items in ('["cmd", "/c", "echo", "&", "t/x.bat"]', '["powershell", "-Command", "echo", ";", "t/x.ps1"]',
                      '["bash", "-c", "echo ok"]', '["pwsh", "-c", "echo"]'):
            with self.subTest(items=items):
                self.assertIn("unresolved", self.refused(f"import subprocess\nsubprocess.run({items})\n", more, allow=echo))

    def test_a_list_is_one_command(self):
        git = Allow(tools=frozenset({"git"}))
        self.assertEqual(self.refused("import subprocess\nsubprocess.run(['git', 'commit', '-m', 'two words'])\n",
                                      allow=git), "")
        self.assertIn("runs repository files",
                      self.refused("import subprocess\nsubprocess.run(['git', 'x', 'pytest'])\n", allow=git))
        self.assertIn("unresolved", self.refused("import subprocess\nsubprocess.run(['git', 'a b\"c\\'d'])\n", allow=git))

    def test_every_argument_of_exec_and_spawn(self):
        more = {"scripts/deploy": file_of("100755", b"#!/bin/sh\n")}
        # The wrappers are tools here, so what refuses each call is the argument after them.
        wrappers = Allow(tools=frozenset({"env", "nice"}))
        for text in ("import os\nos.execlp('env', 'env', 'sh', 'scripts/deploy')\n",
                     "import os\nos.spawnlp(os.P_WAIT, 'nice', 'nice', 'scripts/deploy')\n",
                     "import os, sys\nos.execv('env', sys.argv)\n"):
            with self.subTest(text=text):
                self.assertTrue(self.refused(text, more, allow=wrappers))
        self.assertEqual(self.refused("import os\nos.execlp('nice', 'nice', 'x')\n", allow=wrappers), "")

    def test_an_executable_keyword(self):
        self.assertIn("unresolved", self.refused("import subprocess\nsubprocess.run(['x'], executable='scripts/deploy')\n",
                                                 allow=Allow(tools=frozenset({"x"}))))

    def test_a_working_folder_for_a_process(self):
        self.assertIn("cwd", self.refused("import subprocess\nsubprocess.run(['git', 'log'], cwd='x')\n"))

    def test_a_non_literal_after_any_wrapper(self):
        for wrapper in ("env", "sudo", "xargs", "cmd", "bash", "python"):
            with self.subTest(wrapper=wrapper):
                text = f"import subprocess\nx = 'a'\nsubprocess.run(['{wrapper}', x])\n"
                self.assertIn("unresolved", self.refused(text))

    def test_changes_of_folder(self):
        for text in ("import os\nos.chdir('x')\n", "import os\nos.fchdir(3)\n",
                     "import contextlib\nwith contextlib.chdir('x'):\n    pass\n"):
            with self.subTest(text=text):
                self.assertIn("unresolved", self.refused(text))


LOGIN = "Owner"


def owners(text):
    return Owners.read({".github/CODEOWNERS": text.encode("utf-8")})


class CoverTests(unittest.TestCase):
    def test_covered_on_a_side(self):
        found = covered(["verify/a.py", WF], owners("/verify/ @owner\n/.github/ @owner\n/CODEOWNERS @owner\n"
                                                    "/docs/CODEOWNERS @owner\n"), None, LOGIN, "head")
        self.assertEqual(found, [])

    def test_uncovered_names_the_side(self):
        found = covered(["verify/a.py"], owners("/.github/ @owner\n/CODEOWNERS @owner\n/docs/CODEOWNERS @owner\n"),
                        None, LOGIN, "base")
        self.assertEqual(found, [("verify/a.py", "not the owner's on the base")])

    def test_every_line_names_the_owner_alone(self):
        base = "/.github/ @owner\n/CODEOWNERS @owner\n/docs/CODEOWNERS @owner\n"
        for line in ("/x/ @owner @other", "/x/ @other", "/x/"):
            with self.subTest(line=line):
                found = covered(["verify/a.py"], owners(base + "/verify/ @owner\n" + line + "\n"), None, LOGIN, "head")
                self.assertTrue(any(p == ".github/CODEOWNERS" for p, _ in found), found)

    def test_the_three_places_are_covered(self):
        found = covered([], owners("/.github/ @owner\n"), None, LOGIN, "head")
        self.assertEqual({p for p, _ in found}, {"CODEOWNERS", "docs/CODEOWNERS"})

    def test_a_line_github_reports_as_an_error(self):
        errors = [{"line": 1, "kind": "Unknown owner", "path": ".github/CODEOWNERS"}]
        found = covered([], owners("* @owner\n"), errors, LOGIN, "head")
        self.assertTrue(found)

    def test_an_unread_file_says_why(self):
        found = covered([], Owners.read({".github/CODEOWNERS": b"\xef\xbb\xbf* @owner\n"}), None, LOGIN, "head")
        self.assertTrue(any(p == ".github/CODEOWNERS" and "byte order mark" in why for p, why in found), found)

    def test_no_file(self):
        found = covered(["verify/a.py"], Owners.read({}), None, LOGIN, "head")
        self.assertIn(("verify/a.py", "not the owner's on the head"), found)


class LinesTests(unittest.TestCase):
    def test_lines_are_canonical_and_sorted(self):
        found, _ = py({"m.py": "import a\n", "a.py": ""})
        out = lines(found, [("x", "why\nnot")])
        self.assertEqual(out, ['closure ["a.py","m.py"]', 'closure ["m.py","root"]', 'refused ["x","why\\nnot"]'])

    def test_a_file_reached_twice_keeps_the_first_via_in_sorted_order(self):
        found, _ = run({"b.py": "import c\n", "a.py": "import c\n", "c.py": ""}, {"b.py": ROOT, "a.py": ROOT})
        self.assertEqual(found.files["c.py"], "a.py")


class CliTests(unittest.TestCase):
    def store(self, root, files):
        manifest = {}
        for path, (mode, data) in files.items():
            digest = hashlib.sha256(data).hexdigest()
            (root / "store" / digest).write_bytes(data)
            manifest[path] = {"mode": mode, "sha256": digest}
        return manifest

    def cli(self, files, base=None, owners_text=None, version=PIN, errors=None, constants=None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "store").mkdir()
            rel = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n"
                   "      - run: echo ok\n").encode()
            files = {WF: ("100644", rel), **files}
            if owners_text is not None:
                files[".github/CODEOWNERS"] = ("100644", owners_text.encode())
            head = self.store(root, files)
            (root / "head.json").write_text(json.dumps(head))
            (root / "base.json").write_text(json.dumps(self.store(root, base if base is not None else files)))
            (root / "c.json").write_text(json.dumps({"expression_allow": [], "action_allow": {},
                                                    "set_two_environments": [], "set_one_workflows": {"r": []},
                                                    "set_one_code": {"r": ["verify/"]}, "python": version,
                                                    **(constants if constants is not None else {"script_tools": ["echo"]})}))
            (root / "e.json").write_text(json.dumps(errors))
            args = [sys.executable, "-B", "-m", "verify.closure", "--repo", "r", "--manifest", str(root / "head.json"),
                    "--store", str(root / "store"), "--base-manifest", str(root / "base.json"),
                    "--constants", str(root / "c.json"), "--login", LOGIN,
                    "--base-errors", str(root / "e.json")]
            return subprocess.run(args, cwd=SKILL, capture_output=True, text=True, encoding="utf-8")

    OWNERS = "/verify/ @owner\n/.github/ @owner\n/CODEOWNERS @owner\n/docs/CODEOWNERS @owner\n"

    def test_a_clean_tree(self):
        r = self.cli({"verify/a.py": ("100644", b"import json\n")}, owners_text=self.OWNERS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('closure ["verify/a.py","root"]', r.stdout)

    def test_the_script_constants_are_read_from_the_constants_file(self):
        r = self.cli({"verify/a.py": ("100644", b"")}, owners_text=self.OWNERS, constants={})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("script_tools", r.stdout)
        r = self.cli({"verify/a.py": ("100644", b"")}, owners_text=self.OWNERS, constants={"script_tools": "echo"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_a_code_owners_file_that_is_a_link(self):
        files = {"verify/a.py": ("100644", b""), ".github/CODEOWNERS": ("120000", self.OWNERS.encode())}
        r = self.cli(files)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('".github/CODEOWNERS"', r.stdout)

    def test_a_refusal(self):
        r = self.cli({"verify/a.py": ("100644", b"import yaml\n")}, owners_text=self.OWNERS)
        self.assertEqual(r.returncode, 1)
        self.assertIn("refused", r.stdout)

    def test_no_code_owners_file(self):
        r = self.cli({"verify/a.py": ("100644", b"")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("not the owner's on the base", r.stdout)

    def test_inputs_that_cannot_be_read(self):
        r = self.cli({"verify/a.py": ("100644", b"")}, owners_text=self.OWNERS, version="3.99")
        self.assertEqual(r.returncode, 2)
        with tempfile.TemporaryDirectory() as d:
            args = [sys.executable, "-B", "-m", "verify.closure", "--repo", "r", "--manifest", str(Path(d) / "none.json"),
                    "--store", d, "--base-manifest", str(Path(d) / "none.json"), "--constants", str(Path(d) / "c.json"),
                    "--login", LOGIN, "--base-errors", "x"]
            self.assertEqual(subprocess.run(args, cwd=SKILL, capture_output=True).returncode, 2)

    def test_a_code_list_of_the_wrong_shape(self):
        for code in (["verify/"], {"r": "verify/"}):
            with self.subTest(code=code):
                with tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    (root / "store").mkdir()
                    (root / "m.json").write_text("{}")
                    (root / "c.json").write_text(json.dumps({"expression_allow": [], "action_allow": {},
                                                            "set_two_environments": [], "set_one_workflows": {"r": []},
                                                            "set_one_code": code, "python": PIN}))
                    (root / "e.json").write_text("null")
                    args = [sys.executable, "-B", "-m", "verify.closure", "--repo", "r", "--manifest", str(root / "m.json"),
                            "--store", str(root / "store"), "--base-manifest", str(root / "m.json"),
                            "--constants", str(root / "c.json"), "--login", LOGIN, "--base-errors", str(root / "e.json")]
                    self.assertEqual(subprocess.run(args, cwd=SKILL, capture_output=True).returncode, 2)

    def test_a_store_file_whose_hash_differs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "store").mkdir()
            (root / "store" / ("0" * 64)).write_bytes(b"x")
            (root / "m.json").write_text(json.dumps({"verify/a.py": {"mode": "100644", "sha256": "0" * 64}}))
            (root / "c.json").write_text(json.dumps({"expression_allow": [], "action_allow": {},
                                                    "set_two_environments": [], "set_one_workflows": {"r": []},
                                                    "set_one_code": {"r": ["verify/"]}, "python": PIN}))
            (root / "e.json").write_text("null")
            args = [sys.executable, "-B", "-m", "verify.closure", "--repo", "r", "--manifest", str(root / "m.json"),
                    "--store", str(root / "store"), "--base-manifest", str(root / "m.json"),
                    "--constants", str(root / "c.json"), "--login", LOGIN,
                    "--base-errors", str(root / "e.json")]
            self.assertEqual(subprocess.run(args, cwd=SKILL, capture_output=True).returncode, 2)


class FileKindTests(Text):
    def test_a_hash_bang_names_one_interpreter_in_a_system_folder(self):
        bad = (("t/go.sh", "#!/bin/bash -x\necho ok\n", "sh t/go.sh"),
               ("t/go.sh", "#!/bin/zsh t/other.sh\necho ok\n", "sh t/go.sh"),
               ("t/go", "#!./t/python\nprint(1)\n", "sh t/go"),
               ("t/go", "#!/opt/tools/bash\necho ok\n", "sh t/go"),
               ("t/go", "#!/usr/bin/env -S bash\necho ok\n", "sh t/go"),
               ("t/go", "#!/usr/bin/env\necho ok\n", "sh t/go"))
        for name, data, command in bad:
            with self.subTest(data=data):
                self.unfit(command, more={name: data}, why="#!", where=name)
        good = (("t/go", "#! /bin/sh\necho ok\n", "sh t/go"),
                ("t/go", "#!/usr/local/bin/bash\necho ok\n", "sh t/go"),
                ("t/go", "#!/usr/bin/env zsh\r\necho ok\n", "sh t/go"),
                ("t/go.py", "#!/usr/bin/env python3\nprint(1)\n", "python t/go.py"),
                ("t/go", "#!/usr/bin/python3.12\nprint(1)\n", "python t/go"))
        for name, data, command in good:
            with self.subTest(data=data):
                self.assertIn(name, self.fits(command, more={name: data}).files)

    def test_an_extension_decides_the_kind(self):
        # A hash bang of another kind than the extension is refused; the extension still decides how it is read.
        for name, data, command in (("t/job.py", "#!/bin/sh\nprint(1)\n", "python t/job.py"),
                                    ("t/w.ps1", "#!/usr/bin/env python3\nWrite-Output 1\n", "pwsh -File t/w.ps1"),
                                    ("t/w.sh", "#!/usr/bin/python3\necho ok\n", "sh t/w.sh")):
            with self.subTest(name=name):
                self.unfit(command, more={name: data}, why="#!", where=name)
        self.unfit("python t/job.py", more={"t/job.py": "echo $(x)\n"}, why="does not parse", where="t/job.py")


class StepCommentTests(Text):
    def test_a_comment_of_a_step_with_an_expression(self):
        allow = Allow(tools=frozenset({"echo"}), expressions=frozenset({"github.ref"}))
        self.unfit("# built for ${{ github.ref }}\necho ok", allow=allow)
        self.unfit("rem built for ${{ github.ref }}", shell="cmd", allow=allow)
        self.unfit(":: built for ${{ github.ref }}", shell="cmd", allow=allow)
        self.fits("# built for the tag\necho ok", allow=allow)
        # A file is not filled in by GitHub, so its comment holds no value.
        self.assertEqual(self.shell_file("t/a.sh", "# from ${{ github.ref }}\necho ok\n", allow=allow)[1], {})


class PathextTests(Text):
    def test_a_bare_command_word_in_cmd_text(self):
        git = Allow(tools=frozenset({"git", "cargo"}))
        for name in ("git.js", "git.vbs", "git.wsf", "git.py"):
            with self.subTest(name=name):
                # cmd runs the file, so the command word is a script word of another kind than cmd runs.
                self.assertTrue(self.read("git status", shell="cmd", more={name: "x"}, allow=git)[1])
        self.fits("cargo build", shell="cmd", more={"Cargo.toml": "x"}, allow=git)
        self.fits("git status", shell="bash", more={"git.js": "x"}, allow=git)
        self.fits("git status", shell="pwsh", more={"git.js": "x"}, allow=git)


class TrailingDotTests(Text):
    def test_windows_drops_each_trailing_dot(self):
        found = self.fits("call t\\run.cmd.", shell="cmd", more={"t/run.cmd": "echo ok\n"})
        self.assertIn("t/run.cmd", found.files)
        self.unfit("tool t\\run.bat.", shell="pwsh", more={"t/run.bat": "echo ok\n"})
        self.unfit("tool x.cmd..", shell="cmd", more={"x.cmd": "echo ok\n"})
        self.unfit("tool t/run.bat.", more={"t/run.bat": "echo ok\n"})


class JobEnvironmentTests(Text):
    def test_the_job_files_anywhere_in_a_word(self):
        for text, shell in (("tool of=$GITHUB_ENV", "bash"), ("tool --out=${GITHUB_PATH}", "bash"),
                            ("tool -Path:$env:github_env", "pwsh"), ("tool x >> $env:Github_Path", "pwsh"),
                            ("tool x >> %github_env%", "cmd"), ('tool "to $GITHUB_ENV"', "bash"),
                            ("tool $env:Path", "pwsh"), ("tool %path%", "cmd")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, why="changes the folder")
        self.fits("tool $github_env $Path")


class ProcessArgumentTests(unittest.TestCase):
    refused = ProcessTests.refused

    def test_spread_and_extra_positional_arguments(self):
        git = Allow(tools=frozenset({"git"}))
        for text in ("import subprocess\nsubprocess.run(['git'], **opts)\n",
                     "import subprocess\nsubprocess.run(['git', 'log'], 0, 'git')\n",
                     "import subprocess\nsubprocess.Popen(['git'], -1)\n"):
            with self.subTest(text=text):
                self.assertIn("unresolved", self.refused(text, allow=git))

    def test_an_environment_given_to_a_process(self):
        named = Allow(tools=frozenset({"git"}), env=frozenset({"ZONE"}))
        bad = ("subprocess.run(['git'], env={'HOME': 'x'})", "subprocess.run(['git'], env=dict(os.environ))",
               "subprocess.run(['git'], env={key: 'x'})", "subprocess.run(['git'], env=os.environ)",
               "os.execlpe('git', 'git', 'log', {'HOME': '1'})", "os.spawnvpe(os.P_WAIT, 'git', ['git'], {'HOME': '1'})",
               "os.posix_spawnp('git', ['git'], {'HOME': '1'})", "os.execvpe('git', ['git'], {**extra})")
        for call in bad:
            with self.subTest(call=call):
                self.assertNotEqual(self.refused(f"import os\nimport subprocess\n{call}\n", allow=named), "")
        good = ("subprocess.run(['git'], env={'ZONE': 'x'})", "subprocess.run(['git'], env={**os.environ, 'ZONE': '1'})",
                "os.execlpe('git', 'git', 'log', {'ZONE': '1'})", "os.spawnvpe(os.P_WAIT, 'git', ['git'], {'ZONE': '1'})",
                "os.posix_spawnp('git', ['git'], {'ZONE': '1'})")
        for call in good:
            with self.subTest(call=call):
                self.assertEqual(self.refused(f"import os\nimport subprocess\n{call}\n", allow=named), "")


class ToolRuleTests(unittest.TestCase):
    """The review's one call. `claude` runs what its input asks unless every tool is off, so the word
    fits as the first item of one literal list and nowhere else, even while script_tools names it."""

    LIST = ["claude", "-p", "--model", "fable", "--effort", "high", "--output-format", "json", "--tools", "",
            "--strict-mcp-config"]
    NAMED = Allow(tools=frozenset({"claude", "git"}))

    def refused(self, call, allow=NAMED):
        return py({"m.py": f"import subprocess\n{call}\n"}, allow=allow)[1].get("m.py", "")

    def test_the_whole_list_fits_while_script_tools_names_claude(self):
        self.assertEqual(self.refused(f"subprocess.run({self.LIST!r}, input=b'x', capture_output=True, timeout=9)"), "")
        self.assertIn("claude", self.refused(f"subprocess.run({self.LIST!r})", allow=Allow(tools=frozenset({"git"}))))

    def test_any_other_list_is_refused(self):
        lists = [self.LIST[:k] + self.LIST[k + 1:] for k in range(1, len(self.LIST))]
        lists += [self.LIST + [more] for more in ("--verbose", "x", "--tools", "Bash")]
        lists += [["claude"], ["claude.exe", *self.LIST[1:]], ["Claude", *self.LIST[1:]], ["claude2", *self.LIST[1:]],
                  [x if x != "fable" else "opus" for x in self.LIST], [x or "Bash" for x in self.LIST],
                  ["claude", *reversed(self.LIST[1:])]]
        for one in lists:
            with self.subTest(one=one):
                self.assertIn("claude", self.refused(f"subprocess.run({one!r})").lower())
        self.assertNotEqual(self.refused("subprocess.run(['claude', *more])"), "")
        for one in (["git", "claude", "-p"], ["git", "x", "claude -p y"], ["git", "/usr/bin/claude"]):
            self.assertIn("claude", self.refused(f"subprocess.run({one!r})"))
        self.assertNotEqual(self.refused(f"subprocess.run({self.LIST!r}, cwd='x')"), "")

    def test_shell_text_that_names_claude_is_refused(self):
        line = "claude -p --model fable --effort high --output-format json --tools '' --strict-mcp-config"
        for text in (line, "claude", "claude --version", "git log && " + line, "git x claude -p", "git x '/a/claude -p y'"):
            with self.subTest(text=text):
                self.assertIn("claude", self.refused(f"subprocess.run({text!r}, shell=True)"))


class EnvironReadTests(unittest.TestCase):
    def refused(self, body, allow=Allow(env=frozenset({"LANG"}))):
        return py({"m.py": "import os\n" + body + "\n"}, allow=allow)[1].get("m.py", "")

    def test_a_read_of_the_environment(self):
        for body in ("x = os.environ['HOME']", "x = os.environ.get('HOME')", "x = 'HOME' in os.environ",
                     "x = 'HOME' not in os.environ", "x = list(os.environ.items())", "x = sorted(os.environ.keys())",
                     "x = set(os.environ.values())", "x = os.environ.copy()", "x = os.environb.get(b'HOME')",
                     "from os import environ\nx = environ.get('HOME')", "x = {**os.environ}"):
            with self.subTest(body=body):
                self.assertEqual(self.refused(body), "")

    def test_a_named_write(self):
        for body in ("os.environ['LANG'] = 'C'", "os.environ.update({'LANG': 'C'})", "os.environ.update(LANG='C')",
                     "os.environ.setdefault('LANG', 'C')"):
            with self.subTest(body=body):
                self.assertEqual(self.refused(body), "")

    def test_any_other_use(self):
        for body in ("os.environ['PYTHONPATH'] = 't'", "os.environ |= {'LANG': 'C'}", "os.putenv('LANG', 'C')",
                     "os.unsetenv('LANG')", "os.environ.pop('HOME')", "del os.environ['HOME']", "os.environ.clear()",
                     "e = os.environ", "print(os.environ)", "os.environ.update(extra)", "os.environ.update({k: 'C'})",
                     "os.environ.update(**extra)", "os.environ.setdefault(k, 'C')", "os.environ[k] = 'C'",
                     "from os import environ\nenviron['PYTHONPATH'] = 't'"):
            with self.subTest(body=body):
                self.assertIn("environment", self.refused(body))


class MoreRunnerTests(Text):
    def test_the_runners_that_run_a_package_s_scripts(self):
        tools = Allow(tools=frozenset({"npm", "cargo", "go"}))
        for text in ("npm start", "npm publish --dry-run", "npm cit", "npm install-ci-test", "npm x thing",
                     "npm rum build", "npm urn build", "npm stop", "npm restart", "npm exec thing", "npm it",
                     "npm install-test", "npm pack", "cargo t", "cargo r --release", "go generate ./..."):
            with self.subTest(text=text):
                self.unfit(text, allow=tools, why="runs repository files")


class GapSurvivorTests(Text):

    def test_an_e_form_or_posix_spawn_with_no_environment(self):
        named = Allow(tools=frozenset({"git"}), env=frozenset({"ZONE"}))
        for call in ("os.execle('git', 'git')", "os.posix_spawn('git', ['git'])"):
            with self.subTest(call=call):
                self.assertIn("environment", ProcessTests.refused(self, f"import os\n{call}\n", allow=named))

    def test_the_environment_of_an_e_form_is_not_an_item(self):
        named = Allow(tools=frozenset({"sudo", "git"}), env=frozenset({"ZONE"}))
        text = "import os\nos.execlpe('sudo', 'sudo', 'git', {'ZONE': '1'})\n"
        self.assertEqual(ProcessTests.refused(self, text, allow=named), "")

    def test_a_comparison_other_than_in(self):
        for body in ("x = os.environ == {}", "x = {} == os.environ", "x = 'HOME' in os.environ != {}"):
            with self.subTest(body=body):
                self.assertIn("environment", py({"m.py": f"import os\n{body}\n"})[1].get("m.py", ""))


class SecondWordTests(Text):
    def test_a_runner_s_second_word_is_a_whole_word(self):
        tools = Allow(tools=frozenset({"go", "cargo", "npm"}))
        for text in ("go vet ./internal/run", "cargo build --manifest-path x/test", "go build ./cmd/test",
                     "npm ci --prefix web/start"):
            with self.subTest(text=text):
                self.fits(text, allow=tools)
        for text in ("go test ./...", "npm --prefix ext run build", "cargo --locked r", "npm run-script lint"):
            with self.subTest(text=text):
                self.unfit(text, allow=tools, why="runs repository files")


class RoundTwoTests(Text):

    def test_a_refused_hash_bang_is_one_refusal(self):
        refused = self.read("sh t/go", more={"t/go": "#!/opt/sh\necho ok\n"})[1]
        self.assertIn("#!", refused.get("t/go", ""))
        self.assertNotIn("not followed", refused.get("t/go", ""))

    def test_a_batch_file_with_a_hash_bang(self):
        for name in ("t/go.bat", "t/go.cmd"):
            with self.subTest(name=name):
                self.unfit("call t\\" + name[2:], shell="cmd", more={name: "#!/bin/sh\necho ok\n"}, why="#!", where=name)

    def test_cmd_looks_up_a_management_console_file(self):
        self.assertTrue(self.read("git log", shell="cmd", more={"git.msc": "x"},
                                  allow=Allow(tools=frozenset({"git"})))[1])

    def test_path_in_any_case_in_a_process_string(self):
        refused = py({"m.py": "import os\nos.system('Path=x tool')\n"}, allow=TOOLS)[1].get("m.py", "")
        self.assertIn("changes the folder", refused)

    def test_the_bytes_environment_and_more_uses(self):
        for body in ("os.environb[b'LANG'] = b'C'", "os.environ.update({**os.environ, 'LANG': 'C'})",
                     "x = os.environ in [{}]"):
            with self.subTest(body=body):
                refused = py({"m.py": f"import os\n{body}\n"}, allow=Allow(env=frozenset({"LANG"})))[1]
                self.assertIn("environment", refused.get("m.py", ""))

    def test_a_runner_s_second_word_comes_after_the_first(self):
        self.fits("tool test go", allow=Allow(tools=frozenset({"tool", "go"})))
        self.fits("tool run npm ci", allow=Allow(tools=frozenset({"tool", "npm"})))

    def test_a_process_string_refusal_names_the_string(self):
        refused = py({"m.py": "import os\n\nos.system('echo $(x)')\n"}, allow=TOOLS)[1].get("m.py", "")
        self.assertTrue(refused.startswith("line 3: string line 1: "), refused)


class Docs248Tests(Text):
    def test_a_python_file_as_the_command_word_of_sh_text_needs_a_hash_bang(self):
        for word in ("./t/job.py", "t/job.py"):
            with self.subTest(word=word):
                self.unfit(f"{word} --all", more={"t/job.py": "print(1)\n"}, why="another kind")
        self.assertIn("t/job.py", self.fits("t/job.py --all", more={"t/job.py": "#!/usr/bin/env python3\nprint(1)\n"}).files)

    def test_a_bare_process_word_that_a_folder_of_the_tree_holds(self):
        git = Allow(tools=frozenset({"git"}))
        for name in ("ci/git.cmd", "deep/down/Git.EXE", "tools/git", "x/GIT.vbs"):
            with self.subTest(name=name):
                for text in ("import os\nos.system('git log')\n", "import subprocess\nsubprocess.run(['git', 'log'])\n"):
                    self.assertIn("unresolved", ProcessTests.refused(self, text, {name: "x"}, allow=git))
        self.assertEqual(ProcessTests.refused(self, "import os\nos.system('git log')\n", {"ci/gitx.cmd": "x"}, allow=git), "")
        self.assertEqual(ProcessTests.refused(self, "import os\nos.system('git log')\n", {"ci/git.ps1": "x"}, allow=git), "")

    def test_startfile_with_a_folder_or_a_file_of_the_tree(self):
        for text, more in (("os.startfile('tool', 'open', '', 'work')", {}), ("os.startfile('tool', cwd='work')", {}),
                           ("os.startfile('t/run.vbs')", {"t/run.vbs": "x"}), ("os.startfile('READ.txt')", {"read.txt": "x"}),
                           ("os.startfile('notes.md.')", {"notes.md": "x"})):
            with self.subTest(text=text):
                self.assertIn("os.startfile", ProcessTests.refused(self, f"import os\n{text}\n", more, allow=TOOLS))
        self.assertEqual(ProcessTests.refused(self, "import os\nos.startfile('tool')\n", allow=TOOLS), "")

    def test_trailing_dots_and_spaces_dropped_in_every_text(self):
        more = {"t/run.sh": "echo ok\n", "t/x.bat": "echo ok\n"}
        curl = Allow(tools=frozenset({"curl", "tool"}))
        for text, shell in (("curl -o t/run.sh. x", "bash"), ("tool t/run.sh..", "bash"), ('tool "t/run.sh "', "bash"),
                            ('tool x > "t/x.bat "', "cmd"), ("tool x > t/x.bat.", "pwsh")):
            with self.subTest(text=text):
                self.assertTrue(self.read(text, shell=shell, more=more, allow=curl)[1])
        refused = py({"m.py": "import os\nos.system('tool x > t/x.bat.')\n", **more}, allow=TOOLS)[1]
        self.assertIn("m.py", refused)

    def test_npm_s_runners_whether_or_not_npm_is_a_tool(self):
        for allow in (EMPTY, Allow(tools=frozenset({"npm"}))):
            for text in ("npm clean-install-test", "npm sit", "npm ci --tag x"):
                with self.subTest(text=text, allow=allow):
                    self.unfit(text, allow=allow, why="runs repository files")


class NpmCommandTests(Text):
    def test_the_word_right_after_npm_names_an_install(self):
        tools = Allow(tools=frozenset({"npm", "npm.cmd", "tool"}))
        for text in ("npm ci", "npm install", "npm i", "npm ins lodash", "npm instal lodash", "npm clean-install",
                     "npm ci --omit dev", "npm ci -w p", "npm in", "npm inst --global lodash", "npm insta",
                     "npm i version"):
            with self.subTest(text=text):
                self.fits(text, allow=tools)
        for text in ("npm te", "npm pub", "npm --silent sta", "npm star", "npm version minor", "npm explore lib -- ls",
                     "npm init demo", "npm --prefix ci version", "npm", "npm CI", "npm audit fix", "npm $CMD", "tool te npm"):
            with self.subTest(text=text):
                self.unfit(text, allow=tools)

    def test_npm_by_any_name_a_shell_finds(self):
        tools = Allow(tools=frozenset({"npm.cmd", "NPM.exe", "npm.ps1"}))
        for text, shell in (("npm.cmd outdated", "cmd"), ("NPM.exe view lodash", "pwsh"), ("npm.ps1 doctor", "pwsh")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, allow=tools)
        for text, shell in (("npm.cmd ci", "cmd"), ("NPM.exe install", "pwsh")):
            with self.subTest(text=text):
                self.fits(text, shell=shell, allow=tools)


class RoundThreeTests(Text):

    def test_a_bare_process_word_in_another_case(self):
        git = Allow(tools=frozenset({"git"}))
        for text, name in (("import os\nos.system('Git status')\n", "t/git.cmd"),
                           ("import os\nos.system('git status')\n", "x/git.pyw")):
            with self.subTest(name=name):
                self.assertIn("unresolved", ProcessTests.refused(self, text, {name: "x"}, allow=Allow(tools=frozenset({"git", "Git"}))))


class LazyTreeTests(unittest.TestCase):
    def test_a_file_no_rule_reaches_is_never_read(self):
        read = set()

        class Watched(dict):
            def __getitem__(self, path):
                read.add(path)
                return super().__getitem__(path)

            def items(self):
                return ((path, self[path]) for path in self)

            def values(self):
                return (self[path] for path in self)

        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
               "    steps:\n" + SETUP + step("tool d/n.txt e/x.sh.bak"))
        files = Watched(mk({WF: doc, "d/n.txt": "x", "far/away.bin": "x", "e/x.sh": "echo ok\n"}))
        closure(files, {WF: ROOT}, {WF: load(doc)}, PIN, TOOLS)
        self.assertNotIn("far/away.bin", read)


class LinkAsDataTests(Text):

    def test_a_link_or_a_submodule_named_as_data(self):
        sudo = Allow(tools=frozenset({"sudo", "tool"}))
        for mode in ("120000", "160000"):
            with self.subTest(mode=mode):
                self.unfit("sudo t/l", more={"t/l": file_of(mode, b"x")}, allow=sudo)



class NpmEverywhereTests(Text):
    def test_npm_wherever_it_stands(self):
        tools = Allow(tools=frozenset({"timeout", "brew", "tool"}))
        for text in ("timeout 600 npm tes", "brew install npm", "tool x/npm.cmd view", "tool npm", "tool npm -v",
                     "timeout 60 NPM.EXE run-s"):
            with self.subTest(text=text):
                self.unfit(text, allow=tools)
        for text in ("timeout 600 npm ci", "tool npm install lodash", "tool npm i && tool ok"):
            with self.subTest(text=text):
                self.fits(text, allow=tools)


class NoGlobTests(Text):
    def test_a_star_or_a_question_mark_does_not_fit(self):
        for text in ("tool a*b", "tool notes?", "tool *", "tool 'a*b'", 'tool "where?"', "tool x > out*",
                     "tool 'one * two'"):
            with self.subTest(text=text):
                self.unfit(text)
        for text, shell in (("tool a*b", "cmd"), ("tool a?b", "pwsh")):
            with self.subTest(text=text, shell=shell):
                self.unfit(text, shell=shell)

    def test_an_expression_may_hold_a_star(self):
        self.fits("tool ${{ inputs.n * 2 }}", allow=Allow(tools=frozenset({"tool"}),
                                                           expressions=frozenset({"inputs.n * 2"})))

    def test_a_process_item_or_string_with_a_star(self):
        for text in ("import subprocess\nsubprocess.run(['tool', '*.py'])\n", "import os\nos.system('tool *.py')\n",
                     "import subprocess\nsubprocess.run(['tool', 'why?'])\n"):
            with self.subTest(text=text):
                self.assertIn("unresolved", ProcessTests.refused(self, text, allow=TOOLS))


class XargsTests(Text):
    def test_xargs_hands_its_words_to_what_it_runs(self):
        xargs = Allow(tools=frozenset({"xargs"}))
        self.unfit("xargs -n 1 t/x.sh", more={"t/x.sh": "echo ok\n"}, allow=xargs)
        self.unfit("xargs pytest", allow=xargs, why="runs repository files")


class QuotedNpmTests(Text):
    def test_a_quoted_npm_word(self):
        npm = Allow(tools=frozenset({"npm", "tool"}))
        for text in ('"npm" ci', "'npm' install", 'npm "ci"', "\"npm\" 'i' lodash"):
            with self.subTest(text=text):
                self.fits(text, allow=npm)
        for text in ('"npm" tes', "tool 'npm tes'", "tool 'run npm'", '"npm"'):
            with self.subTest(text=text):
                self.unfit(text, allow=npm)


class TildeTests(Text):
    def test_a_tilde_fits_nowhere(self):
        tools = Allow(tools=frozenset({"sudo", "tool", "pip", "git"}), env=frozenset({"X"}))
        for text in ("sudo ~+/t/run.sh", "sudo ~0/t/run.sh", "X=~+/t/run.sh tool", "tool ~/x", "tool a~+b",
                     "tool '~+/x'", 'pip install "lib~=2.0"', "git diff HEAD~2"):
            with self.subTest(text=text):
                self.unfit(text, more={"t/run.sh": "echo ok\n"}, allow=tools)


class ReachTests(Text):
    TREE = {"t/run.sh": "echo ok\n", "t/notes.txt": "x"}
    TOOLS = Allow(tools=frozenset({"sudo", "echo", "tool", "cp"}))

    def test_a_word_reaches_a_tree_file_by_its_end(self):
        for text in ("sudo /opt/work/r/r/t/run.sh", "sudo $GITHUB_WORKSPACE/t/run.sh", "echo x > /w/t/notes.txt",
                     "cp x dist/t/run.sh", "sudo /w/t/u/../run.sh", "sudo /w/T/RUN.SH", "sudo /srv/t//./run.sh",
                     "echo x >> ${{ github.workspace }}/t/notes.txt", "tool source /w/t/notes.txt",
                     "sudo /w/t/run.sh."):
            with self.subTest(text=text):
                self.unfit(text, more=self.TREE, allow=Allow(tools=frozenset({"sudo", "echo", "tool", "cp"}),
                                                            expressions=frozenset({"github.workspace"})))
        for text in ("tool /w/other/run.sh", "cp x dist/y.sh", "echo x > /w/t/other.txt", "tool /w/t/notes.txt"):
            with self.subTest(text=text):
                self.fits(text, more=self.TREE, allow=self.TOOLS)

    def test_a_drive_path_in_cmd_text(self):
        self.unfit("sudo /w/t/go", shell="cmd", more={"t/go.cmd": "echo ok\n"}, allow=self.TOOLS)
        self.unfit("sudo D:\\a\\r\\r\\t\\run.cmd", shell="cmd", more={"t/run.cmd": "echo ok\n"}, allow=self.TOOLS)

    def test_a_word_from_the_working_folder(self):
        more = {"ops/ship.sh": "echo ok\n"}
        for text in ("tool ship.sh", "echo x > ship.sh"):
            with self.subTest(text=text):
                refused = flow(step(text, working_directory="ops"), more, allow=self.TOOLS)[1].get(WF, "")
                self.assertIn("line 1:", refused)

    def test_a_variable_segment_equals_no_tree_segment(self):
        self.unfit("tool $A/t/$B/run.sh", more={"run.sh": "echo ok\n"}, allow=self.TOOLS)
        self.fits("tool $A/t/$B/run.sh", more={"t/q/run.sh": "echo ok\n"}, allow=self.TOOLS)
        self.fits("tool %DIR%\\run.sh", shell="cmd", more={"x/run.sh": "echo ok\n"}, allow=self.TOOLS)
        self.unfit("tool a%b\\run.sh", shell="pwsh", more={"a%b/run.sh": "echo ok\n"}, allow=self.TOOLS)

    def test_a_tree_name_spelled_like_a_variable(self):
        # In a single-quoted part, and in cmd text where no pair closes, the sign is a plain character,
        # and the rule cannot tell those from a variable, so a piece written as the tree's is matched.
        self.unfit("tool $A/t/$B/run.sh", more={"t/$B/run.sh": "echo ok\n"}, allow=self.TOOLS)
        self.unfit("tool %DIR%\\run.sh", shell="cmd", more={"%DIR%/run.sh": "echo ok\n"}, allow=self.TOOLS)


class ReachSizeTests(Text):
    def test_a_long_word_is_read_in_a_moment(self):
        import time
        word = "/".join(["seg"] * 20000) + "/run.sh"
        began = time.monotonic()
        self.unfit(f"sudo {word}", more={"t/run.sh": "echo ok\n", "seg/run.sh": "echo ok\n"},
                   allow=Allow(tools=frozenset({"sudo"})))
        self.assertLess(time.monotonic() - began, 0.5)

    def test_an_end_as_deep_as_the_deepest_tree_path(self):
        more = {"p/q/r/run.sh": "echo ok\n", "x.txt": "x"}
        self.unfit("sudo /w/v/p/q/r/run.sh", more=more, allow=Allow(tools=frozenset({"sudo"})))
        self.unfit("echo x > /w/v/p/q/r/run.sh", more=more, allow=Allow(tools=frozenset({"echo"})))

    def test_two_leading_parent_names(self):
        self.unfit("echo x > ../../t/run.sh", more={"t/run.sh": "echo ok\n"}, allow=Allow(tools=frozenset({"echo"})))



class PieceTests(Text):
    """A word reaches the tree by any run of its pieces, cut at `/`, `=`, `,`, `:`, `@` and `+`, and by a
    short option's joined value, so a path joined to an option is read as it is alone."""
    MORE = {"t/x.sh": "echo ok\n", "t/data": "x"}

    def test_a_path_joined_to_an_option_or_in_a_list(self):
        for text in ("tool --exec=t/x.sh", "tool x=t/x.sh", "tool --files=t/y,t/x.sh", "tool a:t/x.sh",
                     "tool @t/x.sh", "tool +t/x.sh", "tool -et/x.sh", "tool -xet/x.sh", "tool --exec=t/x.sh,more",
                     "tool --exec=/w/T/X.SH", "tool --exec=a/../t/x.sh", "tool --exec=../t/x.sh", "tool -e./t/x.sh"):
            with self.subTest(text=text):
                self.unfit(text, more=self.MORE)

    def test_a_target_and_a_sourced_word_in_pieces(self):
        self.unfit("echo x > --o=t/data", more=self.MORE)
        self.unfit("tool . --x=t/data", more=self.MORE)

    def test_a_path_joined_in_a_quoted_part(self):
        self.unfit("tool 'a --exec=t/x.sh'", more=self.MORE)

    def test_a_joined_word_with_an_added_extension(self):
        self.unfit("tool --run=t/go", shell="pwsh", more={"t/go.ps1": "x"})

    def test_a_plain_file_or_no_file_passes(self):
        self.fits("tool --exec=t/data", more=self.MORE)
        self.fits("tool --a=b", more=self.MORE)
        self.fits("tool -e", more=self.MORE)
        self.fits("tool --x=t/$b.sh", more=self.MORE)

    def test_a_dollar_in_a_tree_name_is_matched_as_written(self):
        more = {"t/a$b.sh": "echo ok\n", "t/x.sh": "echo ok\n"}
        self.unfit("tool 't/a$b.sh'", more=more)
        self.unfit("tool t/a$b.sh", more=more)
        self.unfit("tool --x=t/a$b.sh", more=more)
        self.fits("tool t/$b.sh", more=more)
        self.unfit("tool $A/t/$B/x.sh", more={"x.sh": "echo ok\n"})
        self.fits("tool $A/t/$B/x.sh", more={"t/x.sh": "echo ok\n"})

    def test_each_value_is_read_as_a_path_alone(self):
        # A `..` or a trailing dot is read within its own value, so it cannot hide a path listed before it.
        for text in ("tool --files=t/x.sh,u/../v", "tool t/x.sh:u/..", "tool t/x.sh.,y", "tool --files=t/x.sh,t/y",
                     "tool t/x.sh:12", "tool t/x.sh/..data"):
            with self.subTest(text=text):
                self.unfit(text, more=self.MORE)

    def test_empty_pieces_of_a_tree_path(self):
        self.unfit("tool c++/x.sh", more={"c++/x.sh": "echo ok\n"})
        self.unfit("tool --x=c++/x.sh", more={"c++/x.sh": "echo ok\n"})

    def test_an_option_form_after_a_cut_or_with_a_digit_or_a_slash(self):
        for text, shell in (("tool -9t/x.sh", "bash"), ("tool -Wl,-et/x.sh", "bash"), ("tool --opt=-et/x.sh", "bash"),
                            ("tool /Ft\\x.sh", "pwsh"), ("tool -t/x.sh", "bash")):
            with self.subTest(text=text):
                self.unfit(text, shell=shell, more=self.MORE)

    def test_a_joined_value_is_read_from_the_working_folder(self):
        more = {"scripts/deploy.sh": "echo ok\n", "s/x.sh": "echo ok\n", "scripts/a$b.sh": "echo ok\n"}
        for text, folder in (("tool --exec=deploy.sh", "scripts"), ("tool -edeploy.sh", "scripts"),
                             ("tool --exec=../scripts/deploy.sh", "scripts"), ("tool --exec=../x.sh", "s/u"),
                             ("tool 'a$b.sh'", "scripts"), ("echo x > --o=deploy.sh", "scripts")):
            with self.subTest(text=text):
                refused = flow(step(text, working_directory=folder), more, allow=TOOLS)[1].get(WF, "")
                self.assertIn("line 1:", refused)

    def test_a_name_joined_to_an_option_is_read_as_it_is_alone(self):
        more = {"t/x.txt": "x"}
        for text in ("tool --exec=bash t/x.txt", "tool -ebash t/x.txt", "tool --run=pytest", "tool --x=eval",
                     "tool -Wl,-ebash", "tool --py=python3.12", "tool --x=npm test", "tool x,.,t/x.txt",
                     "tool --c=. t/x.txt", "tool /ebash", "tool -9bash"):
            with self.subTest(text=text):
                self.unfit(text, more=more, why="")
                self.assertNotEqual(self.read(text, more=more)[1], {}, text)

    def test_options_that_name_nothing_still_fit(self):
        for text in ("tool -la", "tool --no-deps", "tool -e", "tool --level=3", "tool -o out.txt"):
            with self.subTest(text=text):
                self.fits(text, more=self.MORE)

    def test_a_tree_path_is_read_as_a_word_is(self):
        # A trailing dot of a value is dropped on both sides, so the word that spells a tree path reaches it.
        for name in ("t/a.+b.sh", "t/a.,b.sh", "t/run.", "t/v1.=x"):
            with self.subTest(name=name):
                more = {name: file_of("100755", b"x")}
                self.unfit(f"tool {name}", more=more)
                self.unfit(f"tool --x={name}", more=more)

    def test_a_tree_path_of_more_than_32_pieces_is_refused(self):
        deep, ok = "/".join(["d"] * 32) + "/x.sh", "/".join(["d"] * 31) + "/y.sh"
        refused = flow(step("tool ok"), {deep: "x", ok: "x"}, allow=TOOLS)[1]
        self.assertIn("more than 32 pieces", refused.get(deep, ""))
        self.assertNotIn(ok, refused)
        refused = flow(step("tool ok"), {"=".join(["d"] * 33): "x"}, allow=TOOLS)[1]
        self.assertIn("more than 32 pieces", refused.get("=".join(["d"] * 33), ""))

    def test_a_name_longer_than_a_file_system_holds_is_refused(self):
        long, ok = "t/" + "n" * 256 + ".sh", "t/" + "n" * 255
        refused = flow(step("tool ok"), {long: "x", ok: "x"}, allow=TOOLS)[1]
        self.assertIn("longer than 255 bytes", refused.get(long, ""))
        self.assertNotIn(ok, refused)

    def test_a_deep_tree_is_read_in_a_moment(self):
        import time
        files = {"/".join(["a"] * k) + "/x": "x" for k in range(1, 32)}
        files.update({"=".join(["a"] * k) + "=y": "x" for k in range(1, 32)})
        for word in ("/".join(["a"] * 20000) + "/zz", "=".join(["a"] * 20000) + "=zz", "-" + "a" * 20000 + "/zz"):
            for keys in ({}, {"working_directory": "w"}):
                with self.subTest(word=word[:8], keys=keys):
                    began = time.monotonic()
                    flow(step(f"tool {word}", **keys), files, allow=TOOLS)
                    self.assertLess(time.monotonic() - began, 2.0)

    def test_a_name_with_a_long_version_after_an_option_sign(self):
        self.unfit("tool -xpython3.12.13.11.exe", more=self.MORE, why="")
        self.assertNotEqual(self.read("tool -xpython3.12.13.11.exe", more=self.MORE)[1], {})

    def test_a_dot_in_an_option_form_sources_nothing(self):
        self.fits("tool -I. t/data", more=self.MORE)
        self.unfit("tool --dir=. t/data", more=self.MORE)

    def test_a_plus_option_form(self):
        self.unfit("tool +et/x.sh", more=self.MORE)
        self.assertNotEqual(self.read("tool +ebash", more=self.MORE)[1], {})

    def test_trailing_dots_after_an_option_form(self):
        more = {"x.sh": "echo ok\n"}
        for text in ("tool -ex.sh" + "." * 40, "tool +ex.sh" + "." * 40, "tool --o=-ex.sh" + ". " * 2 + "x"):
            with self.subTest(text=text[:16]):
                self.assertNotEqual(self.read(text, more=more)[1], {}, text)
        refused = flow(step("tool -edeploy.sh" + "." * 40, working_directory="scripts"),
                       {"scripts/deploy.sh": "echo ok\n"}, allow=TOOLS)[1]
        self.assertIn("line 1:", refused.get(WF, ""))

    def test_a_trailing_slash_on_a_value_from_the_working_folder(self):
        for text in ("tool deploy.sh/", "tool --exec=deploy.sh/", "tool --exec=deploy.sh/,x"):
            with self.subTest(text=text):
                refused = flow(step(text, working_directory="scripts"), {"scripts/deploy.sh": "echo ok\n"},
                               allow=TOOLS)[1]
                self.assertIn("line 1:", refused.get(WF, ""))

    def test_an_env_that_is_no_list_of_names_is_refused(self):
        plain = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
                 "    steps:\n" + SETUP + step("tool ok"))
        self.assertEqual(flow(plain, {}, allow=TOOLS)[1], {})
        for at, old in (("", "jobs:\n"), ("job", "    steps:\n")):
            text = plain.replace(old, ("    " if at else "") + "env: ${{ fromJSON(inputs.env) }}\n" + old, 1)
            self.assertNotEqual(text, plain)
            with self.subTest(at=at):
                self.assertIn("env: not a list of names", flow(text, {}, allow=TOOLS)[1].get(WF, ""))

    def test_a_tree_name_with_a_backslash_is_refused(self):
        refused = flow(step("tool ok"), {"t\\x.sh": "x", "t/y.sh": "x"}, allow=TOOLS)[1]
        self.assertIn("a name with a backslash", refused.get("t\\x.sh", ""))
        self.assertNotIn("t/y.sh", refused)

    def test_a_tree_at_the_limits_is_read_in_a_moment(self):
        import time
        files = {"+".join(["a"] * 32): "x", "/".join(["a"] * 32): "x", "=".join(["a"] * 32): "x"}
        for word in ("+".join(["a"] * 20000) + "+zz", "/".join(["a"] * 20000) + "/zz", "=".join(["a"] * 20000) + "=zz"):
            for keys in ({}, {"working_directory": "w"}):
                with self.subTest(word=word[:4], keys=keys):
                    began = time.monotonic()
                    flow(step(f"tool {word}", **keys), files, allow=TOOLS)
                    self.assertLess(time.monotonic() - began, 3.0)

    def test_a_dot_dot_acts_only_within_its_value_at_each_cut(self):
        for text in ("tool t/x.sh@u/..", "tool t/x.sh+u/..", "tool t/x.sh=u/.."):
            with self.subTest(text=text):
                self.unfit(text, more=self.MORE)

    def test_a_slash_at_a_value_edge_is_kept(self):
        # The tree is read the same way, so a word without the slash does not reach a path with it.
        self.fits("tool c++x.sh", more={"c++/x.sh": "echo ok\n"})
        self.fits("tool t+x.sh", more={"t/+x.sh": "echo ok\n"})

    def test_an_option_form_of_every_count(self):
        self.unfit("tool -e_x.sh", more={"_x.sh": "echo ok\n"})

    def test_an_option_form_walks_on_past_a_cut(self):
        self.unfit("tool -ec++/x.sh", more={"c++/x.sh": "echo ok\n"})

    def test_an_option_form_is_read_as_a_value(self):
        self.unfit("tool -et/./x.sh", more=self.MORE)

    def test_a_folder_run_ends_where_a_value_ends(self):
        # `scripts/a` runs, so reaching it would refuse the step.
        found, refused = flow(step("tool a/b", working_directory="scripts"), {"scripts/a": file_of("100755", b"x")},
                              allow=TOOLS)
        self.assertEqual(refused, {})

    def test_the_character_between_pieces_must_match(self):
        self.fits("tool t/x.sh", more={"t=x.sh": "echo ok\n"})
        self.fits("tool t=x.sh", more={"t/x.sh": "echo ok\n"})

    def test_npm_joined_to_an_option_with_no_install_after(self):
        self.assertNotEqual(self.read("tool --x=npm xyz", more=self.MORE)[1], {})

    def test_a_dot_dot_across_a_cut_is_read_as_the_whole_path_too(self):
        run = file_of("100755", b"#!/bin/sh\n")
        for text, more, shell in (
                ("tool src/c++/../run.sh", {"src/c++/main.cc": "x", "src/run.sh": run}, "bash"),
                ("tool t/a+b/../x.sh", {"t/x.sh": run}, "bash"),
                ("tool t/a=b/../a=b/x.sh", {"t/a=b/x.sh": run}, "bash"),
                ("tool node_modules/@s/../@s/run.sh", {"node_modules/@s/run.sh": run}, "bash"),
                ("tool -et/a+b/../x.sh", {"t/x.sh": run}, "bash"),
                ("tool c++./build.sh", {"c++/build.sh": run}, "pwsh"),
                ("tool 'c++ /build.sh'", {"c++/build.sh": run}, "pwsh"),
                ("tool t/g++..", {"t/g++": run}, "pwsh")):
            with self.subTest(text=text):
                self.assertNotEqual(self.read(text, shell=shell, more=more)[1], {}, text)

    def test_a_value_after_a_plus_keeps_its_own_sign(self):
        self.assertNotEqual(self.read("tool x+-et/x.sh", more=self.MORE)[1], {})
        self.assertNotEqual(self.read("tool --x=a+-ebash", more=self.MORE)[1], {})
        refused = flow(step("tool a+/Fx.sh", shell="pwsh", working_directory="t"), self.MORE, allow=TOOLS)[1]
        self.assertIn("line 1:", refused.get(WF, ""))

    def test_an_absolute_word_is_read_from_the_working_folder_as_before(self):
        refused = flow(step("tool /x.sh", working_directory="t"), self.MORE, allow=TOOLS)[1]
        self.assertIn("line 1:", refused.get(WF, ""))

    def test_a_name_longer_than_255_bytes_is_refused(self):
        name = "t/" + "é" * 128
        refused = flow(step("tool ok"), {name: "x"}, allow=TOOLS)[1]
        self.assertIn("longer than 255 bytes", refused.get(name, ""))

    def test_names_and_option_forms_are_read_in_a_moment(self):
        import time
        variants = {"t/x.sh" + "." * k: "echo ok\n" for k in range(1, 200)}
        variants["t/x.sh"] = "echo ok\n"
        for text, more, shell in (("tool -a" + "1" * 40000, self.MORE, "bash"),
                                  ("tool -" + "a" * 20000 + "\\x", self.MORE, "pwsh"),
                                  ("tool -" + "b" * 255 + "/a" * 50000, self.MORE, "bash"),
                                  ("tool " + ",".join(["t/x.sh"] * 500), variants, "bash")):
            with self.subTest(text=text[:12]):
                began = time.monotonic()
                self.read(text, shell=shell, more=more)
                self.assertLess(time.monotonic() - began, 2.0)

    def test_a_word_that_needs_two_readings_at_once(self):
        run = file_of("100755", b"#!/bin/sh\n")
        src = {"src/c++/main.cc": "x", "src/run.sh": run}
        for text, more, shell, folder in (
                ("tool src/c++/../run.sh,v/..", src, "bash", None),
                ("tool --files=src/c++/../run.sh,v/..", src, "bash", None),
                ("tool src/c++/../run.sh:v/..", src, "bash", None),
                ("tool --x=../src/c++/../run.sh", {"t/src/run.sh": run, "t/src/c++/m": "x"}, "bash", "t/u"),
                ("tool -e../src/c++/../run.sh", {"t/src/run.sh": run, "t/src/c++/m": "x"}, "bash", "t/u"),
                ("tool t/g++..,x", {"t/g++": run}, "pwsh", None),
                ("tool t/g++..:12", {"t/g++": run}, "pwsh", None),
                ("tool 'c++ /build.sh ,x'", {"c++/build.sh": run}, "pwsh", None),
                ("tool c++./build.sh.,x", {"c++/build.sh": run}, "pwsh", None),
                ("tool x=../c++./build.sh", {"t/c++/build.sh": run}, "pwsh", "t/u")):
            with self.subTest(text=text):
                keys = {"working_directory": folder} if folder else {}
                refused = flow(step(text, shell=shell, **keys), more, allow=TOOLS)[1]
                self.assertIn("line 1:", refused.get(WF, ""), text)

    def test_a_piece_of_dots_only_does_not_fit(self):
        for text in ("tool ../x", "tool a,..", "tool x/...", "echo x > ../out", "tool . --x=.."):
            with self.subTest(text=text):
                self.unfit(text, more=self.MORE, why="dots")

    def test_dots_inside_a_piece_still_fit(self):
        for text in ("tool v1..v2", "tool main...HEAD", 'echo "Wait..."', "tool ./out.txt", "tool --x=./y"):
            with self.subTest(text=text):
                self.fits(text, more=self.MORE)

    def test_an_empty_or_dot_segment_names_nothing(self):
        for text in ("tool t//x.sh", "tool t/./x.sh", "tool --x=t/./x.sh", "tool ./t/x.sh"):
            with self.subTest(text=text):
                self.unfit(text, more=self.MORE)

    def test_dots_left_in_an_option_form_do_not_fit(self):
        more = {"t/x.sh": file_of("100755", b"#!/bin/sh\n"), "t/u/y": "x"}
        for text, shell in (("tool -e../x.sh", "bash"), ("tool --o=-e../x.sh", "bash"), ("tool +e../x.sh", "bash"),
                            ("tool -9../x.sh", "bash"), ("tool /F..\\x.sh", "pwsh"), ("echo x > -e../x.sh", "bash"),
                            ("tool -e...", "bash"), ("tool //F../x.sh", "bash"), ("tool x=//F../x.sh", "bash"),
                            ("tool /./F../x.sh", "bash"), ("tool \\\\F..\\x.sh", "pwsh"), ("tool ./v1../x", "bash")):
            with self.subTest(text=text):
                refused = flow(step(text, shell=shell, working_directory="t/u"), more, allow=TOOLS)[1]
                self.assertIn("dots", refused.get(WF, ""), text)

    def test_dots_after_letters_that_are_not_an_option_still_fit(self):
        for text in ("tool e..", "tool --e..", "tool -e.x", "tool x+e.y"):
            with self.subTest(text=text):
                self.fits(text, more=self.MORE)

    def test_a_folder_run_starts_only_where_a_value_starts(self):
        refused = flow(step("tool a/x.sh", working_directory="scripts"), {"scripts/x.sh": file_of("100755", b"x")},
                       allow=TOOLS)[1]
        self.assertEqual(refused, {})

    def test_an_absolute_word_with_no_option_form_from_the_working_folder(self):
        refused = flow(step("tool /_x.sh", working_directory="t"), {"t/_x.sh": file_of("100755", b"x")}, allow=TOOLS)[1]
        self.assertIn("line 1:", refused.get(WF, ""))

    def test_source_is_not_read_in_an_option_form(self):
        self.fits("tool -xsource t/data", more=self.MORE)

    def test_many_pieces_are_read_in_a_moment(self):
        import time
        # Sizes where a reading quadratic in the word would take minutes.
        for word in ("=".join(["a"] * 20000) + "=t/x.sh", "-" + "e" * 100000 + "t/x.sh",
                     ",".join(["a/b"] * 20000) + ",t/x.sh", "-" + "e" * 100000, "=".join(["-e"] * 20000) + "=t/x.sh",
                     "=".join(["-t"] * 20000) + "=t/x.sh", "=".join(["-" + "e" * 1000] * 100) + "=t/x.sh"):
            with self.subTest(word=word[:12]):
                began = time.monotonic()
                refused = self.read(f"tool {word}", more=self.MORE)[1]
                self.assertLess(time.monotonic() - began, 1.0)
                self.assertEqual(bool(refused), word.endswith("x.sh"))


class ScriptWordLookupTests(Text):
    def test_a_script_word_with_a_trailing_space(self):
        found = self.fits('sh "t/run.sh "', more={"t/run.sh": "echo ok\n"})
        self.assertIn("t/run.sh", found.files)

    def test_startfile_on_a_tree_name_with_a_percent(self):
        refused = ProcessTests.refused(self, "import os\nos.startfile('notes%1.txt')\n", {"notes%1.txt": "x"}, allow=TOOLS)
        self.assertIn("os.startfile", refused)


class CheckTests(unittest.TestCase):
    """`check` is what the command prints, as values, so another command reads a side the same way."""
    PIN = f"{sys.version_info[0]}.{sys.version_info[1]}"
    REL = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  b:\n    runs-on: ubuntu-24.04\n"
           "    steps:\n      - run: python verify/a.py\n")

    def constants(self):
        return {"expression_allow": [], "action_allow": {}, "set_two_environments": [], "set_one_workflows": {"r": []},
                "python": self.PIN, "set_one_code": {"r": ["verify/"]}}

    def printed(self, head, base, errors):
        from verify.closure import main
        with tempfile.TemporaryDirectory() as folder:
            work, store = Path(folder), Path(folder) / "store"
            store.mkdir()
            for name, files in (("head.json", head), ("base.json", base)):
                manifest = {}
                for path, f in files.items():
                    digest = hashlib.sha256(f.data).hexdigest()
                    (store / digest).write_bytes(f.data)
                    manifest[path] = {"mode": f.mode, "sha256": digest}
                (work / name).write_text(json.dumps(manifest), encoding="utf-8")
            (work / "constants.json").write_text(json.dumps(self.constants()), encoding="utf-8")
            (work / "errors.json").write_text(json.dumps(errors), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--repo", "r", "--manifest", str(work / "head.json"), "--store", str(store),
                             "--base-manifest", str(work / "base.json"), "--constants", str(work / "constants.json"),
                             "--login", "owner", "--base-errors", str(work / "errors.json")])
        return code, out.getvalue().splitlines()

    def test_check_gives_what_the_command_prints(self):
        from verify.closure import check
        base = mk({WF: self.REL, "verify/a.py": "import b\n", "verify/b.py": "", ".github/CODEOWNERS": "* @owner\n"})
        head = mk({WF: self.REL, "verify/a.py": "import b\nimport subprocess\nsubprocess.run(['x', 'y'])\n",
                   "verify/b.py": "", ".github/CODEOWNERS": "* @owner\n"})
        for errors in (None, ["one"]):
            found, refusals = check("r", head, base, self.constants(), "owner", errors)
            code, printed = self.printed(head, base, errors)
            self.assertEqual(printed, lines(found, refusals))
            self.assertEqual(code, 1 if found.refused or refusals else 0)
            self.assertIn("verify/b.py", found.files)
            self.assertTrue(found.refused)
        without = check("r", head, base, self.constants(), "owner", None)[1]
        with_errors = check("r", head, base, self.constants(), "owner", ["one"])[1]
        self.assertNotEqual(without, with_errors)

    def test_check_reads_each_side_with_its_own_code_owners_and_covers_set_one_workflows(self):
        from verify.closure import check
        base = mk({WF: self.REL, "verify/a.py": "import b\n", "verify/b.py": "", ".github/CODEOWNERS": "* @owner\n"})
        head = mk({WF: self.REL, "verify/a.py": "import b\n", "verify/b.py": "", ".github/CODEOWNERS": "/docs/ @owner\n"})
        refusals = check("r", head, base, self.constants(), "owner", None)[1]
        self.assertIn(("verify/a.py", "not the owner's on the head"), refusals)
        self.assertFalse(any(why == "not the owner's on the base" for _, why in refusals))
        narrow = mk({WF: self.REL, "verify/a.py": "import b\n", "verify/b.py": "", ".github/CODEOWNERS": "/verify/ @owner\n/.github/CODEOWNERS @owner\n"})
        refusals = check("r", narrow, narrow, self.constants(), "owner", None)[1]
        self.assertIn((WF, "not the owner's on the base"), refusals)

    def test_check_refuses_constants_it_cannot_read(self):
        from verify.closure import check
        with self.assertRaises(ValueError):
            check("r", {}, {}, {**self.constants(), "set_one_code": {"r": "verify/"}}, "owner", None)


if __name__ == "__main__":
    unittest.main()
