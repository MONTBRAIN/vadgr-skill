"""What a considered pull request is, and what its branch names: no token, no request."""

import ast
import unittest
from pathlib import Path

from verify import pulls
from verify.pulls import BRANCH, Pull, considered, evidence_commit, folder, kind, unreleased
from verify.records import ITEM_ID, Item

SKILL = Path(__file__).resolve().parents[1]
BOT = "vadgr-bot"
HEAD = "a" * 40
OTHER = "b" * 40
TIP = "c" * 40


def row(number=5, login=BOT, base="main", head=HEAD, ref="vadgr/4.2/x"):
    return {"number": number, "user": {"login": login}, "base": {"ref": base}, "head": {"ref": ref, "sha": head}}


def pull(ref, repo="ORG/vadgr", number=5, head=HEAD, order=0):
    return Pull(repo, number, head, ref, order)


class ConsideredTests(unittest.TestCase):
    def test_only_the_machine_accounts_pull_requests_to_the_base_are_kept_case_ignored(self):
        rows = [row(5, login="Vadgr-BOT"), row(6, login="someone"), row(7, base="other"), row(8, ref="vadgr/4.2/y")]
        self.assertEqual(considered(rows, BOT, "main"), [(5, HEAD, "vadgr/4.2/x"), (8, HEAD, "vadgr/4.2/y")])

    def test_a_kept_row_of_another_shape_raises(self):
        for change in ({"number": "5"}, {"number": 0}, {"number": True}, {"number": -1},
                       {"head": {"ref": "vadgr/4.2/x", "sha": HEAD[:39]}}, {"head": {"ref": 7, "sha": HEAD}},
                       {"head": {"sha": HEAD}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                considered([{**row(), **change}], BOT, "main")

    def test_a_strangers_row_of_another_shape_is_not_read(self):
        self.assertEqual(considered([{**row(login="someone"), "number": "5", "head": None}], BOT, "main"), [])
        self.assertEqual(considered([{"user": None, "base": None}], BOT, "main"), [])

    def test_the_head_repository_changes_nothing(self):
        fork = {**row(), "head": {"ref": "vadgr/4.2/x", "sha": HEAD, "repo": {"full_name": "fork/vadgr"}}}
        self.assertEqual(considered([fork], BOT, "main"), considered([row()], BOT, "main"))


class BranchTests(unittest.TestCase):
    def test_the_branch_bounds_the_digits_and_the_item_id(self):
        self.assertEqual(BRANCH.match("vadgr/4.2/x").groups(), ("4", "2", "x"))
        for ref in (f"vadgr/{'1' * 18}.{'2' * 18}/x", "vadgr/0.1/" + "a" * 100, "vadgr/1.1/a.b_c-d"):
            with self.subTest(ref=ref):
                self.assertIsNotNone(BRANCH.match(ref))
        for ref in (f"vadgr/{'1' * 19}.2/x", f"vadgr/1.{'2' * 19}/x", "vadgr/1.1/" + "a" * 101, "vadgr/\u0661.1/x",
                    "vadgr/1.\u0662/x", "vadgr/1.1/-x", "vadgr/1.1/x/y", "vadgr/1.1/x\n", "vadgr/1.1/", "Vadgr/1.1/x",
                    "vadgr/1/x", "host-01/x", "vadgr/1.1/\u00e9"):
            with self.subTest(ref=ref):
                self.assertIsNone(BRANCH.match(ref))

    def test_the_item_id_moved_to_the_records_and_the_host_reads_the_same_object(self):
        from gates import items
        self.assertIs(items.ITEM_ID, ITEM_ID)
        self.assertFalse(hasattr(items, "_ITEM"))
        self.assertEqual(ITEM_ID.pattern, r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")


class KindTests(unittest.TestCase):
    def test_each_row_of_the_kind_table(self):
        cases = [
            ("docs", "vadgr/4.2/design", ("design", 4, 2, None, None)),
            ("docs", "vadgr/4.2/x", ("evidence", 4, 2, "x", None)),
            ("docs", "vadgr/4.2/patch-vadgr-1.2.3", ("evidence", 4, 2, "patch-vadgr-1.2.3", None)),
            ("docs", "host-01/x", ("other", None, None, None, None)),
            ("product", "vadgr/4.2/patch-vadgr-1.2.3", ("patch", 4, 2, "patch-vadgr-1.2.3", "1.2.3")),
            ("product", "vadgr/4.2/patch-1.2.3", ("item", 4, 2, "patch-1.2.3", None)),
            ("product", "vadgr/4.2/patch-1.2", ("item", 4, 2, "patch-1.2", None)),
            ("product", "vadgr/4.2/design", ("item", 4, 2, "design", None)),
            ("product", "vadgr/4.2/x", ("item", 4, 2, "x", None)),
            ("product", "host-01/x", ("other", None, None, None, None)),
            ("skill", "vadgr/4.2/x", ("other", None, None, None, None)),
            ("skill", "vadgr/4.2/design", ("other", None, None, None, None)),
        ]
        for role, ref, want in cases:
            with self.subTest(role=role, ref=ref):
                self.assertEqual(kind(pull(ref), role), want)

    def test_a_branch_the_bound_refuses_is_other(self):
        for ref in (f"vadgr/{'1' * 19}.2/x", "vadgr/\u0661.1/x", "vadgr/1.1/" + "a" * 101):
            for role in ("docs", "product"):
                with self.subTest(ref=ref, role=role):
                    self.assertEqual(kind(pull(ref), role)[0], "other")

    def test_a_branch_not_in_its_canonical_form_is_other(self):
        """The host's owner merge takes only the exact name, so a leading zero names no iteration."""
        for ref in ("vadgr/04.2/x", "vadgr/4.02/x"):
            for role in ("docs", "product"):
                with self.subTest(ref=ref, role=role):
                    self.assertEqual(kind(pull(ref), role), ("other", None, None, None, None))
        self.assertEqual(kind(pull("vadgr/0.10/x"), "product"), ("item", 0, 10, "x", None))

    def test_an_unknown_role_raises(self):
        with self.assertRaises(ValueError):
            kind(pull("vadgr/4.2/x"), "products")


class EvidenceCommitTests(unittest.TestCase):
    PRODUCT = pull("vadgr/4.2/x", repo="ORG/vadgr", number=9)

    def docs(self, ref, number=3, head=OTHER):
        return pull(ref, repo="ORG/docs", number=number, head=head)

    def test_one_open_evidence_pull_request_gives_its_head(self):
        self.assertEqual(evidence_commit(self.PRODUCT, [self.docs("vadgr/4.2/x")], TIP), (OTHER, 3))

    def test_none_gives_the_documents_tip(self):
        self.assertEqual(evidence_commit(self.PRODUCT, [], TIP), (TIP, None))
        self.assertEqual(evidence_commit(self.PRODUCT, [self.docs("vadgr/4.2/y")], TIP), (TIP, None))

    def test_two_are_refused(self):
        got = evidence_commit(self.PRODUCT, [self.docs("vadgr/4.2/x", 3), self.docs("vadgr/4.2/x", 4, HEAD)], TIP)
        self.assertEqual(got, "two open evidence pull requests on the branch")

    def test_a_branch_that_is_no_evidence_is_not_seen(self):
        design = pull("vadgr/4.2/design", repo="ORG/vadgr")
        self.assertEqual(evidence_commit(design, [self.docs("vadgr/4.2/design")], TIP), (TIP, None))
        host = pull("host-01/x", repo="ORG/vadgr")
        self.assertEqual(evidence_commit(host, [self.docs("host-01/x")], TIP), (TIP, None))

    def test_the_branch_is_compared_exactly(self):
        for ref in ("vadgr/4.2/X", "vadgr/4.2/x/", "vadgr/04.2/x"):
            with self.subTest(ref=ref):
                self.assertEqual(evidence_commit(self.PRODUCT, [self.docs(ref)], TIP), (TIP, None))

    def test_a_documents_pull_request_of_another_author_is_never_considered(self):
        rows = [row(3, login="someone", head=OTHER, ref="vadgr/4.2/x", base="main")]
        docs_open = [pull(ref, "ORG/docs", n, h, i) for i, (n, h, ref) in enumerate(considered(rows, BOT, "main"))]
        self.assertEqual(evidence_commit(self.PRODUCT, docs_open, TIP), (TIP, None))


class FolderTests(unittest.TestCase):
    def test_the_folder_is_the_hosts(self):
        item = Item("x", 1, "ready", HEAD, "proving", "", 4, 2, "ORG/vadgr", "0.7.0")
        self.assertEqual(folder(item), "e2e_evidence/vadgr-0.7.0/")


class UnreleasedTests(unittest.TestCase):
    @staticmethod
    def merge(number, ref="vadgr/4.2/x", sha=None, base="main", merged="2026-12-08T00:00:00Z"):
        return {"number": number, "head": {"ref": ref}, "base": {"ref": base}, "merged_at": merged, "merge_commit_sha": sha or f"{number:040x}"}

    def test_the_merges_of_items_and_patches_that_the_tag_does_not_hold(self):
        rows = [self.merge(9, "vadgr/4.2/patch-vadgr-0.7.1"), self.merge(7), self.merge(5, sha="b" * 40), self.merge(4, base="other"),
                self.merge(3, merged=None), self.merge(2, "vadgr-win-01/fix"), self.merge(1, "vadgr/04.2/x")]
        self.assertEqual([r["number"] for r in unreleased(rows, "main", lambda sha: sha == "b" * 40)], [7, 9])

    def test_the_tag_is_asked_of_no_other_merge(self):
        asked = []
        unreleased([self.merge(2, "fix"), self.merge(3)], "main", lambda sha: asked.append(sha) or True)
        self.assertEqual(asked, [f"{3:040x}"])

    def test_a_merge_with_no_commit_is_an_error(self):
        with self.assertRaises(ValueError):
            unreleased([{**self.merge(3), "merge_commit_sha": None}], "main", lambda sha: True)


class PureTests(unittest.TestCase):
    def test_the_module_imports_only_the_standard_library_and_verify(self):
        tree = ast.parse((SKILL / "verify" / "pulls.py").read_text(encoding="utf-8"))
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        self.assertLessEqual(names, {"__future__", "re", "dataclasses", "typing", "verify", "oracle"})
        modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        self.assertNotIn("verify.api", modules)
        self.assertNotIn("subprocess", names)
        self.assertTrue(hasattr(pulls, "Kind"))


if __name__ == "__main__":
    unittest.main()
