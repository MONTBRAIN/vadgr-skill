"""A lesson is closed only when it is encoded where it is enforced: a change on the default
branch of the documents, of the skill repository or of a product that changes the file of the
test, the check, the policy or the step."""

import contextlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.support import git
from tests.test_effects_run import REPO
from tests.test_gates_plan import DOCS, TOKEN, PlanCase

from gates import lessons

SETTINGS = {"schema": 1, "owner": "TheOwner", "docs": DOCS, "store": "ORG/store", "skill": "ORG/skill", "products": [REPO],
            "recorded": {k: "2026-12-01" for k in ("bypass_actors", "collaborators", "members_cannot_create",
                                                    "fork_workflows_read_only", "store_actions_off", "secretless_trusts",
                                                    "tailnet_copy_rule", "tailnet_host_policy", "agent_login_connectors_off")}}


class LessonCase(PlanCase):
    noted = None                # the date of the last lesson's record
    def setUp(self):
        super().setUp()
        self.owner_writes("authority/settings.json", json.dumps(SETTINGS), "settings")

    def run_it(self, *argv) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = lessons.main([*argv, "--nonce", self.nonce, "--token", TOKEN, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def lesson(self, text="the phone driver left an ADB server running") -> str:
        code, got = self.run_it("add", "--observation", text)
        self.assertEqual((code, got["result"]), (0, "done"), got)
        # A commit of the test is dated after this record, not by the machine's clock, whose step
        # back would date it before the lesson.
        self.noted = min(r.at for r in self.mine.records(self.mine.host_id)
                         if r.kind == "lesson" and r.body.get("lesson") == got["lesson"])
        return got["lesson"]

    def merged(self, seed, remote, files: dict, message="test: x", when=None) -> str:
        """A change on the default branch of a repository, as its merge leaves it, dated a second
        after the last lesson unless `when` is given."""
        if when is None and self.noted:
            when = (datetime.fromisoformat(self.noted.replace("Z", "+00:00")) + timedelta(seconds=1)).isoformat()
        for name, text in files.items():
            path = seed / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8", newline="\n")
        git(seed, "add", "-A")
        if when is None:
            git(seed, "commit", "-q", "-m", message)
        else:
            with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}):
                git(seed, "commit", "-q", "-m", message)
        git(seed, "push", "-q", remote.as_uri(), "HEAD:main")
        return git(seed, "rev-parse", "HEAD").stdout.strip()

    def encode(self, lesson, commit, path, repo=DOCS, kind="test"):
        return self.run_it("encode", "--lesson", lesson, "--kind", kind, "--repo", repo, "--commit", commit, f"--path={path}")

    def left(self) -> list[str]:
        return [x["lesson"] for x in self.run_it("list")[1]["open"]]


class LessonTests(LessonCase):
    def test_a_lesson_with_a_note_only_stays_open(self):
        name = self.lesson()
        self.assertEqual(self.left(), [name])

    def test_a_test_on_the_default_branch_of_the_documents_closes_it(self):
        name = self.lesson()
        commit = self.merged(self.docs_seed, self.docs, {"scripts/tests/test_x.py": "def test_x(): pass\n"})
        code, got = self.encode(name, commit, "scripts/tests/test_x.py")
        self.assertEqual((code, got["result"]), (0, "done"), got)
        self.assertEqual(self.left(), [])
        encoded = [r.body for r in self.mine.records(self.mine.host_id) if r.kind == "encoding"]
        self.assertEqual(encoded, [{"lesson": name, "kind": "test", "repo": DOCS, "commit": commit,
                                    "path": "scripts/tests/test_x.py"}])

    def test_the_helper_dates_a_commit_after_the_lesson_whatever_the_machines_clock(self):
        # The product compares the commit's date with the lesson's exactly; this proves that the
        # tests' commits are dated after the lesson by its record, not by the machine's clock.
        ahead = (datetime.now(timezone.utc) + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch("verify.records._utc_now", return_value=ahead):
            name = self.lesson()
        commit = self.merged(self.docs_seed, self.docs, {"scripts/tests/test_y.py": "def test_y(): pass\n"})
        code, got = self.encode(name, commit, "scripts/tests/test_y.py")
        self.assertEqual((code, got["result"]), (0, "done"), got)

    def test_a_check_on_the_default_branch_of_a_product_closes_it(self):
        name = self.lesson()
        commit = self.merged(self.seed, self.upstream, {"scripts/check_x.py": "x\n"})
        self.assertEqual(self.encode(name, commit, "scripts/check_x.py", repo=REPO, kind="check")[1]["result"], "done")

    def test_a_test_on_the_default_branch_of_the_skill_repository_closes_it(self):
        # The skill's own code lives in its repository, which a host clones beside the others.
        self.owner_writes("authority/settings.json", json.dumps(dict(SETTINGS, skill=REPO, products=["ORG/other"])),
                          "settings")
        name = self.lesson()
        commit = self.merged(self.seed, self.upstream, {"tests/test_lesson.py": "def test_lesson(): pass\n"})
        got = self.encode(name, commit, "tests/test_lesson.py", repo=REPO)[1]
        self.assertEqual(got["result"], "done", got)

    def test_a_commit_that_merged_before_the_lesson_is_refused(self):
        commit = self.merged(self.docs_seed, self.docs, {"scripts/tests/test_old.py": "x\n"}, when="2020-01-01T00:00:00+00:00")
        name = self.lesson()
        got = self.encode(name, commit, "scripts/tests/test_old.py")[1]
        self.assertEqual(got["result"], "refused")
        self.assertIn("before the lesson", got["why"])

    def test_a_commit_that_did_not_merge_is_refused(self):
        name = self.lesson()
        (self.path / "scripts").mkdir(exist_ok=True)
        (self.path / "scripts" / "test_y.py").write_text("x\n", newline="\n")
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "test: y")
        commit = git(self.path, "rev-parse", "HEAD").stdout.strip()
        git(self.path, "push", "-q", self.docs.as_uri(), "HEAD:refs/heads/side")
        code, got = self.encode(name, commit, "scripts/test_y.py")
        self.assertEqual((code, got["result"]), (1, "refused"))
        self.assertIn("default branch", got["why"])
        self.assertEqual(self.left(), [name])

    def test_a_commit_that_does_not_change_the_file_is_refused(self):
        name = self.lesson()
        commit = self.merged(self.docs_seed, self.docs, {"other.txt": "x\n"})
        got = self.encode(name, commit, "PLANS.md")[1]
        self.assertEqual(got["result"], "refused")
        self.assertIn("does not change", got["why"])

    def test_a_commit_that_removes_the_file_is_refused(self):
        name = self.lesson()
        self.merged(self.docs_seed, self.docs, {"gone.txt": "x\n"})
        commit = self.merged(self.docs_seed, self.docs, {"gone.txt": None})
        self.assertEqual(self.encode(name, commit, "gone.txt")[1]["result"], "refused")

    def test_a_repository_of_no_settings_is_refused(self):
        name = self.lesson()
        commit = self.merged(self.docs_seed, self.docs, {"t.txt": "x\n"})
        self.assertEqual(self.encode(name, commit, "t.txt", repo="ORG/else")[1]["result"], "refused")

    def test_what_cannot_be_named_is_refused(self):
        name = self.lesson()
        commit = self.merged(self.docs_seed, self.docs, {"t.txt": "x\n"})
        for lesson, sha, path in (("nope", commit, "t.txt"), (name, commit[:12], "t.txt"), (name, commit, "../t.txt"),
                                  (name, commit, "/t.txt"), (name, commit, "-t.txt")):
            self.assertEqual(self.encode(lesson, sha, path)[1]["result"], "refused", (lesson, sha, path))
        self.assertEqual(self.left(), [name])

    def test_once_closed_it_is_not_closed_again(self):
        name = self.lesson()
        commit = self.merged(self.docs_seed, self.docs, {"t.txt": "x\n"})
        self.encode(name, commit, "t.txt")
        self.assertEqual(self.encode(name, commit, "t.txt")[1]["result"], "refused")

    def test_an_observation_is_said(self):
        for text in ("", "   ", "x" * 2001):
            code, got = self.run_it("add", "--observation", text)
            self.assertEqual((code, got["result"]), (1, "refused"), len(text))

    def test_only_the_main_session(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = lessons.main(["add", "--observation", "x", "--nonce", self.nonce, "--token", "b" * 32, "--home", str(self.home)])
        self.assertEqual((code, json.loads(out.getvalue())["result"]), (1, "error"))


class OpenTests(LessonCase):
    def test_still_open_reads_every_hosts_lessons_and_encodings(self):
        name = self.lesson()
        records = self.mine.records(self.mine.host_id)
        self.assertEqual([x["lesson"] for x in lessons.still_open(records)], [name])
