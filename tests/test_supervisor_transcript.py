import contextlib
import io
import json
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from supervisor import meter
from supervisor.state import State
from supervisor.transcript import models

SESSION, OTHER = "11111111-2222-3333-4444-555555555555", "99999999-2222-3333-4444-555555555555"
FABLE = "claude-fable-5-2"


def answered(model: object) -> str:
    return json.dumps({"type": "assistant", "message": {"model": model, "content": []}})


class TranscriptCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.file = self.home / f"{SESSION}.jsonl"

    def metered(self, session=SESSION, **more) -> str:
        said, out = json.dumps({"session_id": session, "cost": {"total_cost_usd": 0.5}, **more}), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(said)), contextlib.redirect_stdout(out):
            self.assertEqual(meter.main(["--home", str(self.home)]), 0)
        return out.getvalue()


class TranscriptTests(TranscriptCase):
    def of(self, *lines: str) -> list[str] | None:
        self.file.write_text("\n".join(lines), encoding="utf-8")
        self.metered(transcript_path=str(self.file))
        return models(self.home, SESSION)

    def test_each_model_that_answered_is_there_once(self):
        user = json.dumps({"type": "user", "message": {"model": "no-answer"}})
        self.assertEqual(self.of(user, answered(FABLE), answered(FABLE), ""), [FABLE])
        self.assertEqual(self.of(answered(FABLE), answered("claude-opus-5-5"), answered(FABLE)), [FABLE, "claude-opus-5-5"])

    def test_a_row_that_the_tool_wrote_is_of_no_model(self):
        self.assertEqual(self.of(answered("<synthetic>")), [])
        self.assertEqual(self.of(answered("<synthetic>"), answered(FABLE)), [FABLE])

    def test_a_last_line_that_a_kill_cut_is_passed_over_and_no_other(self):
        self.assertEqual(self.of(answered(FABLE), answered(FABLE)[:20]), [FABLE])
        self.assertIsNone(self.of(answered(FABLE)[:20], answered(FABLE)))
        torn = json.dumps({"type": "user", "message": "\u00e9"}, ensure_ascii=False).encode("utf-8")
        torn = torn[:torn.index(b"\xc3") + 1]                        # in the middle of a character
        self.file.write_bytes(answered(FABLE).encode() + b"\n" + torn)
        self.assertEqual(models(self.home, SESSION), [FABLE])
        self.file.write_bytes(torn + b"\n" + answered(FABLE).encode())
        self.assertIsNone(models(self.home, SESSION))

    def test_an_answer_that_names_no_model_cannot_be_read(self):
        for odd in (None, 5, ["x"]):
            self.assertIsNone(self.of(answered(FABLE), answered(odd)), odd)
        for row in ({"type": "assistant"}, {"type": "assistant", "message": "x"}, [1], "x", None):
            self.assertIsNone(self.of(json.dumps(row), answered(FABLE)), row)

    def test_the_end_of_a_whole_line_is_no_line(self):
        self.assertEqual(self.of(answered(FABLE), answered("claude-opus-5-5"), ""), [FABLE, "claude-opus-5-5"])
        self.assertIsNone(self.of(answered(FABLE), "", answered(FABLE)))

    def test_a_long_transcript_is_never_whole_in_memory(self):
        with open(self.file, "w", encoding="utf-8") as fh:
            for _ in range(400):
                fh.write(json.dumps({"type": "user", "message": "x" * 100_000}) + "\n")
            fh.write(answered(FABLE) + "\n")
        self.metered(transcript_path=str(self.file))
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(models(self.home, SESSION), [FABLE])
        self.assertLess(tracemalloc.get_traced_memory()[1], 4_000_000)       # of 40 MB

    def test_what_is_not_there_cannot_be_read(self):
        self.assertIsNone(models(self.home, SESSION))           # no meter
        self.metered()
        self.assertIsNone(models(self.home, SESSION))           # no path
        self.metered(transcript_path=str(self.file))
        self.assertIsNone(models(self.home, SESSION))           # no file
        self.file.write_bytes(b"\xff\xfe\n{}")
        self.assertIsNone(models(self.home, SESSION))           # no text
        self.assertIsNone(models(self.home, "../x"))

    def test_the_file_of_another_session_is_not_this_one(self):
        other = self.home / f"{OTHER}.jsonl"
        other.write_text(answered(FABLE), encoding="utf-8")
        self.metered(transcript_path=str(other))
        self.assertIsNone(models(self.home, SESSION))


class MeterTests(TranscriptCase):
    def test_the_path_is_kept_beside_the_cost(self):
        self.assertEqual(self.metered(transcript_path="/x/y.jsonl"), "vadgr $0.50\n")
        self.assertEqual(State(self.home).read(f"cost/{SESSION}"),
                         {"schema": 1, "session": SESSION, "usd": 0.5, "transcript": "/x/y.jsonl"})

    def test_a_state_with_no_path_still_keeps_the_cost(self):
        for more in ({}, {"transcript_path": 5}, {"transcript_path": None}):
            self.metered(**more)
            self.assertEqual(State(self.home).read(f"cost/{SESSION}"), {"schema": 1, "session": SESSION, "usd": 0.5, "transcript": ""})


if __name__ == "__main__":
    unittest.main()
