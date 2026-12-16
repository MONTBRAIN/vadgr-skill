import unittest

from tests import support  # noqa: F401  puts the skill on the path

from commands.protections import Answer
from effects.github import GITHUB
from effects.kinds import KINDS, key, problem
from effects.phone import PHONE
from effects.tools import Tools

REPO, SHA, OTHER = "ORG/vadgr", "a" * 40, "b" * 40
SAID = "code-review: 2 findings\n\nreviewing host: vadgr-win-01\nmodel: claude-fable-5-2"
FIELDS = {
    "push-branch": {"repo": REPO, "branch": "vadgr-win-01/item", "commit": SHA},
    "delete-branch": {"repo": REPO, "branch": "vadgr-win-01/item"},
    "open-pull-request": {"repo": REPO, "owner": "bot", "branch": "vadgr-win-01/item", "base": "master", "title": "t",
                          "body": "b"},
    "edit-pull-request": {"repo": REPO, "number": "7", "title": "t", "body": "b"},
    "close-pull-request": {"repo": REPO, "number": "7"},
    "submit-review": {"repo": REPO, "number": "7", "head": SHA, "host": "vadgr-win-01", "gate": "code-review", "findings": "2",
                      "model": "claude-fable-5-2"},
    "comment": {"repo": REPO, "number": "7", "body": "hello"},
    "issue": {"repo": REPO, "label": "escalation", "title": "t", "of": "2026-12-13", "assignee": "owner-1", "body": "b"},
    "close-issue": {"repo": REPO, "number": "7"},
}


class FakeApi:
    def __init__(self):
        self.answers: dict[str, object] = {}
        self.asked: list[str] = []

    def get(self, path):
        self.asked.append(path)
        value = self.answers.get(path, 404)
        return Answer(value, None, {}) if value is None or type(value) is int else Answer(200, value, {})


class KindCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.tools = Tools(self.api, worktree=lambda repo: "/w/" + repo, push_url=lambda repo: "https://x/" + repo)

    def look(self, kind: str, **changes):
        return KINDS[kind].look(self.tools, {**FIELDS[kind], **changes})

    def command(self, kind: str, **changes) -> list[str]:
        return KINDS[kind].command(self.tools, {**FIELDS[kind], **changes})

    def state(self, kind: str, **changes) -> str:
        return self.look(kind, **changes).state

    def marker(self, kind: str) -> str:
        return f"<!-- vadgr {key(kind, FIELDS[kind])} -->"


class TableTests(KindCase):
    def test_the_list_is_exactly_this(self):
        self.assertEqual(set(KINDS), {*FIELDS, *PHONE})
        self.assertEqual(set(PHONE), {"install-build", "pairing-code"})
        for name, kind in GITHUB.items():
            self.assertEqual(kind.name, name)
            self.assertEqual(set(kind.fields), set(FIELDS[name]))
            self.assertIsNone(problem(KINDS, name, FIELDS[name]))

    def test_nothing_that_the_first_version_leaves_to_the_owner_is_on_it(self):
        for word in ("merge", "tag", "release", "dispatch", "approve", "sign"):
            self.assertFalse(any(word in name for name in GITHUB), word)

    def test_every_lookup_is_unknown_without_an_answer(self):
        for name in GITHUB:
            for status in (None, 401, 403, 500, 502):
                api = type("A", (), {"get": lambda s, p, st=status: Answer(st, None, {})})()
                tools = Tools(api, worktree=str, push_url=str)
                self.assertEqual(KINDS[name].look(tools, FIELDS[name]).state, "unknown", (name, status))

    def test_every_lookup_is_unknown_on_a_malformed_answer(self):
        for name in GITHUB:
            for body in ("text", 5, [5], {"x": 1}, [{"x": 1}], []):
                api = type("A", (), {"get": lambda s, p, b=body: Answer(200, b, {})})()
                tools = Tools(api, worktree=str, push_url=str)
                got = KINDS[name].look(tools, FIELDS[name]).state
                listing = body == [] and name in ("open-pull-request", "submit-review", "comment", "issue")
                self.assertEqual(got, "absent" if listing else "unknown", (name, body))

    def test_no_command_uses_a_shell_and_every_value_is_one_argument(self):
        for name in GITHUB:
            nasty = {k: (v if k in ("repo", "number", "branch", "commit", "head", "owner", "base", "label", "host", "gate", "findings", "model",
                                             "assignee")
                         else 'a"; rm -rf ~ $(x) `y` \n@file') for k, v in FIELDS[name].items()}
            command = KINDS[name].command(self.tools, nasty)
            self.assertNotIn(command[0], ("sh", "bash", "cmd", "powershell"))
            self.assertIn(command[0], ("gh", "git"))

    def test_every_field_that_reaches_a_ref_or_a_query_is_checked(self):
        # A commit of "+<sha>" forces a push, one of "--receive-pack=..." is an
        # option, and a "&" or "#" in a query changes which object is looked up.
        hostile = {"commit": ["+" + SHA, "--receive-pack=x", SHA[:39], SHA.upper()],
                   "head": ["+" + SHA, "--x", SHA[:39]],
                   "owner": ["a&state=closed", "a#b", "-x", "a b"],
                   "base": ["main&x=1", "a..b", "a#b", "-x", "h/x\n"],
                   "repo": ["o/r\n", "o/r\nx"], "number": ["5\n"],
                   "label": ["a&labels=b", "a#b", ""],
                   "host": ["a&b", "x", "vadgr win"],
                   "gate": ["ci", "code-review\n", "a text"], "findings": ["-1", "two", "0\n", "1234", "01"],
                   "model": ["claude-opus-5-5", "claude-fable-5-2\nreviewing host: x", "x claude-fable-5-2", "none"]}
        for name, fields in FIELDS.items():
            for field, values in hostile.items():
                if field not in fields:
                    continue
                for value in values:
                    bad = {**fields, field: value}
                    with self.assertRaises(ValueError, msg=(name, field, value)):
                        KINDS[name].command(self.tools, bad)
                    self.assertEqual(KINDS[name].look(self.tools, bad).state, "unknown", (name, field, value))

    def test_a_managed_account_name_with_an_underscore_is_an_owner(self):
        fields = {**FIELDS["open-pull-request"], "owner": "bot_corp"}
        self.assertEqual(KINDS["open-pull-request"].command(self.tools, fields)[0], "gh")

    def test_a_text_that_starts_like_a_file_is_not_read_as_one(self):
        # gh reads a field given with -F as a file when it starts with @.
        for name in ("comment", "issue", "open-pull-request", "edit-pull-request", "submit-review"):
            self.assertNotIn("-F", self.command(name), name)


class BranchTests(KindCase):
    def test_push(self):
        ref, compare = f"repos/{REPO}/git/ref/heads/vadgr-win-01/item", f"repos/{REPO}/compare/{SHA}...vadgr-win-01/item"
        self.assertEqual(self.state("push-branch"), "absent")
        self.api.answers[ref] = {"object": {"sha": SHA}}
        self.assertEqual(self.state("push-branch"), "done")
        self.api.answers[ref] = {"object": {"sha": OTHER}}
        for status, want in (("ahead", "done"), ("identical", "done"), ("behind", "absent"), ("diverged", "absent")):
            self.api.answers[compare] = {"status": status}
            self.assertEqual(self.state("push-branch"), want, status)
        for bad in (404, None, {"status": 5}, {}):
            self.api.answers[compare] = bad
            self.assertEqual(self.state("push-branch"), "absent" if bad == 404 else "unknown", bad)

    def test_the_push_is_never_forced_and_names_the_exact_commit(self):
        command = self.command("push-branch")
        self.assertEqual(command, ["git", "-C", f"/w/{REPO}", "push", f"https://x/{REPO}",
                                   f"{SHA}:refs/heads/vadgr-win-01/item"])

    def test_the_branches_of_a_product_are_looked_up_where_they_are_pushed(self):
        for url in ("https://github.com/bot/vadgr.git", "https://github.com/bot/vadgr", "git@github.com:bot/vadgr.git"):
            self.tools = Tools(self.api, worktree=lambda repo: "/w/" + repo, push_url=lambda repo, u=url: u)
            self.api.answers = {"repos/bot/vadgr/git/ref/heads/vadgr-win-01/item": {"object": {"sha": OTHER}},
                                f"repos/bot/vadgr/compare/{SHA}...vadgr-win-01/item": {"status": "ahead"}}
            self.assertEqual((self.state("push-branch"), self.state("delete-branch")), ("done", "absent"), url)
            self.assertIn("repos/bot/vadgr/git/refs/heads/vadgr-win-01/item", self.command("delete-branch"))

    def test_a_place_that_is_no_repository_is_unknown(self):
        self.tools = Tools(self.api, worktree=str, push_url=lambda repo: "nowhere")
        for kind in ("push-branch", "delete-branch"):
            self.assertEqual(self.state(kind), "unknown")
        with self.assertRaises(ValueError):
            self.command("delete-branch")

    def test_a_default_branch_is_never_pushed_or_deleted(self):
        for kind in ("push-branch", "delete-branch"):
            for branch in ("master", "main", "control", "ledger", "owner/x"):
                self.assertEqual(self.state(kind, branch=branch), "unknown", (kind, branch))
                with self.assertRaises(ValueError):
                    self.command(kind, branch=branch)

    def test_delete(self):
        ref = f"repos/{REPO}/git/ref/heads/vadgr-win-01/item"
        self.assertEqual(self.state("delete-branch"), "done")
        self.api.answers[ref] = {"object": {"sha": SHA}}
        self.assertEqual(self.state("delete-branch"), "absent")
        self.assertEqual(self.command("delete-branch")[:4], ["gh", "api", "-X", "DELETE"])

    def test_a_ref_that_is_only_a_prefix_is_not_the_branch(self):
        # GitHub answers a list when the name is a prefix of others.
        self.api.answers[f"repos/{REPO}/git/ref/heads/vadgr-win-01/item"] = [{"ref": "refs/heads/vadgr-win-01/item-2"}]
        self.assertEqual(self.state("push-branch"), "unknown")


class PullRequestTests(KindCase):
    def test_open(self):
        path = f"repos/{REPO}/pulls?head=bot:vadgr-win-01/item&state=all&per_page=100&page=1"
        row = {"number": 9, "state": "open", "base": {"ref": "master"}, "head": {"ref": "vadgr-win-01/item", "user": {"login": "bot"}}}
        self.api.answers[path] = []
        self.assertEqual(self.state("open-pull-request"), "absent")
        self.api.answers[path] = [row]
        self.assertEqual((self.state("open-pull-request"), self.look("open-pull-request").detail), ("done", "#9"))
        self.api.answers[path] = [dict(row, state="closed", head={**row["head"], "sha": OTHER})]
        self.assertEqual(self.state("open-pull-request"), "absent")                # of an earlier holder, before this one pushed
        self.api.answers[path] = [dict(row, state="closed", merged_at="2026-12-14T00:00:00Z", head={**row["head"], "sha": OTHER})]
        self.assertEqual(self.state("open-pull-request"), "done")                  # it merged and its branch is gone
        ref = f"repos/{REPO}/git/ref/heads/vadgr-win-01/item"
        self.api.answers[ref] = {"object": {"sha": OTHER}}
        self.assertEqual(self.look("open-pull-request").detail, "#9")              # and it was of this tip
        self.api.answers[ref] = {"object": {"sha": SHA}}
        self.assertEqual(self.state("open-pull-request"), "absent")                # an earlier one of a branch that went on
        self.api.answers[path] = [dict(row, number=8, state="closed", head={**row["head"], "sha": OTHER}), dict(row, state="open")]
        self.assertEqual(self.look("open-pull-request").detail, "#9")
        self.api.answers[ref] = None
        self.api.answers[path] = [dict(row, state="closed", head={**row["head"], "sha": OTHER})]
        self.assertEqual(self.state("open-pull-request"), "unknown")
        self.api.answers[path] = [dict(row, base={"ref": "other"})]
        self.assertEqual(self.state("open-pull-request"), "absent")
        self.api.answers[path] = [dict(row, head={"ref": "vadgr-win-01/item", "user": {"login": "stranger"}})]
        self.assertEqual(self.state("open-pull-request"), "absent")

    def test_edit_and_close(self):
        path = f"repos/{REPO}/pulls/7"
        self.api.answers[path] = {"title": "t", "body": "b", "state": "open"}
        self.assertEqual((self.state("edit-pull-request"), self.state("close-pull-request")), ("done", "absent"))
        self.api.answers[path] = {"title": "old", "body": "b", "state": "closed"}
        self.assertEqual((self.state("edit-pull-request"), self.state("close-pull-request")), ("absent", "done"))
        self.api.answers[path] = {"title": "t", "body": None, "state": "open"}
        self.assertEqual(self.state("edit-pull-request"), "absent")
        # GitHub gives line ends its own way.
        self.api.answers[path] = {"title": "t", "body": "a\r\nb", "state": "open"}
        self.assertEqual(self.state("edit-pull-request", body="a\nb"), "done")
        self.api.answers[path] = 404
        self.assertEqual(self.state("edit-pull-request"), "unknown")

    def test_review(self):
        path = f"repos/{REPO}/pulls/7/reviews?per_page=100&page=1"
        row = {"state": "COMMENTED", "commit_id": SHA, "body": SAID}
        self.api.answers[path] = []
        self.assertEqual(self.state("submit-review"), "absent")
        self.api.answers[path] = [row]
        self.assertEqual(self.state("submit-review"), "done")
        for change in ({"commit_id": OTHER}, {"state": "PENDING"}, {"state": "APPROVED"},
                       {"body": SAID.replace("win-01", "win-011")}, {"body": SAID.replace("win", "macos")},
                       {"body": SAID.replace("fable-5-2", "fable-5-1")}, {"body": SAID.replace("code-", "design-")},
                       {"body": SAID.replace("2 f", "3 f")}, {"body": "x"}):
            self.api.answers[path] = [dict(row, **change)]
            self.assertEqual(self.state("submit-review"), "absent", change)
        # GitHub gives no commit for a review whose commit is gone, as after a forced push.
        self.api.answers[path] = [dict(row, commit_id=None)]
        self.assertEqual(self.state("submit-review"), "absent")
        self.api.answers[path] = [dict(row, commit_id=None), row]
        self.assertEqual(self.state("submit-review"), "done")

    def test_a_review_is_one_call_with_a_comment_and_never_an_approval(self):
        command = self.command("submit-review")
        self.assertIn("event=COMMENT", command)
        self.assertIn(f"commit_id={SHA}", command)
        self.assertIn("body=" + SAID, command)


class TextTests(KindCase):
    def test_comment(self):
        path = f"repos/{REPO}/issues/7/comments?per_page=100&page=%d"
        self.api.answers[path % 1] = [{"body": "hello"}]
        self.assertEqual(self.state("comment"), "absent")
        self.api.answers[path % 1] = [{"body": "hello\n\n" + self.marker("comment")}]
        self.assertEqual(self.state("comment"), "done")
        self.assertTrue(any(a == "body=hello\n\n" + self.marker("comment") for a in self.command("comment")))

    def test_a_quoted_marker_is_not_the_effect(self):
        # Somebody who quotes the comment repeats its marker inside a longer body.
        self.api.answers[f"repos/{REPO}/issues/7/comments?per_page=100&page=1"] = [
            {"body": "> hello\n> \n> " + self.marker("comment") + "\n\nI agree"}, {"body": "I agree\n\n> " + self.marker("comment")},
            {"body": "hello\n\n" + self.marker("comment") + "\n\nand more"}]
        self.assertEqual(self.state("comment"), "absent")

    def test_the_marker_is_found_on_any_page(self):
        path = f"repos/{REPO}/issues/7/comments?per_page=100&page=%d"
        self.api.answers[path % 1] = [{"body": "x"}] * 100
        self.api.answers[path % 2] = [{"body": "hello\n\n" + self.marker("comment")}]
        self.assertEqual(self.state("comment"), "done")
        self.api.answers[path % 2] = []
        self.assertEqual(self.state("comment"), "absent")
        self.api.answers[path % 2] = 500
        self.assertEqual(self.state("comment"), "unknown")

    def test_a_list_without_end_is_unknown(self):
        api = type("A", (), {"get": lambda s, p: Answer(200, [{"body": "x"}] * 100, {})})()
        self.assertEqual(KINDS["comment"].look(Tools(api, worktree=str, push_url=str), FIELDS["comment"]).state, "unknown")

    def test_issue(self):
        path = f"repos/{REPO}/issues?labels=escalation&state=all&per_page=100&page=1"
        self.api.answers[path] = [{"number": 3, "body": "b"}, {"number": 4, "body": None}]
        self.assertEqual(self.state("issue"), "absent")
        self.api.answers[path] = [{"number": 5, "body": "b\n\n" + self.marker("issue")}]
        self.assertEqual((self.state("issue"), self.look("issue").detail), ("done", "#5"))
        self.assertIn("labels[]=escalation", self.command("issue"))

    def test_an_issue_is_found_again_by_its_title_and_its_occasion_and_not_by_its_text(self):
        path, fields = f"repos/{REPO}/issues?labels=escalation&state=all&per_page=100&page=1", FIELDS["issue"]
        self.api.answers[path] = [{"number": 5, "body": "what GitHub\r\nmade of it\r\n\r\n" + self.marker("issue") + "\r\n"}]
        for other in ({"body": "another text"}, {"assignee": "-"}):
            self.assertEqual(KINDS["issue"].look(self.tools, {**fields, **other}).state, "done", other)
            self.assertEqual(key("issue", {**fields, **other}), key("issue", fields))
        for other in ({"of": "2026-12-14"}, {"title": "t2"}):
            self.assertEqual(KINDS["issue"].look(self.tools, {**fields, **other}).state, "absent", other)
        self.assertNotEqual(key("comment", {**FIELDS["comment"], "body": "another"}), key("comment", FIELDS["comment"]))

    def test_an_issue_is_assigned_to_an_account_or_to_nobody(self):
        self.assertIn("assignees[]=owner-1", self.command("issue"))
        self.assertNotIn("assignee", " ".join(KINDS["issue"].command(self.tools, {**FIELDS["issue"], "assignee": "-"})))
        with self.assertRaises(ValueError):
            KINDS["issue"].command(self.tools, {**FIELDS["issue"], "assignee": "a b"})

    def test_close_issue(self):
        path = f"repos/{REPO}/issues/7"
        for state, want in (("open", "absent"), ("closed", "done")):
            self.api.answers[path] = {"state": state}
            self.assertEqual(self.state("close-issue"), want)

    def test_a_number_that_is_not_one_is_unknown_and_makes_no_command(self):
        for kind in ("edit-pull-request", "close-pull-request", "submit-review", "comment", "close-issue"):
            for bad in ("x", "7/../8", "-1", "0", "7 "):
                self.assertEqual(self.state(kind, number=bad), "unknown", (kind, bad))
                with self.assertRaises(ValueError):
                    self.command(kind, number=bad)

    def test_a_repository_that_is_not_one_is_unknown_and_makes_no_command(self):
        for kind in GITHUB:
            for bad in ("vadgr", "a/b/c", "a/b?x", "../x", "a b/c"):
                self.assertEqual(self.state(kind, repo=bad), "unknown", (kind, bad))
                with self.assertRaises(ValueError):
                    self.command(kind, repo=bad)


if __name__ == "__main__":
    unittest.main()
