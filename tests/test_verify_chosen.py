"""Which blobs of a considered tree the fetch job reads: the rule's rows one by one, and its coverage of
what the closure and the comparison read, with files that note each read of their bytes."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.github_from_git import Clone, GitHubFromGit
from tests.set_one import full_constants
from tests.support import discard
from tests.test_verify_compare import BOOK, DOCS, REL, REL_TEXT, RUNBOOK, TREE, FakeFacts, constants, files

from verify import closure
from verify.cells import blob as git_blob
from verify.closure import File, check
from verify.compare import compare
from verify.fetch import chosen
from verify.record import NotFetched, Recorder, read
from verify.registries import TABLE
from verify.replay import manifest

NAMES = {"vadgr-docs": "ORG/docs", "vadgr-skill": "ORG/skill", "vadgr": "ORG/vadgr"}
OWNER = full_constants(repositories=NAMES, set_one_code={"vadgr-skill": ["verify/", "SKILL.md"]},
                       policy_documents={"vadgr-docs": ["general/ENGINEERING.md", "AGENTS.md"], "vadgr": ["AGENTS.md"]})


class Watched(File):
    """A file that notes its path in `reads` each time its bytes are read. Equality and the hash read
    the fields directly, so comparing two files by mode and blob is no read."""

    def __getattribute__(self, name):
        if name == "data":
            object.__getattribute__(self, "_reads").add(object.__getattribute__(self, "_path"))
        return object.__getattribute__(self, name)

    def _fields(self) -> tuple:
        get = object.__getattribute__
        return get(self, "mode"), get(self, "blob"), get(self, "data")

    def __eq__(self, other):
        return isinstance(other, Watched) and self._fields() == other._fields()

    def __hash__(self):
        return hash(self._fields())


def watched(tree: dict, reads: set) -> dict:
    """The tree's files as Watched files, each with its git blob id."""
    out = {}
    for path, f in tree.items():
        one = Watched(f.mode, f.data, f.blob or (git_blob(f.data) if f.data is not None else None))
        object.__setattr__(one, "_path", path)
        object.__setattr__(one, "_reads", reads)
        out[path] = one
    return out


class ChosenTests(unittest.TestCase):
    def assertChosen(self, name: str, path: str, mode: str = "100644", expected: bool = True):
        self.assertEqual(chosen(name, path, mode, OWNER), expected, (name, path, mode))

    def test_github_code_owners_and_runbooks_in_every_repository(self):
        for name in NAMES:
            for path in (".github/workflows/ci.yml", ".github/CODEOWNERS", ".github/notes.txt", "CODEOWNERS",
                         "docs/CODEOWNERS", "E2E/0.5.0/e2e.md", "E2E/10.20.30/e2e.md"):
                self.assertChosen(name, path)
            for path in ("x/CODEOWNERS", "docs/x/CODEOWNERS", "E2E/0.5/e2e.md", "E2E/0.5.0/notes.md", ".githubx/a.yml",
                         "a/.github/x.yml", "README.md", "src/a.rs"):
                self.assertChosen(name, path, expected=False)

    def test_the_owners_documents_in_the_repository_they_name_and_no_other(self):
        for path in ("general/ENGINEERING.md", "AGENTS.md", "PLANS.md", "PROGRESS.md"):
            self.assertChosen("vadgr-docs", path)
            self.assertChosen("vadgr-skill", path, expected=False)
        self.assertChosen("vadgr", "AGENTS.md")
        for path in ("general/ENGINEERING.md", "PLANS.md", "PROGRESS.md"):
            self.assertChosen("vadgr", path, expected=False)

    def test_the_gate_registries_in_the_gate_repository_alone(self):
        moved = {p.replace(".py", ".data"): v for p, v in TABLE.items()}     # out of the runnable class
        with mock.patch.dict("verify.registries.TABLE", moved, clear=True):
            for path in moved:
                self.assertChosen("vadgr-skill", path)
                self.assertChosen("vadgr", path, expected=False)
                self.assertTrue(chosen("vadgr", path, "100644", {**OWNER, "gate_repository": "vadgr"}))

    def test_set_one_code_files_and_the_data_files_of_a_set_one_folder(self):
        for path in ("SKILL.md", "verify/schema.json", "verify/sub/data.bin"):
            self.assertChosen("vadgr-skill", path)
            self.assertChosen("vadgr", path, expected=False)
        for path in ("verify", "verifyx/a.json", "SKILL.md.bak", "x/SKILL.md"):
            self.assertChosen("vadgr-skill", path, expected=False)

    def test_the_runnable_class_by_ascii_lower_case_and_the_executable_mode(self):
        for name in NAMES:
            for path in ("tools/x.py", "TOOL.PS1", "a.Sh", "b.CMD", "c.mjs", "d.exe"):
                self.assertChosen(name, path)
            self.assertChosen(name, "scripts/deploy", "100755")
            for path in ("scripts/deploy", "x.pyc", "x.rs", "notes.txt", "x.py.txt", "x.pу"):
                self.assertChosen(name, path, expected=False)

    def test_an_evidence_path_is_never_chosen(self):
        for path, mode in (("e2e_evidence/x.py", "100644"), ("e2e_evidence/vadgr-0.5.0/run", "100755"),
                           ("e2e_evidence/.github/x.yml", "100644"), ("e2e_evidence/E2E/0.5.0/e2e.md", "100644")):
            self.assertChosen("vadgr-skill", path, mode, expected=False)
        self.assertChosen("vadgr-skill", "x/e2e_evidence/a.py")

    def test_a_link_is_chosen_only_by_its_path(self):
        for name, path in (("vadgr", ".github/link"), ("vadgr", "CODEOWNERS"), ("vadgr-skill", "SKILL.md"),
                           ("vadgr-skill", "verify/link"), ("vadgr-docs", "AGENTS.md"), ("vadgr", "E2E/1.0.0/e2e.md")):
            self.assertChosen(name, path, "120000")
        for path in ("tools/x.py", "x.sh", "tool"):
            self.assertChosen("vadgr", path, "120000", expected=False)

    def test_the_class_is_the_closures_own_objects(self):
        with mock.patch.object(closure, "RUNNABLE", (".rs",)):
            self.assertChosen("vadgr", "src/a.rs")
            self.assertChosen("vadgr", "tools/x.py", expected=False)
        with mock.patch.object(closure, "EXECUTABLE", "100644"):
            self.assertChosen("vadgr", "notes")
            self.assertChosen("vadgr", "scripts/deploy", "100755", expected=False)


SCRIPTS = REL_TEXT.replace("      - run: python verify/a.py\n",
                           "      - run: python verify/a.py\n      - run: bash tools/build.sh\n"
                           "      - run: ./scripts/deploy\n      - run: pwsh tools/x.PS1\n")
WIDE = {**TREE, REL: SCRIPTS, "tools/build.sh": "python tools/gen.py\n", "tools/gen.py": "import json\n",
        "tools/x.PS1": "Write-Output 1\n", "scripts/deploy": File("100755", b"#!/bin/sh\necho deploy\n", git_blob(b"#!/bin/sh\necho deploy\n")),
        "tools/notes.txt": "not read\n", "data/big.bin": b"\x00" * 64}


class CoverageTests(unittest.TestCase):
    def reads_of(self, repo: str, base: dict, head: dict, owner: dict) -> dict[str, set]:
        """Every path whose bytes `check` and `compare` read, per side."""
        reads = {"base": set(), "head": set()}
        old, new = watched(files(base), reads["base"]), watched(files(head), reads["head"])
        check(repo, new, old, owner, "owner", None)
        compare(repo, old, new, FakeFacts(released={"r": {"1.0.0"}}), "main", "abc", owner, "owner", None)
        for side, tree in (("base", old), ("head", new)):
            for path in reads[side]:
                with self.subTest(repo=repo, side=side, path=path):
                    self.assertTrue(chosen(repo, path, object.__getattribute__(tree[path], "mode"), owner))
        return reads

    def test_every_file_check_and_compare_read_is_chosen(self):
        owner = constants(script_tools=[])
        cases = (("r", TREE, TREE), ("r", TREE, {**TREE, "AGENTS.md": "# Rules\n\none\n", BOOK: RUNBOOK + "| A3 | x | y. | pass |\n"}),
                 ("docs", DOCS, DOCS), ("docs", DOCS, {**DOCS, "PLANS.md": DOCS["PLANS.md"] + "\nmore\n"}),
                 ("r", WIDE, WIDE), ("r", TREE, WIDE))
        read_any = set()
        for repo, base, head in cases:
            reads = self.reads_of(repo, base, head, owner)
            read_any |= reads["base"] | reads["head"]
        self.assertLessEqual({REL, "verify/a.py", ".github/CODEOWNERS", "AGENTS.md", BOOK, "PLANS.md", "PROGRESS.md",
                              "tools/build.sh", "tools/gen.py", "tools/x.PS1", "scripts/deploy"}, read_any)
        self.assertEqual(read_any & {"tools/notes.txt", "data/big.bin", "README.md"}, set())

    def replayed(self, tree: dict) -> dict:
        """The tree committed, fetched as the fetch job reads a tree, and replayed: a blob the rule does
        not choose has data None."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(discard, tmp)
        clone = Clone(tmp / "r")
        commit = clone.commit(tree)
        rec = Recorder(tmp / "store", GitHubFromGit({"o/r": (clone.path, "main")}))
        listed = rec.ask(f"repos/o/r/git/trees/{rec.ask(f'repos/o/r/git/commits/{commit}').body['tree']['sha']}?recursive=1")
        owner = constants(script_tools=["tool"])
        for entry in listed.body["tree"]:
            if entry["type"] == "blob" and chosen("r", entry["path"], entry["mode"], owner):
                rec.blob("o/r", entry["sha"])
        run = {"repository": "o/docs", "id": 1, "attempt": 1, "sha": commit, "started": "2026-12-08T00:00:00Z"}
        return manifest(read(tmp / "store", rec.close(run, commit)), "o/r", commit)

    def test_a_file_outside_the_class_that_a_step_reads_raises_not_fetched_and_prints_nothing(self):
        owner = constants(script_tools=["tool"])
        for run_line, more in (("sh build", {"build": "echo hi\n"}), ("tool requirements.lock", {"requirements.lock": "x==1\n"})):
            with self.subTest(run_line=run_line):
                text = REL_TEXT.replace("      - run: python verify/a.py\n", f"      - run: {run_line}\n")
                tree = self.replayed({**TREE, REL: text, **more})
                self.assertIsNone(tree[next(iter(more))].data)
                self.assertIsNotNone(tree[REL].data)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(NotFetched):
                        check("r", tree, tree, owner, "owner", None)
                    with self.assertRaises(NotFetched):
                        compare("r", tree, tree, FakeFacts(), "main", "abc", owner, "owner", None)
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))


if __name__ == "__main__":
    unittest.main()
