import tempfile
import shutil
import unittest
from pathlib import Path

from tests.support import git

from ledger import clone


class CloneSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="vadgr-clone-"))
        git(self.repo, "init", "-q")

    def tearDown(self) -> None:
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_every_pinned_setting_goes_on_each_call(self):
        given = clone.settings(self.repo)
        self.assertEqual(
            sorted(given),
            ["commit.gpgsign", "core.autocrlf", "core.fileMode", "core.fsync", "core.fsyncMethod", "core.hooksPath", "core.splitIndex",
             "feature.manyFiles", "gc.autoDetach", "maintenance.autoDetach", "push.gpgSign"],
        )
        self.assertEqual(Path(given["core.hooksPath"]), self.repo.resolve() / ".git" / "no-hooks")

    def test_the_host_id_names_author_and_committer(self):
        self.assertEqual(clone.identity("vadgr-win-01"), {
            "GIT_AUTHOR_NAME": "vadgr-win-01", "GIT_AUTHOR_EMAIL": "vadgr-win-01@vadgr.invalid",
            "GIT_COMMITTER_NAME": "vadgr-win-01", "GIT_COMMITTER_EMAIL": "vadgr-win-01@vadgr.invalid"})


if __name__ == "__main__":
    unittest.main()
