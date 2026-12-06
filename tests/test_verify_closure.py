import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from verify import closure as C
from verify.closure import File, closure, covered, lines, roots
from verify.owners import Owners
from verify.workflow_yaml import load
from verify.workflows import Rules, tree

SKILL = Path(__file__).resolve().parents[1]
ROOT = "root"
WF = ".github/workflows/release.yml"
PIN = "3.12"
SETUP = "      - uses: actions/setup-python@x\n        with:\n          python-version: '3.12'\n"


def mk(files):
    out = {}
    for path, value in files.items():
        if isinstance(value, File):
            out[path] = value
        else:
            out[path] = File("100644", value.encode("utf-8") if isinstance(value, str) else value)
    return out


def run(files, roots_, workflows=None):
    found = closure(mk(files), roots_, workflows or {}, PIN)
    joined: dict[str, str] = {}
    for path, why in found.refused:
        joined[path] = f"{joined[path]}; {why}" if path in joined else why
    return found, joined


def py(files, entry="m.py"):
    return run(files, {entry: ROOT})


def flow(text, more=None, steps_prefix=SETUP):
    doc = text if text.startswith("on:") else (
        "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
        "    steps:\n" + steps_prefix + text)
    files = {WF: doc, **(more or {})}
    return run(files, {WF: ROOT}, {WF: load(doc)})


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
                _, refused = py({"m.py": "import a\n", "a.py": File(mode, b"other.py")})
                self.assertIn("a.py", refused)
                _, refused = flow(step("sh tools/x.sh"), {"tools/x.sh": File(mode, b"x")})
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


class JoinTests(unittest.TestCase):
    """The text read every way the shell could: every line a command start, alone and joined."""

    def doc(self, run_text, runs_on="ubuntu-24.04", shell=None, top="", job=""):
        """One run step; `top` and `job` are the workflow's and the job's keys before their steps."""
        body = "".join(f"          {line}\n" for line in run_text.split("\n"))
        shell_line = f"        shell: {shell}\n" if shell else ""
        return ("on: workflow_dispatch\npermissions:\n  contents: write\n" + top + "jobs:\n  a:\n"
                f"    runs-on: {runs_on}\n" + job + "    steps:\n      - run: |\n" + body + shell_line)

    def refuses(self, doc, more=None, where=WF, why="runs repository files"):
        self.assertIn(why, flow(doc, more)[1].get(where, ""))

    def passes(self, doc, more=None):
        self.assertEqual(flow(doc, more)[1], {})

    def test_every_line_is_read_alone(self):
        for text, shell in (("echo a \\\npytest", "bash"), ("echo ^\npytest", "cmd"), ("echo a `\npytest", "pwsh"),
                            ("echo a;#c \\\npytest", "bash"), ('echo " # " x\\\n#b; pytest', "bash"),
                            ("echo x\\\n#b\\\n#c; pytest", "bash"), ("@rem x ^\npytest", "cmd"),
                            ("Write-Output a ```\npytest", "pwsh"), ("powershell 't/ok.ps1 x\\\npytest'", "bash"),
                            ("mkdir out\\\npytest", "pwsh"), ("echo a`\npytest", "bash")):
            with self.subTest(text=text):
                self.refuses(self.doc(text, shell=shell), {"t/ok.ps1": ""})

    def test_a_line_joins_at_any_of_the_three_characters_in_any_text(self):
        for text in ("pyt\\\nest", "pyt^\nest", "pyt`\nest", "ma\\\\\\\nke", "go \\\ntest ./..."):
            with self.subTest(text=text):
                self.refuses(self.doc(text, shell="bash"))
                self.refuses(self.doc(text, shell="bash t/wrap.sh {0}"), {"t/wrap.sh": ""})

    def test_an_even_run_joins_nothing(self):
        for text in ("ma\\\\\nke", "ma^^\nke", "ma``\nke"):
            with self.subTest(text=text):
                self.passes(self.doc(text, shell="bash"))

    def test_a_carriage_return(self):
        for data in ("echo a\\\r\npytest\r\n", "echo a\\\\\r\npytest\r\n", "pyt\\\r\nest\r\n"):
            with self.subTest(data=data):
                self.refuses(step("sh t/a.sh"), {"t/a.sh": data}, "t/a.sh")
        self.refuses(step("pwsh -File t/x.ps1"), {"t/x.ps1": "echo a\rpytest\n"}, "t/x.ps1")

    def test_the_first_line(self):
        found, refused = flow(step("sh t/a.sh"), {"t/a.sh": "#!x; pytest\nsh t/b.sh\n", "t/b.sh": ""})
        self.assertIn("t/b.sh", found.files)
        self.assertEqual(refused, {})
        self.refuses(step("cmd /c t\\a.cmd"), {"t/a.cmd": "#!x & pytest\n"}, "t/a.cmd")
        self.refuses(self.doc("#!x & pytest", shell="cmd"))
        self.passes(self.doc("#!x; pytest", shell="bash"))
        self.refuses(self.doc("bash -c '#!x; pytest'", shell="bash"))
        self.refuses(self.doc("#!x; pytest", shell="bash t/wrap.sh {0}"), {"t/wrap.sh": ""})

    def test_no_comment_is_dropped(self):
        for text in ("# pytest later", "echo ok # pytest", "  # make it so"):
            with self.subTest(text=text):
                self.refuses(self.doc(text, shell="bash"))

    def test_a_body_is_also_read_in_its_place(self):
        self.refuses(self.doc("echo \"\npython -c '\n\"; pytest #\"'", shell="bash"))
        self.refuses(self.doc("python - <<<None\npytest\nNone", shell="bash"))

    def test_what_no_reading_sees_through(self):
        self.refuses(self.doc("<# x\n#> echo ok", shell="pwsh"), why="<#")
        self.passes(self.doc("echo '<# x'", shell="bash"))
        for flag in ("-e", "-en", "-ec", "-enc", "-EncodedCommand", "-encodedcommand"):
            with self.subTest(flag=flag):
                self.refuses(self.doc(f"powershell -NoProfile {flag} AAAA", shell="bash"), why="encoded")

    def test_the_text_a_flag_takes_reads_as_its_shell(self):
        for text in ("x -co '<# a'", "x -Command '<# a'", "x -COMMAND '<# a'", "x -cwa '<# a'",
                     "x -CommandWithArgs '<# a'", "pwsh-preview -Command '<# a'", "bash -Command '<# a'",
                     "pwsh <<'X'\n<# a\nX"):
            with self.subTest(text=text):
                self.refuses(self.doc(text, shell="bash"), why="<#")
        self.passes(self.doc("bash -c '<# a'", shell="bash"))
        self.refuses(self.doc("pwsh -c '<# a'", shell="bash"), why="<#")

    def test_the_flags(self):
        self.assertEqual([C._flag_dialect(f) for f in ("-c", "-C", "/c", "/C", "-co", "-Command", "-cwa")],
                         [None, None, "cmd", "cmd", "pwsh", "pwsh", "pwsh"])
        self.assertTrue(all(C._text_flag(f) for f in ("-c", "/c", "-co", "-com", "-command", "-cwa",
                                                       "-commandwithargs")))
        self.assertFalse(any(C._text_flag(f) for f in ("-cx", "-e", "-coo", "/d")))
        self.assertTrue(all(C._encoded(f) for f in ("-e", "-en", "-ec", "-encodedcommand")))
        self.assertFalse(any(C._encoded(f) for f in ("-ex", "-ep", "-exec", "-c")))

    def test_the_shell_of_a_step(self):
        self.refuses(self.doc("<# x", runs_on="windows-2025"), why="<#")
        self.passes(self.doc("<# x", runs_on="ubuntu-24.04"))
        defaults = "defaults:\n  run:\n    shell: pwsh\n"
        self.refuses(self.doc("<# x", top=defaults), why="<#")
        self.refuses(self.doc("<# x", job="    " + defaults.replace("\n  ", "\n      ")), why="<#")

    def test_a_run_step_whose_shell_is_not_known(self):
        for runs_on in ("${{ matrix.os }}", "[self-hosted, linux]", "\n      group: x", "self-hosted"):
            with self.subTest(runs_on=runs_on):
                _, refused = flow(self.doc("echo ok", runs_on=runs_on))
                self.assertIn("shell", refused.get(WF, ""))
        uses_only = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n"
                     "    runs-on: ${{ matrix.os }}\n    steps:\n      - uses: actions/checkout@x\n")
        self.assertEqual(flow(uses_only)[1], {})
        self.assertEqual(flow(self.doc("echo ok", runs_on="${{ matrix.os }}", shell="bash"))[1], {})

    def test_a_runner_label_with_an_expression_is_not_known(self):
        _, refused = flow(self.doc("echo ok", runs_on="ubuntu-${{ matrix.v }}"))
        self.assertIn("shell", refused.get(WF, ""))

    def test_a_script_of_github_script_is_read_with_no_known_shell(self):
        for script in ("            x \\\n            pytest\n", "            #!x; pytest\n"):
            with self.subTest(script=script):
                doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
                       "    steps:\n      - uses: actions/github-script@x\n        with:\n          script: |\n" + script)
                self.refuses(doc)

    def test_a_macos_runner_reads_as_bash(self):
        self.passes(self.doc("echo ok", runs_on="macos-15"))
        self.passes(self.doc("#!x; pytest", runs_on="macos-15"))

    def test_the_first_line_of_a_process_text_is_read(self):
        _, refused = py({"m.py": 'import subprocess\nsubprocess.run(["bash", "-c", "#!x; pytest"])\n'})
        self.assertIn("runs repository files", refused.get("m.py", ""))

    def test_a_file_reads_as_the_shell_its_extension_names(self):
        for name in ("t/a.ps1", "t/a.psm1"):
            with self.subTest(name=name):
                self.refuses(step(f"pwsh -File {name}"), {name: "<# x\n"}, name, why="<#")
        self.refuses(step("cmd /c t\\a.bat"), {"t/a.bat": "#!x & pytest\n"}, "t/a.bat")
        _, refused = flow(step("pwsh -File t/A.PS1"), {"t/A.PS1": "echo ok\n"})
        self.assertIn("not followed", refused.get("t/A.PS1", ""))     # an extension is matched in its case

    def test_a_here_document_fed_to_no_shell_reads_as_the_step(self):
        self.refuses(self.doc("cat <<EOF\n<# a\nEOF", shell="pwsh"), why="<#")
        self.passes(self.doc("cat <<EOF\n<# a\nEOF", shell="bash"))

    def test_a_shell_that_is_not_a_word_is_refused(self):
        for shell, runs_on in (("[pwsh]", "ubuntu-24.04"), ("''", "self-hosted"), ("'{0}'", "ubuntu-24.04")):
            with self.subTest(shell=shell):
                _, refused = flow(self.doc("echo ok", runs_on=runs_on, shell=shell))
                self.assertIn("shell", refused.get(WF, ""))

    def test_the_shell_a_shell_value_names(self):
        for value, want in (("bash --noprofile --norc -eo pipefail {0}", "sh"), ("sh -e {0}", "sh"), ("zsh {0}", "sh"),
                            ("pwsh -command \". '{0}'\"", "pwsh"), ("powershell -command \". '{0}'\"", "pwsh"),
                            ('cmd /D /E:ON /V:OFF /S /C "CALL "{0}""', "cmd"),
                            ('%ComSpec% /D /E:ON /V:OFF /S /C "CALL "{0}""', "cmd"),
                            ("bash t/wrap.sh {0}", None), ("bash /opt/wrap.sh {0}", None),
                            ("pwsh -NoLogo t/wrap.ps1 {0}", None), ("python {0}", None), ("dash {0}", None)):
            with self.subTest(value=value):
                self.assertEqual(C._dialect(value), want)

    def test_a_shell_value_reads_the_file_it_hands_the_text_to(self):
        for value, name in (("bash t/wrap.sh {0}", "t/wrap.sh"), ("pwsh -NoLogo t/wrap.ps1 {0}", "t/wrap.ps1"),
                            ("t/wrap.sh {0}", "t/wrap.sh")):
            with self.subTest(value=value):
                found, refused = flow(self.doc("echo a \\\npytest", shell=value), {name: ""})
                self.assertIn(name, found.files)
                self.assertIn("runs repository files", refused.get(WF, ""))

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
    def test_local_uses_refused(self):
        _, refused = flow("      - uses: ./tools/act\n", {"tools/act/action.yml": "runs:\n  using: composite\n"})
        self.assertIn("local", refused[WF])
        doc = "on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    uses: ./.github/workflows/b.yml\n"
        _, refused = flow(doc)
        self.assertIn("local", refused[WF])

    def test_every_executable_text_is_read(self):
        more = {"t/a.sh": "", "t/b.sh": "", "t/c.sh": "", "t/d.sh": "", "t/e.js": ""}
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\ndefaults:\n  run:\n    shell: bash t/a.sh {0}\n"
               "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    defaults:\n      run:\n        shell: bash t/b.sh {0}\n    steps:\n"
               "      - run: sh t/c.sh\n        shell: bash t/d.sh {0}\n"
               "      - uses: actions/github-script@x\n        with:\n          script: node t/e.js\n")
        found, _ = flow(doc, more)
        self.assertTrue({"t/a.sh", "t/b.sh", "t/c.sh", "t/d.sh", "t/e.js"} <= set(found.files))

    def test_shell_values(self):
        for shell in ("bash", "pwsh", "bash -e {0}", "bash --noprofile --norc -eo pipefail {0}"):
            with self.subTest(shell=shell):
                self.assertEqual(flow(step("echo ok", shell=shell))[1], {})
        found, _ = flow(step("echo ok", shell="bash t/wrap.sh {0}"), {"t/wrap.sh": ""})
        self.assertIn("t/wrap.sh", found.files)
        self.assertIn(WF, flow(step("print(1)", shell="python"))[1])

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

    def test_environment_keys_that_change_what_runs(self):
        for key in ("PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "ENV", "NODE_OPTIONS", "NODE_PATH"):
            for level in ("top", "job", "step"):
                with self.subTest(key=key, level=level):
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
                    _, refused = flow(doc)
                    self.assertIn("dynamic", refused.get(WF, ""))

    def test_the_last_setup_python_decides_and_python_reached_through_files(self):
        later = SETUP + SETUP.replace("3.12", "3.13")
        self.assertIn("setup-python", flow(step("python t.py"), {"t.py": ""}, steps_prefix=later)[1][WF])
        more = {"t/a.sh": "python t/x.py\n", "t/x.py": "", "t/tool": File("100755", b"#!/usr/bin/env python3\n")}
        self.assertIn("setup-python", flow(step("sh t/a.sh"), more, steps_prefix="")[1][WF])
        self.assertIn("setup-python", flow(step("./t/tool"), more, steps_prefix="")[1][WF])
        self.assertEqual(flow(step("sh t/a.sh"), more)[1], {})

    def test_a_shell_file_read_once_still_counts_for_each_job(self):
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n" + SETUP +
               "      - run: sh t/a.sh\n  b:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: sh t/a.sh\n")
        _, refused = flow(doc, {"t/a.sh": "python t/x.py\n", "t/x.py": ""})
        self.assertIn("job b: runs Python", refused[WF])
        self.assertNotIn("job a: runs Python", refused[WF])

    def test_a_job_that_runs_python_sets_up_the_pinned_one_first(self):
        more = {"t.py": ""}
        _, refused = flow(step("python t.py"), more)
        self.assertEqual(refused, {})
        _, refused = flow(step("python t.py"), more, steps_prefix="")
        self.assertIn("setup-python", refused[WF])
        other = SETUP.replace("3.12", "3.13")
        _, refused = flow(step("python t.py"), more, steps_prefix=other)
        self.assertIn("setup-python", refused[WF])
        _, refused = flow(step("python t.py") + SETUP, more, steps_prefix="")
        self.assertIn("setup-python", refused[WF])
        _, refused = flow(step("echo ok"), more, steps_prefix="")
        self.assertEqual(refused, {})


class ScriptTests(unittest.TestCase):
    def joins(self, text, more, want):
        found, refused = flow(step(text), more)
        self.assertIn(want, found.files, refused)
        return found, refused

    def refuses(self, text, more=None, where=WF):
        _, refused = flow(step(text), more or {})
        self.assertIn(where, refused)
        return refused[where]

    def test_each_extension(self):
        for ext in (".py", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".psd1", ".js", ".mjs", ".cjs", ".ts", ".bat",
                    ".cmd", ".dart", ".rb", ".pl"):
            with self.subTest(ext=ext):
                found, _ = flow(step(f"tool t/x{ext} --go"), {f"t/x{ext}": ""})
                self.assertIn(f"t/x{ext}", found.files)

    def test_an_executable_with_a_shell_line_is_read_and_one_with_python_parsed(self):
        more = {"t/deploy": File("100755", b"#!/bin/sh\nsh t/helper.sh\n"), "t/helper.sh": ""}
        found, _ = self.joins("./t/deploy", more, "t/deploy")
        self.assertIn("t/helper.sh", found.files)
        more = {"t/tool": File("100755", b"#!/usr/bin/env python3\nimport t2\n"), "t2.py": ""}
        found, _ = self.joins("./t/tool", more, "t/tool")
        self.assertIn("t2.py", found.files)

    def test_files_that_are_not_followed(self):
        for name, data in (("t/x.js", b"require('./y')"), ("t/x.psd1", b"@{}"), ("t/run", b"binary")):
            with self.subTest(name=name):
                mode = "100755" if name == "t/run" else "100644"
                _, refused = flow(step(f"node {name}" if name.endswith(".js") else f"tool {name}" if mode == "100644"
                                       else f"./{name}"), {name: File(mode, data)})
                self.assertIn("not followed", refused.get(name, ""))

    def test_the_word_after_an_interpreter(self):
        more = {"t/tool": "import json\n", "t/deploy": "", "t/a.py": ""}
        found, _ = self.joins("python t/tool", more, "t/tool")
        self.assertIn("not followed", flow(step("bash -e t/deploy"), more)[1].get("t/deploy", ""))
        self.assertIn("t/deploy", flow(step("bash -e t/deploy"), more)[0].files)
        for interp in ("python3.12", "python.exe", "./build/bin/python.exe", "/usr/bin/python3", "py"):
            with self.subTest(interp=interp):
                self.assertIn("t/a.py", flow(step(f"{interp} -B t/a.py"), more)[0].files)

    def test_words_in_awkward_places(self):
        more = {"t/a.py": "", "t/b.sh": "", "t/c.ps1": "", "t/env": "#!/bin/sh\n"}
        for text, want in (('echo "x=$(python t/a.py --go)" >> out', "t/a.py"), ("python t/a.py>out.json", "t/a.py"),
                           ("python t/a.py;sh t/b.sh", "t/b.sh"), ("python t/a.py;sh t/b.sh", "t/a.py"),
                           ("X=t/a.py", "t/a.py"), ("python 't/a.py'", "t/a.py"), (".\\t\\c.ps1 -Mode x", "t/c.ps1"),
                           ("python t/a.py \\\n  --go", "t/a.py"), ("pwsh -File t/c.ps1", "t/c.ps1"),
                           (". t/b.sh", "t/b.sh"), ("source t/b.sh", "t/b.sh"), (". t/env", "t/env"), ("source t/env", "t/env"), ("Import-Module t/c.ps1", "t/c.ps1")):
            with self.subTest(text=text, want=want):
                self.joins(text, more, want)

    def test_a_shebang_is_not_read_and_a_comment_is(self):
        more = {"t/a.sh": "#!/bin/sh\n  # wait for the service\nsh t/b.sh\n", "t/b.sh": ""}
        found, refused = flow(step("sh t/a.sh"), more)
        self.assertIn("t/b.sh", found.files)
        self.assertEqual(refused, {})
        self.assertIn("unresolved", self.refuses("# python t/missing.py\necho ok"))

    def test_a_comment_line_does_not_join_the_next(self):
        found, _ = flow(step("# docker run \\\nsh t/b.sh"), {"t/b.sh": ""})
        self.assertIn("t/b.sh", found.files)
        found, _ = flow(step("# note `\n./t/x.ps1"), {"t/x.ps1": ""})
        self.assertIn("t/x.ps1", found.files)

    def test_a_runner_inside_braces(self):
        for text in ("if ($x) { flutter test }", "f() { pytest; }", "try { npm run build } finally { }", "{pytest}"):
            with self.subTest(text=text):
                self.assertIn("runs repository files", self.refuses(text))

    def test_source_as_a_data_word(self):
        for text in ("check-source --source source --target x", "build.ps1 -SourceDirectory source -Out o"):
            with self.subTest(text=text):
                self.assertEqual(flow(step(text), {"build.ps1": ""})[1], {})
        self.assertIn("unresolved", self.refuses("source missing"))
        self.assertIn("unresolved", self.refuses("X=1 source missing"))

    def test_a_hash_line_with_a_quote_is_read(self):
        found, _ = flow(step('echo "text\n# not a comment"; sh t/b.sh'), {"t/b.sh": ""})
        self.assertIn("t/b.sh", found.files)

    def test_a_shebang_with_a_quote_is_not_read(self):
        more = {"t/a.sh": "#!/usr/bin/env bash 'x'\nsh t/b.sh\n", "t/b.sh": ""}
        found, refused = flow(step("sh t/a.sh"), more)
        self.assertIn("t/b.sh", found.files)
        self.assertEqual(refused, {})

    def test_a_later_hash_is_read(self):
        more = {"t/b.sh": ""}
        for text in ('echo "# Title" && sh t/b.sh', 'echo "Step # 2"; sh t/b.sh', "echo ok # sh t/b.sh"):
            with self.subTest(text=text):
                self.assertIn("t/b.sh", flow(step(text), more)[0].files)
        found, _ = flow(step("cmd /c t\\a.cmd"), {"t/a.cmd": "# call t\\b.bat\n", "t/b.bat": ""})
        self.assertIn("t/b.bat", found.files)
        found, _ = flow(step("# call t/b.bat", shell="cmd"), {"t/b.bat": ""})
        self.assertIn("t/b.bat", found.files)

    def test_a_sourced_file_anywhere(self):
        more = {"t/env": "#!/bin/sh\n", "t/cleanup": "#!/bin/sh\n"}
        for text, want in (("X=1 source t/env", "t/env"), ("trap '. t/cleanup' EXIT", "t/cleanup"),
                           ("X=1 . t/env", "t/env")):
            with self.subTest(text=text):
                found, refused = flow(step(text), more)
                self.assertIn(want, found.files)
                self.assertEqual(refused, {})
        self.assertEqual(flow(step("pip install . --no-deps"))[1], {})

    def test_a_case_difference_on_an_executable(self):
        self.assertIn("case", self.refuses("./T/Deploy", {"t/deploy": File("100755", b"#!/bin/sh\n")}))

    def test_environment_names_in_the_text(self):
        for text in ("export PYTHONPATH=vendor", "BASH_ENV=t/e bash -c 'echo ok'", "NODE_OPTIONS=--require=x node",
                     "$env:PYTHONPATH = 'vendor'"):
            with self.subTest(text=text):
                self.refuses(text)
        self.assertEqual(flow(step("echo $ENV:RUNNER_TEMP"))[1], {})

    def test_runners_after_assignments_and_wrappers(self):
        for text in ("CI=1 pytest", "sudo pytest", "sudo -u ci pytest", "exec pytest", "env X=1 pytest", "time pytest",
                     "nice -n 5 pytest", "timeout 600 flutter test", "nohup pytest", "command pytest",
                     "npm --prefix extension run build", "PYTHONUTF8=1 npm run build"):
            with self.subTest(text=text):
                self.assertIn("runs repository files", self.refuses(text))

    def test_a_data_path_ending_in_python_is_not_an_interpreter(self):
        found, refused = flow(step("tool provision --output build/wheels/python"))
        self.assertEqual(refused, {})
        found, _ = flow(step("if /usr/bin/bash t/deploy; then echo ok; fi"), {"t/deploy": "#!/bin/sh\n"})
        self.assertIn("t/deploy", found.files)

    def test_case_that_differs_from_the_tree(self):
        self.assertIn("case", self.refuses("python T/A.PY", {"t/a.py": ""}))

    def test_unresolved_words(self):
        for text in ("python $SCRIPT", "sh t/%x%.sh", "python t/{a}.py", "python t/missing.py", "tool t/missing.sh",
                     "cat t/a.sh | sh", "bash"):
            with self.subTest(text=text):
                self.assertIn("unresolved", self.refuses(text, {"t/a.sh": ""}))

    def test_changes_of_folder_and_of_the_job_environment(self):
        for text in ("cd t && sh a.sh", "pushd t", "popd", "chdir t", "Set-Location t", "Push-Location t",
                     "Pop-Location", "sl t", 'echo "X=1" >> "$GITHUB_ENV"', 'echo t >> $GITHUB_PATH',
                     'Add-Content $env:GITHUB_ENV "X=1"'):
            with self.subTest(text=text):
                self.refuses(text, {"t/a.sh": ""})

    def test_inline_python(self):
        more = {"helper.py": ""}
        found, _ = self.joins('python -c "import helper"', more, "helper.py")
        found, _ = self.joins("python3 - <<'PY'\nimport helper\nPY", more, "helper.py")
        found, _ = self.joins("python3 - <<PY\nimport json\nimport helper\nPY", more, "helper.py")
        found, _ = self.joins('python -c "import json, \\\nhelper"', more, "helper.py")
        self.assertIn("unresolved", self.refuses('python -c "$CODE"'))
        self.assertIn("outside the tree", self.refuses('python -c "import yaml"'))

    def test_a_shell_reads_its_c_text(self):
        self.joins('bash -c "sh t/b.sh"', {"t/b.sh": ""}, "t/b.sh")

    def test_modules(self):
        more = {"pkg/__init__.py": "", "pkg/tool.py": "", "app/__init__.py": "", "app/__main__.py": "", "ns/tool.py": ""}
        found, _ = self.joins("python -m pkg.tool", more, "pkg/tool.py")
        self.assertIn("pkg/__init__.py", found.files)
        self.joins("python -m app", more, "app/__main__.py")
        self.assertIn("namespace", self.refuses("python -m ns.tool", more))
        self.assertIn("__main__", self.refuses("python -m pkg", more))
        found, refused = flow(step("python -m pip install x"))
        self.assertEqual(refused, {})

    def test_runners_are_refused_and_builds_pass(self):
        for text in ("pytest tests", "python -m pytest", "python -m unittest", "go test ./...", "go run ./cmd/x",
                     "cargo test", "cargo run", "flutter test", "dart test", "dart run tool/x.dart", "npm test",
                     "npm run build", "npx tsc", "yarn build", "pnpm build"):
            with self.subTest(text=text):
                self.assertIn("runs repository files", self.refuses(text))
        for text in ("pip install .", "npm ci", "go build ./...", "cargo build --release", "flutter build apk"):
            with self.subTest(text=text):
                self.assertEqual(flow(step(text))[1], {})

    def test_a_data_file_named_after_a_flag_does_not_join(self):
        found, refused = flow(step("tool --pins packaging/pins.toml --out x.json"), {"packaging/pins.toml": ""})
        self.assertNotIn("packaging/pins.toml", found.files)
        self.assertEqual(refused, {})

    def test_words_that_start_a_command(self):
        more = {"tools/run.txt": "x"}
        for text in ("return tools/run.txt", "$o = tools/run.txt", "@tools/run.txt", "call tools/run.txt",
                     "iex tools/run.txt", "Invoke-Expression tools/run.txt", "eval tools/run.txt",
                     "trap 'tools/run.txt' EXIT", "echo then tools/run.txt"):
            for shell in ("bash", "pwsh", "cmd", "t/wrap.sh {0}"):
                with self.subTest(text=text, shell=shell):
                    found, _ = flow(step(text, shell=shell), {**more, "t/wrap.sh": ""})
                    self.assertIn("tools/run.txt", found.files)
        found, refused = flow(step("tool tools/run.txt"), more)
        self.assertNotIn("tools/run.txt", found.files)

    def test_a_runner_wherever_it_stands(self):
        for text in ("py.test", "return pytest -q", "find . -exec pytest {} +", "npm t", "@pytest",
                     "$out = pytest -q", "eval pytest -q", "echo make", "call pytest", "npm run-script x",
                     "trap 'pytest' EXIT", "pip install pytest", "iex 'pytest -q'", "npm tst",
                     "if exist x pytest", "bash -c pytest"):
            with self.subTest(text=text):
                self.assertIn("runs repository files", self.refuses(text))

    def test_words_without_their_escapes(self):
        for text, shell in (("ma\\ke test", "bash"), ('ma""ke test', "bash"), ("'py'test", "bash"),
                            ("$'pytest' -q", "bash"), ('$"pytest" -q', "bash"), ("ma^ke test", "cmd")):
            with self.subTest(text=text):
                _, refused = flow(step(text, shell=shell))
                self.assertIn("runs repository files", refused.get(WF, ""))
        found, refused = flow(step(".\\t\\c.ps1 -Mode x"), {"t/c.ps1": ""})
        self.assertIn("t/c.ps1", found.files)
        self.assertEqual(refused, {})

    def test_an_interpreter_path_anywhere_in_its_command(self):
        more = {"tools/__init__.py": "", "tools/release.py": "", "t/deploy": "echo ok\n"}
        for text in ("sudo /usr/bin/python3 -m tools.release", "timeout 60 .venv/bin/python -m tools.release",
                     "sudo /usr/bin/python3 -mtools.release", "sudo /usr/bin/python3 -Bm tools.release",
                     "python -mtools.release", "python -Bm tools.release"):
            with self.subTest(text=text):
                self.assertIn("tools/release.py", flow(step(text), more)[0].files)
        self.assertIn("t/deploy", flow(step("sudo /bin/bash t/deploy"), more)[0].files)
        self.assertIn("runs repository files", self.refuses("python -mpytest t/test_x.py"))
        self.assertEqual(flow(step("tool --python /usr/bin/python3"))[1], {})
        self.assertEqual(flow(step("tool --python /usr/bin/python3 --out x"))[1], {})

    def test_a_body_read_in_its_place_refuses_nothing_more(self):
        for text in ('python -c "import helper"', "python3 - <<'PYEOF'\nimport helper\nPYEOF", "bash -c 'sh t/b.sh'"):
            with self.subTest(text=text):
                self.assertEqual(flow(step(text), {"helper.py": "", "t/b.sh": ""})[1], {})

    def test_a_sourced_data_file_anywhere_in_its_command(self):
        found, refused = flow(step("sudo . t/env.txt"), {"t/env.txt": "echo ok\n"})
        self.assertIn("t/env.txt", found.files)

    def test_the_enclosing_shell_after_a_body(self):
        self.assertEqual(flow(step("pwsh -c 'echo x'\ny -c '<# a'"))[1], {})

    def test_a_command_starts_after_a_lone_carriage_return_and_a_quote(self):
        more = {"t/x.ps1": "echo a\rtools/run.txt\n", "tools/run.txt": "x"}
        self.assertIn("tools/run.txt", flow(step("pwsh -File t/x.ps1"), more)[0].files)
        for text in ("$'tools/run.txt'", '$"tools/run.txt"', "echo THEN tools/run.txt"):
            with self.subTest(text=text):
                self.assertIn("tools/run.txt", flow(step(text), {"tools/run.txt": "x"})[0].files)

    def test_an_end_word_is_read_as_a_line(self):
        self.assertIn("reads standard input", self.refuses("python3 - <<'PY'\nimport helper\nPY", {"helper.py": ""}))
        job = "# python - <<QQ\n\"\"\" \"\ncat t/feed.txt | bash\n\" \"\"\"\nQQ\n"
        _, refused = flow(step("sh t/job.sh"), {"t/job.sh": job, "t/feed.txt": "x"})
        self.assertIn("reads standard input", refused.get("t/job.sh", ""))
        for text in ("cat t/feed.txt | {\n# <<sh\ntrue\nsh\n}", "echo \"\n<<zsh\n\"\nzsh"):
            with self.subTest(text=text):
                self.assertIn("reads standard input", self.refuses(text, {"t/feed.txt": "x"}))

    def test_python_reading_standard_input_without_its_body(self):
        self.assertIn("inline Python", self.refuses("python - < t/feed.txt", {"t/feed.txt": "x"}))
        self.assertIn("inline Python", self.refuses("python3 - <<A\\ B\nimport helper\nA B", {"helper.py": ""}))
        self.assertIn("inline Python", self.refuses("python3 - <<EOT\npython3 - 1\nEOT"))
        # Inside a body fed to cat, the cut-out reading matched the body, not the -c text in it.
        self.assertIn("inline Python", self.refuses("cat <<EOT\npython -c 'import helper'\nEOT", {"helper.py": ""}))
        self.assertEqual(flow(step("python -c 'import helper'"), {"helper.py": ""})[1], {})
        after = "cat <<EOT\none\ntwo\nEOT\necho <<END x\nthree\nEND\npython -c 'import helper'"
        self.assertEqual(flow(step(after), {"helper.py": ""})[1], {})
        before = "python -c 'import helper'\ncat <<EOT\none\nEOT"
        self.assertEqual(flow(step(before), {"helper.py": ""})[1], {})

    def test_python_reads_its_body_only_when_the_body_comes_right_after_the_dash(self):
        for text in ('cat t/in.txt | python3 - "<<Q "\nx = 1', "python3 - 2>err.txt <<PYEOF\nx = 1\nPYEOF"):
            with self.subTest(text=text):
                self.assertIn("inline Python", self.refuses(text, {"t/in.txt": "x"}))
        for text in ("python3 - <<'PYEOF'\nx = 1\nPYEOF", "python3 -<<PYEOF\nx = 1\nPYEOF",
                     "python3 -\t<<-PYEOF\nx = 1\n\tPYEOF"):
            with self.subTest(text=text):
                self.assertEqual(flow(step(text))[1], {})
        self.assertEqual(flow(step("python3 - <<EOT\nx = 1\nEOT"))[1], {})

    def test_a_word_without_its_escapes_names_a_file_or_is_refused(self):
        self.assertIn("unresolved", self.refuses("s''h $RUN"))
        found, refused = flow(step(".\\t\\c.ps1 -Mode x"), {"t/c.ps1": ""})
        self.assertEqual(refused, {})

    def test_the_word_and_the_end_of_a_body(self):
        more = {"tools/__init__.py": "", "tools/release.py": ""}
        for text in ("python3 - <<'K L'\nimport tools.release\nK L", "python3 - <<'K;L'\nimport tools.release\nK;L",
                     "python3 - <<K-L\nK\nimport tools.release\nK-L",
                     "python3 - <<EOT\nEOT=1\nEOT \nimport tools.release\nEOT",
                     "python3 - <<-EOT\nimport tools.release\n\tEOT", "python3 - <<\"EOT\" | tee out\nimport tools.release\nEOT"):
            with self.subTest(text=text):
                found, refused = flow(step(text), more)
                self.assertIn("tools/release.py", found.files)
                self.assertNotIn("inline Python", refused.get(WF, ""))
        for text in ("python3 - <<$E\nimport tools.release\n$E", "python3 - <<'EOT\nimport tools.release\nEOT",
                     "python3 - <<E`x`\nimport tools.release\nE`x`"):
            with self.subTest(text=text):
                self.assertIn("inline Python", self.refuses(text, more))

    def test_where_the_word_and_the_body_of_a_heredoc_end(self):
        more = {"tools/__init__.py": "", "tools/release.py": ""}
        for text in ("python3 - <<'K'L\nK\nimport tools.release\nKL",
                     "cat <<A; python3 - <<B\n)\nA\nimport tools.release\nB"):
            with self.subTest(text=text):
                self.assertIn("tools/release.py", flow(step(text), more)[0].files)
        _, refused = flow(step("python3 - <<EOT; echo done\nimport tools.release\nEOT\n)"), more)
        self.assertNotIn("does not parse", refused.get(WF, ""))
        self.assertIn("does not parse", self.refuses("python3 - <<EOT\nimport tools.release\n\tEOT\n)", more))
        for text in ("python3 - <<<'import helper'", "python3 - <<'EOT\nimport helper\nEOT'\nx\nEOT"):
            with self.subTest(text=text):
                self.assertIn("inline Python", self.refuses(text, {"helper.py": ""}))

    def test_a_long_run_of_continued_lines_within_the_bound(self):
        self.assertEqual(flow(step(("echo " + "a" * 33 + " \\\n") * 50 + "echo ok"))[1], {})
        _, refused = flow(step(("echo " + "a" * 33 + " \\\n") * 80 + "echo ok"))
        self.assertIn("too many continued lines", refused.get(WF, ""))

    def test_the_lines_joined_every_way_are_bounded(self):
        _, refused = flow(step("echo \\\n" * 3000 + "echo ok"))
        self.assertIn("too many continued lines", refused.get(WF, ""))

    def test_a_file_of_the_tree_run_as_a_command(self):
        more = {"t/deploy": "echo ok\n", "run": "#!/bin/sh\necho ok\n"}
        for text in ("./t/deploy", "sudo ./t/deploy", "chmod +x t/deploy && ./t/deploy", "sudo t/deploy",
                     "env t/deploy", "bash -c t/deploy", "t/deploy"):
            with self.subTest(text=text):
                found, refused = flow(step(text), more)
                self.assertIn("t/deploy", found.files)
                self.assertIn("not followed", refused.get("t/deploy", ""))
        self.assertIn("run", flow(step("tool run"), more)[0].files)
        self.assertNotIn("t/deploy", flow(step("tool deploy"), more)[0].files)
        found, _ = flow(step("sudo ./tools/run.txt"), {"tools/run.txt": "x"})
        self.assertIn("tools/run.txt", found.files)
        found, _ = flow(step("tool t/run.bin"), {"t/run.bin": File("100755", b"x")})
        self.assertIn("t/run.bin", found.files)

    def test_a_command_named_without_its_windows_extension(self):
        more = {"t/tool.cmd": "echo ok\n", "t/build.ps1": "echo ok\n"}
        for text, shell, want in (("t\\tool", "cmd", "t/tool.cmd"), ("call t\\tool", "cmd", "t/tool.cmd"),
                                  (".\\t\\build", "pwsh", "t/build.ps1")):
            with self.subTest(text=text):
                self.assertIn(want, flow(step(text, shell=shell), more)[0].files)
        found, _ = flow(step("t\\tool", shell="cmd"), {**more, "t/tool": "#!/bin/sh\necho ok\n"})
        self.assertIn("t/tool.cmd", found.files)
        self.assertIn("t/tool", found.files)
        self.assertIn("unresolved", self.refuses("npx.cmd foo"))

    def test_a_shell_file_of_the_closure_is_read_from_its_folder(self):
        more = {"t/a.sh": "sh b.sh\n", "t/b.sh": "", "b.sh": ""}
        found, _ = flow(step("sh a.sh", working_directory="t"), more)
        self.assertIn("t/b.sh", found.files)
        doc = ("on: workflow_dispatch\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n"
               "      - run: sh t/a.sh\n      - run: sh a.sh\n        working-directory: t\n")
        _, refused = flow(doc, more)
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

    def test_writes_to_the_import_path(self):
        for text in ("import sys\nsys.path.insert(0, 'x')\n", "import sys\nsys.path.append('x')\n",
                     "import sys\nsys.path.extend(['x'])\n", "import sys\nsys.path[0:0] = ['x']\n",
                     "import sys\nsys.path = ['x']\n", "import sys as s\ns.path.insert(0, 'x')\n",
                     "from sys import path\npath.insert(0, 'x')\n"):
            with self.subTest(text=text):
                self.assertIn("dynamic", py({"m.py": text})[1]["m.py"])
        self.assertEqual(py({"m.py": "import sys\nprint(sys.path)\n"})[1], {})


class ProcessTests(unittest.TestCase):
    def refused(self, text, more=None):
        return py({"m.py": text, **(more or {})})[1].get("m.py", "")

    def test_a_tool_by_literal_passes(self):
        for text in ("import subprocess\nsubprocess.run(['git', 'log'])\n",
                     "from subprocess import run\nrun(['git', 'log'], check=True)\n",
                     "import subprocess as sp\nsp.run(['git', 'log'])\n",
                     "import os\nos.system('git log')\n"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), "")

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
                          ("import subprocess\nsubprocess.run(['env', 'python', 'tools/y.py'])\n", "runs a repository file"),
                          ("import subprocess\nsubprocess.run(['cmd', '/c', 'scripts\\\\x.bat'])\n", "runs a repository file"),
                          ("import subprocess\nsubprocess.run(['bash', '-c', './tools/x.sh --go'])\n", "runs a repository file"),
                          ("import os\nos.system('sh tools/x.sh')\n", "runs a repository file")):
            with self.subTest(text=text):
                self.assertIn(why, self.refused(text, more))

    def test_every_argument_of_exec_and_spawn(self):
        more = {"scripts/deploy": File("100755", b"#!/bin/sh\n")}
        for text in ("import os\nos.execlp('env', 'env', 'sh', 'scripts/deploy')\n",
                     "import os\nos.spawnlp(os.P_WAIT, 'nice', 'nice', 'scripts/deploy')\n",
                     "import os, sys\nos.execv('/usr/bin/env', sys.argv)\n"):
            with self.subTest(text=text):
                self.assertTrue(self.refused(text, more))

    def test_an_executable_keyword(self):
        self.assertIn("unresolved", self.refused("import subprocess\nsubprocess.run(['x'], executable='scripts/deploy')\n"))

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

    def cli(self, files, base=None, owners_text=None, version=PIN, errors=None):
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
                                                    "set_one_code": {"r": ["verify/"]}, "python": version}))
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


if __name__ == "__main__":
    unittest.main()
