import contextlib
import hashlib
import io
import json
import os
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

from tests.support import git
from tests.test_gates_repo import TOKEN, GateCase

from commands.probes import Call
from commands.protections import Answer
from gates import goldens

PNG = b"\x89PNG\r\n\x1a\n"


def packed(*entries) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z, warnings.catch_warnings():
        warnings.simplefilter("ignore")          # a name that comes twice, on purpose
        for name, data in entries:
            z.writestr(name, data)
    return out.getvalue()


class TakeTests(GateCase):
    def setUp(self):
        super().setUp()
        self.head = self.commit("feat: screens", {"test/golden/screens_test.dart": "code", "test/golden/goldens/old.png": "old", "test/golden/goldens/gone.png": "gone"})
        self.zip = packed(("goldens/old.png", PNG + b"1"), ("goldens/new.png", PNG + b"2"), ("screens_test.dart", "other code"))
        self.full = "/".join(self.upstream.as_uri().removesuffix(".git").split("/")[-2:])
        self.runs = [self.run_row(7)]
        self.made = [self.artifact(70)]
        self.asked = []

    def run_row(self, number, **kw):
        return {"id": number, "head_sha": self.head, "status": "completed", "conclusion": "success", **kw}

    def artifact(self, number, **kw):
        return {"id": number, "name": "goldens", "expired": False, "digest": "sha256:" + hashlib.sha256(self.zip).hexdigest(),
                "size_in_bytes": len(self.zip), **kw}

    def get(self, path):
        self.asked.append(path)
        if path.startswith(f"repos/{self.full}/actions/workflows/goldens.yml/runs?head_sha={self.head}&"):
            return Answer(200, {"workflow_runs": self.runs}, {})
        if path.startswith(f"repos/{self.full}/actions/runs/7/artifacts?"):
            return Answer(200, {"artifacts": self.made}, {})
        return Answer(404, {}, {})

    def keep(self, args, path, timeout_s):
        self.asked.append(args[-1])
        if args[-1] != f"repos/{self.full}/actions/artifacts/70/zip":
            return Call(1, "", "HTTP 404")
        Path(path).write_bytes(self.zip)
        return Call(0, "", "")

    def take(self, key=None, token=TOKEN):
        out, api = io.StringIO(), mock.Mock(get=self.get)
        with mock.patch.object(goldens, "Api", lambda run: api), mock.patch.object(goldens, "save", self.keep), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = goldens.main(["take", "--key", key or self.key, "--nonce", self.nonce, "--token", token, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def refused(self, word):
        code, got = self.take()
        self.assertEqual((code, got["result"]), (1, "error"), got)
        self.assertIn(word, got["why"])
        self.assertEqual(git(self.path, "status", "--porcelain").stdout, "")
        self.assertEqual(list(self.home.glob("goldens-*")), [])

    def image(self, name):
        return (self.path / "test" / "golden" / "goldens" / name).read_bytes()

    def test_the_images_of_the_head_are_taken_and_only_they(self):
        code, got = self.take()
        self.assertEqual((code, got["result"], got["head"]), (0, "taken", self.head), got)
        self.assertEqual((self.image("old.png"), self.image("new.png"), self.image("gone.png")), (PNG + b"1", PNG + b"2", b"gone"))
        self.assertEqual((self.path / "test" / "golden" / "screens_test.dart").read_text(), "code")
        self.assertEqual(got["changed"], ["goldens/new.png", "goldens/old.png"])
        self.assertEqual(got["not_in_the_artifact"], ["goldens/gone.png"])
        self.assertEqual((git(self.path, "rev-parse", "HEAD").stdout.strip(), list(self.home.glob("goldens-*"))), (self.head, []))

    def test_the_newest_good_run_and_its_newest_artifact(self):
        self.runs = [self.run_row(3), self.run_row(7), self.run_row(8, conclusion="failure"), self.run_row(9, status="in_progress", conclusion=None)]
        self.made = [self.artifact(69, digest="sha256:" + "0" * 64), self.artifact(70), self.artifact(71, name="log")]
        self.assertEqual(self.take()[0], 0)

    def test_no_run_of_this_head(self):
        for rows in ([], [self.run_row(7, head_sha="1" * 40)], [self.run_row(7, conclusion="cancelled")]):
            self.runs = rows
            self.refused("no successful run")

    def test_no_artifact_with_a_digest(self):
        for rows in ([], [self.artifact(70, expired=True)], [self.artifact(70, digest=None)], [self.artifact(70, digest="md5:1")], [self.artifact(70, name="x")]):
            self.made = rows
            self.refused("no artifact")

    def test_an_answer_that_cannot_be_read(self):
        self.runs = [{"id": "7"}]
        self.refused("cannot be read")

    def test_other_bytes_or_no_bytes_write_nothing(self):
        self.made = [self.artifact(70, digest="sha256:" + "0" * 64)]
        self.refused("hash")
        self.made = [self.artifact(70)]
        with mock.patch.object(self, "keep", lambda *a: Call(1, "", "HTTP 410")):
            self.refused("HTTP 410")

    def zipped(self, *entries):
        self.zip = packed(*entries)
        self.made = [self.artifact(70)]

    def test_a_zip_that_is_no_set_of_images_writes_nothing(self):
        good = ("goldens/old.png", PNG)
        for entries, word in (((), "no image"), ((("screens_test.dart", "x"),), "no image"), ((good, good), "twice"), ((good, ("goldens/new.png", "text")), "no PNG")):
            with self.subTest(word=word):
                self.zipped(*entries)
                self.refused(word)
        self.zip = b"no zip"
        self.made = [self.artifact(70)]
        self.refused("zip")

    def test_one_that_is_encrypted(self):
        self.zip = bytearray(packed(("goldens/old.png", PNG)))
        for mark, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            self.zip[self.zip.index(mark) + at] |= 1
        self.zip = bytes(self.zip)
        self.made = [self.artifact(70)]
        self.refused("encrypted")

    def test_a_folder_that_is_a_link_is_not_written_through(self):
        away, here = self.tmp / "away", self.path / "test" / "golden" / "goldens"
        here.rename(away)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(away), str(here))          # git reads its files as if they were here
        else:
            here.symlink_to(away)
            git(self.path, "add", "-A")
            git(self.path, "commit", "-q", "-m", "feat: a link")
            self.head = git(self.path, "rev-parse", "HEAD").stdout.strip()
            self.runs = [self.run_row(7)]
        held = {p.name: p.read_bytes() for p in away.iterdir()}
        self.refused("is a link")
        self.assertEqual({p.name: p.read_bytes() for p in away.iterdir()}, held)
        if os.name == "nt":
            here.rmdir()

    def test_a_name_that_is_not_plain_is_left_alone(self):
        names = ("../out.png", "goldens/../../out.png", "/out.png", "C:/out.png", "goldens/bout.png", "goldens/in/out.png", "goldens/.hidden.png", "goldens/OLD.png", "goldens/a.png.txt")
        self.zipped(("goldens/old.png", PNG + b"1"), *((name, PNG) for name in names))
        self.zip = self.zip.replace(b"goldens/bout.png", b"goldens\\bout.png")       # no zip writer of Windows makes one
        self.made = [self.artifact(70)]
        code, got = self.take()
        self.assertEqual((code, got["changed"]), (0, ["goldens/old.png"]), got)

    def test_bytes_that_no_reader_unpacks_are_an_answer(self):
        with zipfile.ZipFile(made := io.BytesIO(), "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("goldens/old.png", PNG * 50)
        good = made.getvalue()
        at = good.index(b"old.png") + len("old.png")
        for bad in (good[:at] + b"\xff" * 8 + good[at + 8:], good.replace(b"\x08\x00", b"\x63\x00")):
            self.zip, self.made = bad, []
            self.made = [self.artifact(70)]
            self.refused("")

    def test_a_worktree_with_a_change_is_left_alone(self):
        (self.path / "test" / "golden" / "goldens" / "old.png").write_bytes(b"mine")
        code, got = self.take()
        self.assertEqual((code, got["result"], self.image("old.png"), self.asked), (1, "error", b"mine", []), got)

    def test_one_larger_than_any_set_is_not_downloaded(self):
        for size in (goldens._BYTES + 1, None):
            self.made = [self.artifact(70, size_in_bytes=size)]
            self.refused("larger")
        self.assertFalse(any(path.endswith("/zip") for path in self.asked))

    def test_too_many_or_too_large(self):
        with mock.patch.object(goldens, "_MOST", 1):
            self.refused("larger")
        with mock.patch.object(goldens, "_BYTES", 5):
            self.refused("larger")

    def test_only_the_session_that_holds_the_item(self):
        self.assertEqual(self.take(token="f" * 32)[0], 1)
        self.assertEqual(self.take(key="no-such")[0], 1)
        self.assertEqual(self.asked, [])
