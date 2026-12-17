import json
import tempfile
import unittest
from unittest import mock

from tests import support
from tests.support import FakeClock, RemoteCase, git

from commands import register as R
from ledger.store import PushOutcome

STEPS = [{"step": 1, "name": "identity", "state": "pass", "reasons": []},
         {"step": 4, "name": "common toolchain", "state": "blocked", "reasons": ["rust needs ==1.97.1"]}]


class HeartbeatTests(RemoteCase):
    REF = "refs/vadgr/heartbeat/vadgr-win-01"

    def beat(self, **changes) -> str | None:
        values = dict(url=self.remote_url, host_id="vadgr-win-01", phase="waiting", reason="setup")
        values.update(changes)
        return R.heartbeat(**values)

    def shown(self) -> dict:
        return json.loads(git(self.remote, "cat-file", "blob", f"{self.REF}:heartbeat.json").stdout)

    def test_the_ref_holds_the_phase_and_the_time(self):
        self.assertIsNone(self.beat())
        shown = self.shown()
        self.assertEqual({k: shown[k] for k in ("schema", "host", "phase", "reason")},
                         {"schema": 1, "host": "vadgr-win-01", "phase": "waiting", "reason": "setup"})
        self.assertRegex(shown["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_the_second_beat_replaces_the_first_and_grows_no_history(self):
        self.beat()
        first = git(self.remote, "rev-parse", self.REF).stdout
        self.assertIsNone(self.beat(reason="again"))
        self.assertNotEqual(git(self.remote, "rev-parse", self.REF).stdout, first)
        self.assertEqual(git(self.remote, "rev-list", "--count", self.REF).stdout.strip(), "1")

    def test_it_touches_only_its_own_ref(self):
        self.beat()
        self.beat(host_id="vadgr-macos-01")
        refs = git(self.remote, "for-each-ref", "--format=%(refname)").stdout.split()
        self.assertEqual(refs, ["refs/vadgr/heartbeat/vadgr-macos-01", self.REF])

    def test_an_unreachable_remote_is_a_reason(self):
        self.remote.rename(self.tmp / "away.git")
        self.assertTrue(self.beat())


class RegisterTests(RemoteCase):
    def ledger_for(self, **kwargs):
        clock = FakeClock()
        return self.joined("vadgr-win-01", sleep=clock.sleep, monotonic=clock.monotonic, **kwargs)

    def test_register_writes_the_state_and_the_steps(self):
        led = self.ledger_for()
        self.assertIsNone(R.register(led, "waiting", "admission test not run", STEPS))
        records = self.remote_records("vadgr-win-01")
        self.assertEqual([r.kind for r in records], ["setup-steps", "setup"])
        self.assertEqual(records[1].body, {"state": "waiting", "reason": "admission test not run"})
        self.assertEqual(records[0].body, {"steps": STEPS})

    def test_the_same_state_again_writes_nothing(self):
        led = self.ledger_for()
        R.register(led, "waiting", "x", STEPS)
        self.assertIsNone(R.register(led, "waiting", "x", STEPS))
        self.assertEqual(len(self.remote_records("vadgr-win-01")), 2)

    def test_the_same_state_in_a_record_that_cannot_be_read_is_written(self):
        led = self.ledger_for()
        support.unreadable(led, "setup", {"state": "waiting", "reason": "x"})
        R.register(led, "waiting", "x", STEPS)
        self.assertEqual([r.kind for r in self.remote_records("vadgr-win-01") if not r.opaque], ["setup-steps", "setup"])

    def test_a_changed_state_or_step_is_written(self):
        led = self.ledger_for()
        R.register(led, "waiting", "x", STEPS)
        R.register(led, "waiting", "y", STEPS)
        R.register(led, "waiting", "y", STEPS[:1])
        kinds = [r.kind for r in self.remote_records("vadgr-win-01")]
        self.assertEqual(kinds, ["setup-steps", "setup", "setup", "setup-steps"])

    def test_an_unknown_state_is_refused(self):
        with self.assertRaises(ValueError):
            R.register(self.ledger_for(), "ready", "x", STEPS)

    def test_a_remote_that_refuses_is_a_reason_and_the_records_stay(self):
        led = self.ledger_for()
        self.remote.rename(self.tmp / "away.git")
        self.assertIn("pending", R.register(led, "waiting", "x", STEPS))
        self.assertEqual(led.pending(), 2)
        (self.tmp / "away.git").rename(self.remote)
        self.assertIsNone(R.register(led, "waiting", "x", STEPS))
        self.assertEqual(len(self.remote_records("vadgr-win-01")), 2)
        self.assertIs(led.push(), PushOutcome.PUSHED)

    def test_a_peers_records_are_kept(self):
        other = self.joined("vadgr-macos-01")
        other.append("event", {})
        other.push()
        R.register(self.ledger_for(), "waiting", "x", STEPS)
        self.assertEqual(len(self.remote_records("vadgr-macos-01")), 1)


class NothingLeftTests(RemoteCase):
    """A host beats every two minutes for years."""

    def test_a_beat_leaves_nothing_behind(self):
        folder = self.tmp / "temp"
        folder.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(folder)):
            self.assertIsNone(R.heartbeat(self.remote_url, "vadgr-win-01", "waiting", "setup"))
            self.assertIsNotNone(R.heartbeat("file:///no/such/place", "vadgr-win-01", "waiting", "setup"))
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_folder_that_cannot_be_deleted_stops_no_beat(self):
        # The folder that is not deleted lands in the test's own, which is.
        with mock.patch("commands.clones.remove_tree", side_effect=OSError("in use")), \
                mock.patch.object(tempfile, "tempdir", str(self.tmp)):
            self.assertIsNone(R.heartbeat(self.remote_url, "vadgr-win-01", "waiting", "setup"))


if __name__ == "__main__":
    unittest.main()
