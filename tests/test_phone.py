import contextlib
import hashlib
import io
import itertools
import json
import os
import sqlite3
import unittest
from dataclasses import replace
from unittest import mock

from tests.control_support import VERSION_ONE
from tests.test_effects_run import HOST, REPO, TokenCase
from tests.test_fleet_watch import beat

from commands.probes import Call
from effects import authority
from effects.kinds import KINDS, key
from effects.tools import Tools
from fleet.beats import Unread
from phone import arbiter, use
from phone.arbiter import Arbiter
from phone.bridge import Bridge
from phone.device import Device
from supervisor import ask, children
from supervisor.sessions import Entry
from supervisor.state import State

MAC = "vadgr-macos-01"
ME = {"host": HOST, "session": "s1", "nonce": "n1"}
OTHER = {"host": MAC, "session": "s2", "nonce": "n2"}


class ArbiterCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.boot, self.now, self.ran = "boot-1", 100.0, []
        self.serial, self.listed = "p", 0
        self.arbiter = self.make()

    def make(self):
        return Arbiter(self.home, boot=lambda: self.boot, monotonic=lambda: self.now, stale_s=1200, run=self.run_tool)

    def run_tool(self, args, timeout):
        if args == ["adb", "devices"]:          # what the arbiter reads to know the one device
            self.listed += 1
            return Call(0, f"List of devices attached\n{self.serial}\tdevice\n" if self.serial else "List of devices attached\n", "")
        self.ran.append(args)
        return Call(0, "out", "")

    def take(self, who=ME, cell="F01"):
        return self.arbiter.take(**who, cell=cell)


class HoldTests(ArbiterCase):
    @unittest.skipIf(os.name == "nt", "a POSIX bridge: the lock of one account is opened by the other")
    def test_the_lock_is_one_the_other_account_can_open(self):
        self.addCleanup(os.umask, os.umask(0o077))         # whatever the umask of the account that makes it
        self.assertEqual(self.take()["state"], "held")
        lock = self.home / "phone" / "lock"
        self.assertEqual(lock.stat().st_mode & 0o777, 0o644)
        lock.chmod(0o444)                   # as it is for the account that did not make it
        self.assertEqual(self.take(OTHER)["state"], "busy")
        self.arbiter.release(**ME)
        self.assertEqual(self.take(OTHER)["state"], "held")

    def test_one_session_at_a_time(self):
        self.assertEqual(self.take()["state"], "held")
        got = self.take(OTHER)
        self.assertEqual((got["state"], got["by"]["host"], got["by"]["cell"]), ("busy", HOST, "F01"))

    def test_the_same_session_takes_it_again(self):
        self.take()
        self.assertEqual(self.take(cell="F02")["state"], "held")
        self.assertEqual(self.arbiter.holder()["cell"], "F02")

    def test_only_its_holder_releases_it(self):
        self.take()
        for who in (OTHER, {**ME, "session": "s9"}, {**ME, "nonce": "n9"}):
            self.assertEqual(self.arbiter.release(**who)["state"], "not yours")
        self.assertEqual(self.arbiter.release(**ME)["state"], "free")
        self.assertEqual(self.take(OTHER)["state"], "held")

    def test_releasing_what_is_free_is_done(self):
        self.assertEqual(self.arbiter.release(**ME)["state"], "free")

    def test_two_at_the_same_moment(self):
        from commands.machine_lock import close_handle, open_exclusive
        from tests.test_effects_run import PLATFORM
        (self.home / "phone").mkdir(exist_ok=True)
        handle = open_exclusive(self.home / "phone" / "lock", PLATFORM)
        try:
            self.assertEqual(self.take()["state"], "busy")
        finally:
            close_handle(handle, PLATFORM)
        self.assertEqual(self.take()["state"], "held")

    def test_names_are_plain(self):
        for who in ({**ME, "host": "a b"}, {**ME, "session": ""}, {**ME, "nonce": "x\ny"}, {**ME, "host": "../x"}):
            self.assertEqual(self.take(who)["state"], "refused", who)

    def test_an_answer_names_the_holder_by_host_and_cell_alone(self):
        self.take()
        self.assertEqual(self.take(OTHER)["by"], {"host": HOST, "cell": "F01"})
        self.assertEqual(self.arbiter.release(**OTHER)["by"], {"host": HOST, "cell": "F01"})
        from commands.machine_lock import close_handle, open_exclusive
        from tests.test_effects_run import PLATFORM
        handle = open_exclusive(self.home / "phone" / "lock", PLATFORM)
        try:
            self.assertEqual(self.take(OTHER)["by"], {"host": HOST, "cell": "F01"})
        finally:
            close_handle(handle, PLATFORM)

    def test_a_hold_that_cannot_be_read_is_nobodys_to_take(self):
        self.take()
        (self.home / "supervisor" / "phone-hold").write_text("{")
        self.assertEqual(self.take(OTHER)["state"], "busy")


class AdbTests(ArbiterCase):
    def adb(self, *args, who=ME):
        return self.arbiter.adb(**who, args=list(args))

    def test_only_under_the_hold(self):
        self.assertEqual(self.adb("devices")["state"], "not held")
        self.take(OTHER)
        self.assertEqual(self.adb("devices")["state"], "not held")
        self.assertEqual(self.ran, [])

    def test_a_holder_refused_for_what_it_asks_still_holds(self):
        self.take()
        got = self.adb("reboot")
        self.assertEqual(got["state"], "refused")
        self.assertNotIn("does not hold", got["why"])

    def test_a_command_of_the_holder(self):
        self.take()
        got = self.adb("-s", "p", "shell", "getprop")
        self.assertEqual((got["state"], got["code"], got["out"]), ("ran", 0, "out"))
        self.assertEqual(self.ran, [["adb", "-s", "p", "shell", "getprop"]])

    def test_a_command_is_for_the_one_device_alone(self):
        # Another phone or an emulator on the bridge machine is not the holder's.
        self.take()
        for args in (("-s", "emulator-5554", "shell", "getprop"), ("shell", "getprop"), ("-s", "q", "install", "-r", "x.apk"),
                     ("get-state",)):
            self.assertEqual(self.adb(*args)["state"], "refused", args)
        self.serial = ""
        got = self.adb("-s", "p", "shell", "getprop")
        self.assertEqual(got["state"], "refused")
        self.assertIn("no phone", got["why"])
        self.assertEqual(self.ran, [])
        self.assertEqual(self.adb("devices", "-l")["state"], "ran")

    def test_a_port_of_the_server_in_any_spelling_is_refused(self):
        self.take()
        for args in (("-s", "p", "reverse", "tcp:9000", "tcp:05037"), ("-s", "p", "forward", "tcp:05037", "tcp:1"),
                     ("-s", "p", "forward", "tcp:0x13ad", "tcp:1"), ("-s", "p", "reverse", "tcp:1", "tcp:+5037"),
                     ("-s", "p", "forward", "tcp:1", "localabstract:x"), ("-s", "p", "reverse", "tcp:1", "tcp:65536")):
            self.assertEqual(self.adb(*args)["state"], "refused", args)
        self.assertEqual(self.ran, [])
        for args in (("-s", "p", "reverse", "tcp:8081", "tcp:8081"), ("-s", "p", "reverse", "--remove-all"),
                     ("-s", "p", "forward", "--list")):
            self.assertEqual(self.adb(*args)["state"], "ran", args)

    def test_the_server_is_not_the_holders(self):
        self.take()
        for args in (("kill-server",), ("start-server",), ("-s", "x", "kill-server"), ("tcpip", "5555"), ("-a", "nodaemon", "server"),
                     ("-H", "other", "devices"), ("-P", "5038", "devices"), ("pair", "1.2.3.4:5"), ("connect", "1.2.3.4"), ("disconnect",),
                     ("reboot",), ("root",), ("shell", "reboot"), ("shell", "svc", "power", "reboot"), ("wait-for-device",), ()):
            self.assertEqual(self.adb(*args)["state"], "refused", args)
        self.assertEqual(self.ran, [])

    def test_local_files_are_of_the_phone_folder_alone(self):
        self.take()
        mine = self.home / "artifacts" / "phone"
        for args in (("-s", "p", "pull", "/sdcard/k", str(self.home / "x")), ("-s", "p", "pull", "/sdcard/k"), ("-s", "p", "push", "/etc/passwd", "/sdcard/"),
                     ("-s", "p", "install", "-r", str(self.tmp / "x.apk")), ("-s", "p", "push", str(mine / ".." / "k"), "/sdcard/"),
                     ("-s", "p", "install-multiple", str(mine / "a.apk")), ("-s", "p", "install", "/other/x.apk", str(mine / "y.txt")),
                     # adb reads every word after "--" as a path; Windows resolves "-/.." with no folder "-".
                     ("-s", "p", "push", "--", "-/../../k", str(mine / "a"), "/sdcard/"),
                     ("-s", "p", "pull", "--", "/sdcard/k", str(mine / "x"), "-/../../d"),
                     ("-s", "p", "install", "--", str(mine / "x.apk")),
                     # adb installs its last word, also one that starts with "-".
                     ("-s", "p", "install", "--no-streaming", str(mine / "x.apk"), "-/../../../k.apk")):
            self.assertEqual(self.adb(*args)["state"], "refused", args)
        self.assertEqual(self.ran, [])
        for args in (("-s", "p", "pull", "/sdcard/k", str(mine / "k")), ("-s", "p", "push", str(mine / "a"), str(mine / "b"), "/sdcard/"),
                     ("-s", "p", "install", "-r", "-t", str(mine / "x.apk"))):
            self.assertEqual(self.adb(*args)["state"], "ran", args)

    def test_a_reboot_in_quotes_is_a_reboot(self):
        self.take()
        for args in (("shell", "reb''oot"), ("shell", 're"boot"'), ("shell", "re\\boot"), ("forward", "tcp:5037", "tcp:1"), ("reverse", "tcp:1", "tcp:5037")):
            self.assertEqual(self.adb(*args)["state"], "refused", args)
        self.assertEqual(self.ran, [])

    def test_what_a_cell_needs(self):
        self.take()
        mine = self.home / "artifacts" / "phone"
        for args in (("devices", "-l"), ("-s", "p", "install", "-r", str(mine / "x.apk")), ("-s", "p", "shell", "input", "text", "AB"), ("-s", "p", "pull", "a", str(mine / "b")),
                     ("-s", "p", "exec-out", "screencap", "-p"), ("-s", "p", "reverse", "tcp:1", "tcp:2"), ("-s", "p", "logcat", "-d"),
                     ("-s", "p", "uninstall", "a.b")):
            self.assertEqual(self.adb(*args)["state"], "ran", args)


class ForcedTests(ArbiterCase):
    """The arbiter as the forced command of the account that other machines log in as."""

    def forced(self, asked, *argv):
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"SSH_ORIGINAL_COMMAND": asked}), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), mock.patch.object(arbiter, "Arbiter", lambda home: Arbiter(home, boot=lambda: "b", run=self.run_tool)):
            try:
                code = arbiter.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_a_request_takes_in_the_home_of_the_command(self):
        self.assertEqual(self.forced(f"take --host {HOST} --session s1 --nonce n1 --cell F01", "--home", str(self.home))[0], 0)
        self.assertEqual(self.arbiter.holder()["session"], "s1")

    def test_a_request_chooses_no_home(self):
        self.take()
        other = self.tmp / "elsewhere"
        for asked in (f"take --host {MAC} --session s2 --nonce n2 --home {other}", f"take --host {MAC} --session s2 --nonce n2 --hom {other}",
                      f"adb --host {MAC} --session s2 --nonce n2 --home {other} -- devices"):
            code, out = self.forced(asked, "--home", str(self.home))
            self.assertNotEqual(code, 0, asked)
            self.assertNotIn("held", out)
            self.assertFalse((other / "supervisor" / "phone-hold").exists())
        self.assertEqual(self.arbiter.holder()["session"], "s1")
        self.assertEqual(self.ran, [])

    def test_the_command_itself_names_only_the_home(self):
        self.assertNotEqual(self.forced(f"take --host {HOST} --session s1 --nonce n1", "--home", str(self.home), "--cell", "F09")[0], 0)
        self.assertIsNone(self.arbiter.holder())


class SweepTests(ArbiterCase):
    def sweep(self, oid=1, nonce="n1", host=HOST):
        return self.arbiter.sweep({host: replace(beat(oid), nonce=nonce)})

    def test_while_its_supervisor_beats_it_stays(self):
        self.take()
        for n in range(20):
            self.now += 600
            self.assertIsNone(self.sweep(n))
        self.assertIsNotNone(self.arbiter.holder())

    def test_another_supervisor_of_its_host(self):
        self.take()
        self.assertIn("another supervisor", self.sweep(nonce="n7"))
        self.assertIsNone(self.arbiter.holder())

    def test_a_beat_that_is_stale(self):
        self.take()
        self.sweep()
        self.now += 1199
        self.assertIsNone(self.sweep())
        self.now += 2
        self.assertIn("stale", self.sweep())
        self.assertIsNone(self.arbiter.holder())

    def test_a_host_with_no_beat_is_stale_after_the_limit(self):
        self.take()
        self.assertIsNone(self.arbiter.sweep({}))
        self.now += 1201
        self.assertIn("stale", self.arbiter.sweep({}))

    def test_another_boot_of_the_bridge(self):
        self.take()
        self.boot, self.now = "boot-2", 5.0
        self.assertIn("boot", self.make().sweep({HOST: replace(beat(1), nonce="n1")}))

    def test_a_new_hold_starts_its_own_time(self):
        self.take()
        self.sweep()
        self.now += 1100
        self.arbiter.release(**ME)
        self.take(OTHER)
        self.now += 200
        self.assertIsNone(self.arbiter.sweep({MAC: replace(beat(1), nonce="n2")}))

    def test_a_sweep_that_cannot_have_the_lock_frees_nothing_and_says_nothing(self):
        from commands.machine_lock import close_handle, open_exclusive
        from tests.test_effects_run import PLATFORM
        self.take()
        handle = open_exclusive(self.home / "phone" / "lock", PLATFORM)
        try:
            self.assertIsNone(self.sweep(nonce="n7"))
        finally:
            close_handle(handle, PLATFORM)
        self.assertIsNotNone(self.arbiter.holder())
        self.assertIn("another supervisor", self.sweep(nonce="n7"))

    def test_a_sweep_judges_the_hold_it_frees(self):
        self.take()
        real = self.arbiter._alone

        def taken_meanwhile(act):
            another = self.make()
            another.release(**ME)
            another.take(**OTHER, cell="F02")
            return real(act)
        with mock.patch.object(self.arbiter, "_alone", taken_meanwhile):
            self.assertIsNone(self.arbiter.sweep({HOST: replace(beat(1), nonce="n7"), MAC: replace(beat(1), nonce="n2")}))
        self.assertEqual(self.arbiter.holder()["session"], "s2")

    def test_free_is_nothing_to_sweep(self):
        self.assertIsNone(self.sweep())


def notes(home):
    folder = State(home).path("phone-held")
    return sorted((State(home).read(f"phone-held/{p.name}") or {}).get("session") for p in folder.iterdir()) if folder.is_dir() else []


class UseCase(TokenCase):
    """A session of a host, whose machine is the bridge or is not."""

    def setUp(self):
        super().setUp()
        self.entry()
        self.sent, self.answer = [], Call(0, json.dumps({"state": "held"}), "")
        patch = mock.patch.object(use, "run_tool", self.run_tool)
        patch.start()
        self.addCleanup(patch.stop)
        # The arbiter of this machine reads its one device; no test reads the phones of this PC.
        listed = mock.patch.object(arbiter, "device", lambda run: ("p", ""))
        listed.start()
        self.addCleanup(listed.stop)
        # Nor does any test run the adb of this PC: a real one starts a server that outlives the test.
        self.ran = []
        local = mock.patch.object(arbiter, "run_tool", lambda args, timeout: self.ran.append(args) or Call(0, "", ""))
        local.start()
        self.addCleanup(local.stop)

    def run_tool(self, args, timeout):
        self.sent.append(args)
        return self.answer

    def bridge(self, machine):
        if machine != VERSION_ONE["phone_bridge_machine"]:
            self.owner_writes("hosts.json", json.dumps({**VERSION_ONE, "phone_bridge_machine": machine}), "bridge")

    def call(self, *argv, token="a" * 32):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = use.main([*argv, "--nonce", self.nonce, "--token", token, "--home", str(self.home)])
        return code, json.loads(out.getvalue())


class UseTests(UseCase):
    def test_on_the_bridge_machine_it_asks_the_arbiter_here(self):
        self.bridge("m1")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "held")
        self.assertEqual(self.sent, [])
        self.assertEqual(Arbiter(self.home).holder()["session"], "a" * 32)

    def test_from_another_machine_it_asks_over_the_tailnet(self):
        self.bridge("m2")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "held")
        ((ssh, *rest),) = self.sent
        self.assertEqual(ssh, "ssh")
        self.assertIn("vadgr-phone@M2", rest)
        self.assertEqual(rest[-1].split()[:3], ["take", "--host", HOST])

    def test_the_bridge_is_one_host_in_any_order(self):
        for rows in itertools.permutations(VERSION_ONE["hosts"]):
            for machine, name in (("m1", "vadgr-win-01"), ("m2", "vadgr-macos-01")):
                self.assertEqual(use.bridge_host({"hosts": list(rows), "phone_bridge_machine": machine})["host_id"], name)
        self.assertEqual(use.bridge_host({"hosts": VERSION_ONE["hosts"][2:], "phone_bridge_machine": "m1"})["host_id"], "vadgr-linux-01")
        for rows in ([], VERSION_ONE["hosts"][1:2]):
            self.assertIsNone(use.bridge_host({"hosts": rows, "phone_bridge_machine": "m1"}))

    def test_with_no_bridge_nothing_is_taken(self):
        with mock.patch.object(use, "bridge_host", lambda obj: None):
            code, got = self.call("take", "--cell", "F01")
        self.assertEqual((code, got["state"], self.sent), (1, "refused", []))

    def test_a_guest_of_the_bridge_machine_asks_the_one_arbiter(self):
        self.bridge("m1")
        view = self.view()
        view.refresh()
        for name in ("vadgr-wsl-01", "vadgr-linux-01"):
            self.assertEqual(use.ask(self.home, view, name, "take", "s", "n", "F01")["state"], "held")
        self.assertEqual([x[-2] for x in self.sent], ["vadgr-phone@M1"] * 2)
        self.assertIsNone(Arbiter(self.home).holder())

    def test_a_bridge_that_does_not_answer_is_an_error(self):
        self.bridge("m2")
        self.answer = Call(None, "", "timed out")
        self.assertEqual(self.call("take", "--cell", "F01"), (1, {"state": "error", "why": "timed out"}))
        self.answer = Call(0, "no json", "")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "error")

    def test_a_session_that_is_none_takes_nothing(self):
        self.bridge("m1")
        for token in ("f" * 32, ""):
            self.assertEqual(self.call("take", "--cell", "F01", token=token)[1]["state"], "refused")
        self.assertIsNone(Arbiter(self.home).holder())

    def test_a_closing_child_takes_it_and_a_review_child_does_not(self):
        self.bridge("m1")
        for kind, want in (("review", "refused"), ("closing", "held")):
            self.sessions._add(Entry("child", kind[0] * 32, "b", self.nonce, "t", id=kind, kind=kind, process=None,
                                     duration_s=600, item="item-1"))
            with mock.patch("supervisor.tokens.child", lambda home, platform, token: mock.Mock(kind=kind)):
                self.assertEqual(self.call("take", "--cell", "F01", token=kind[0] * 32)[1]["state"], want, kind)

    def test_under_halt_or_without_the_ledger_the_phone_is_not_driven(self):
        self.bridge("m1")
        self.owner_writes("HALT", "", "stop all")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "refused")
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "refused")

    def test_under_halt_a_hold_is_given_back(self):
        self.bridge("m1")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "held")
        self.owner_writes("HALT", "", "stop all")
        self.assertEqual(self.call("release"), (0, {"state": "free"}))
        self.assertIsNone(Arbiter(self.home).holder())
        self.assertEqual(notes(self.home), [])

    def test_a_help_option_of_adb_is_adbs(self):
        self.bridge("m2")
        self.call("take", "--cell", "F01")
        self.answer = Call(0, json.dumps({"state": "ran", "code": 0, "out": "x"}), "")
        self.assertEqual(self.call("adb", "-s", "p", "shell", "df", "-h")[1]["state"], "ran")
        self.assertIn("-h", self.sent[-1][-1])

    def test_the_command_goes_as_it_is(self):
        self.bridge("m2")
        self.call("take", "--cell", "F01")
        self.answer = Call(0, json.dumps({"state": "ran", "code": 0, "out": "x"}), "")
        self.call("adb", "-s", "p", "shell", "input text 'a b'; reboot")
        self.assertIn("'input text '\"'\"'a b'\"'\"'; reboot'", self.sent[-1][-1])

    def test_what_is_held_is_noted_and_released_when_the_session_ends(self):
        self.bridge("m1")
        self.call("take", "--cell", "F01")
        self.assertEqual(notes(self.home), ["a" * 32])
        live = {"a" * 32}
        chore = use.chore(self.home, HOST, self.nonce, lambda: live, lambda: self.view())
        self.assertIsNone(chore())
        self.assertIsNotNone(Arbiter(self.home).holder())
        live.clear()
        self.assertIsNone(chore())
        self.assertIsNone(Arbiter(self.home).holder())
        self.assertEqual(notes(self.home), [])

    def test_a_release_that_fails_is_tried_again(self):
        self.bridge("m2")
        self.call("take", "--cell", "F01")
        chore = use.chore(self.home, HOST, self.nonce, lambda: set(), lambda: self.view())
        self.answer = Call(None, "", "no route")
        self.assertIn("no route", chore())
        self.answer = Call(0, json.dumps({"state": "free"}), "")
        self.assertIsNone(chore())
        self.assertEqual(notes(self.home), [])


    def child(self, token="c" * 32, kind="closing"):
        return mock.patch("supervisor.tokens.child", lambda home, platform, t: mock.Mock(kind=kind) if t == token else None)

    def test_the_main_session_drives_under_the_hold_of_its_closing_child(self):
        self.bridge("m1")
        with self.child():
            self.assertEqual(self.call("take", "--cell", "F01", token="c" * 32)[1]["state"], "held")
            code, got = self.call("adb", "-s", "p", "shell", "pm", "path", "x")
            self.assertEqual((code, got["state"]), (0, "ran"), got)
            self.assertEqual(self.call("take", "--cell", "F02")[1]["state"], "busy")
        self.assertEqual(Arbiter(self.home).holder()["session"], "c" * 32)

    def test_the_main_session_drives_under_no_other_hold(self):
        self.bridge("m1")
        for kind in ("review", "gone"):
            Arbiter(self.home).release(host=HOST, session="c" * 32, nonce=self.nonce)
            with self.child(kind="closing"):
                self.call("take", "--cell", "F01", token="c" * 32)
            with self.child(kind=kind) if kind != "gone" else mock.patch("supervisor.tokens.child", lambda *a: None):
                self.assertEqual(self.call("adb", "-s", "p", "shell", "pm", "path", "x")[1]["state"], "not held", kind)
        with self.child():
            Arbiter(self.home).release(host=HOST, session="c" * 32, nonce=self.nonce)
            Arbiter(self.home).take(host=HOST, session="c" * 32, nonce="n9", cell="F01")
            State(self.home).write(use.note_name('c' * 32), {"schema": 1, "session": "c" * 32, "nonce": "n9"})
            self.assertEqual(self.call("adb", "-s", "p", "shell", "pm", "path", "x")[1]["state"], "not held")

    def test_a_child_does_not_drive_under_another_hold(self):
        self.bridge("m1")
        self.call("take", "--cell", "F01")
        with self.child():
            self.assertEqual(self.call("adb", "-s", "p", "shell", "pm", "path", "x", token="c" * 32)[1]["state"], "not held")

    def test_a_child_names_the_nonce_of_its_supervisor(self):
        self.bridge("m1")
        with self.child():
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = use.main(["take", "--cell", "F01", "--nonce", "n9", "--token", "c" * 32, "--home", str(self.home)])
        self.assertEqual((code, json.loads(out.getvalue())["state"]), (1, "refused"))
        self.assertIsNone(Arbiter(self.home).holder())

    def test_a_take_whose_answer_is_lost_is_still_released(self):
        self.bridge("m2")
        self.answer = Call(None, "", "timed out")
        self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "error")
        self.assertEqual(notes(self.home), ["a" * 32])
        chore = use.chore(self.home, HOST, self.nonce, lambda: set(), lambda: self.view())
        self.answer = Call(0, json.dumps({"state": "free"}), "")
        self.assertIsNone(chore())
        self.assertEqual(self.sent[-1][-1].split()[:1], ["release"])
        self.assertEqual(notes(self.home), [])

    def test_a_take_of_a_busy_phone_keeps_no_note_and_leaves_the_others(self):
        self.bridge("m1")
        with self.child():
            self.call("take", "--cell", "F01", token="c" * 32)
        self.assertEqual(self.call("take", "--cell", "F02")[1]["state"], "busy")
        self.assertEqual(notes(self.home), ["c" * 32])

    def test_a_note_ends_when_the_phone_is_another_sessions(self):
        self.bridge("m1")
        self.call("take", "--cell", "F01")
        Arbiter(self.home).release(host=HOST, session="a" * 32, nonce=self.nonce)
        Arbiter(self.home).take(**OTHER, cell="F09")
        self.assertEqual(self.call("take", "--cell", "F02")[1]["state"], "busy")
        self.assertEqual(notes(self.home), ["a" * 32])
        self.assertEqual(self.call("release")[1]["state"], "not yours")
        self.assertEqual(notes(self.home), [])

    def test_a_holder_that_takes_again_while_the_lock_is_busy_keeps_its_note(self):
        from commands.machine_lock import close_handle, open_exclusive
        from tests.test_effects_run import PLATFORM
        self.bridge("m1")
        with self.child():
            self.call("take", "--cell", "F01", token="c" * 32)
            handle = open_exclusive(self.home / "phone" / "lock", PLATFORM)
            try:
                self.assertEqual(self.call("take", "--cell", "F02", token="c" * 32)[1]["state"], "busy")
            finally:
                close_handle(handle, PLATFORM)
            self.assertEqual(notes(self.home), ["c" * 32])
            self.assertEqual(self.call("adb", "-s", "p", "shell", "pm", "path", "x")[1]["state"], "ran")
        self.assertEqual(self.ran, [["adb", "-s", "p", "shell", "pm", "path", "x"]])

    def test_the_main_session_serves_the_child_that_holds_among_several_that_ask(self):
        self.bridge("m1")
        with mock.patch("supervisor.tokens.child", lambda home, platform, t: mock.Mock(kind="closing") if t in ("c" * 32, "d" * 32, "e" * 32) else None):
            self.call("take", "--cell", "F01", token="d" * 32)
            for other in ("c", "e"):
                State(self.home).write(use.note_name(other * 32), {"schema": 1, "session": other * 32, "nonce": self.nonce})
            self.assertEqual(self.call("adb", "-s", "p", "shell", "pm", "path", "x")[1]["state"], "ran")
            self.assertEqual(self.call("adb", "reboot")[1]["state"], "refused")

    def test_the_holders_own_refusal_reaches_the_main_session(self):
        self.bridge("m1")
        with mock.patch("supervisor.tokens.child", lambda home, platform, t: mock.Mock(kind="closing") if t in ("c" * 32, "d" * 32) else None):
            self.call("take", "--cell", "F01", token="c" * 32)
            State(self.home).write(use.note_name("d" * 32), {"schema": 1, "session": "d" * 32, "nonce": self.nonce})
            code, got = self.call("adb", "-s", "p", "install", "-r", str(self.tmp / "x.apk"))
        self.assertEqual((code, got["state"]), (1, "refused"))
        self.assertIn("phone folder", got["why"])

    def test_a_take_that_reaches_no_arbiter_leaves_no_note(self):
        with mock.patch.object(use, "bridge_host", lambda obj: None):
            self.assertEqual(self.call("take", "--cell", "F01")[1]["state"], "refused")
        self.assertEqual(notes(self.home), [])

    def test_a_stale_note_of_the_main_session_does_not_stop_it_serving(self):
        self.bridge("m1")
        self.call("take", "--cell", "F01")
        Arbiter(self.home).release(host=HOST, session="a" * 32, nonce=self.nonce)
        with self.child():
            self.call("take", "--cell", "F02", token="c" * 32)
            self.assertEqual(self.call("adb", "-s", "p", "shell", "pm", "path", "x")[1]["state"], "ran")

    def test_two_sessions_that_ended_are_both_released(self):
        self.bridge("m2")
        self.call("take", "--cell", "F01")
        with self.child():
            self.call("take", "--cell", "F02", token="c" * 32)
        chore = use.chore(self.home, HOST, self.nonce, lambda: set(), lambda: self.view())
        self.answer = Call(0, json.dumps({"state": "free"}), "")
        self.assertIsNone(chore())
        self.assertEqual(notes(self.home), [])


class BridgeTests(ArbiterCase):
    """The chore of the supervisor whose machine has the phone."""

    def setUp(self):
        super().setUp()
        self.read, self.said = 0, {HOST: replace(beat(1), nonce="n7")}
        self.machine = "m1"
        self.bridge = Bridge(self.arbiter, HOST, lambda: {**VERSION_ONE, "phone_bridge_machine": self.machine}, self.beats, interval_s=120,
                             monotonic=lambda: self.now)

    def beats(self):
        self.read += 1
        if isinstance(self.said, Exception):
            raise self.said
        return self.said

    def test_it_sweeps_at_the_cadence_and_only_a_hold(self):
        self.bridge.step()
        self.assertEqual(self.read, 0)                       # free: nothing to ask about
        self.take()
        self.assertIn("another supervisor", self.bridge.step() or "")
        self.take()
        self.assertIsNone(self.bridge.step())
        self.now += 121
        self.assertIsNotNone(self.bridge.step())

    def test_a_machine_that_has_no_phone_sweeps_nothing(self):
        self.machine = "m2"
        self.take()
        self.bridge.step()
        self.assertEqual((self.read, self.arbiter.holder()["host"]), (0, HOST))

    def test_no_answer_releases_nothing(self):
        self.take()
        self.said = Unread("no route")
        self.assertIn("no route", self.bridge.step())
        self.assertIsNotNone(self.arbiter.holder())

    def test_beats_that_cannot_be_read_stay_a_condition_between_sweeps(self):
        # The cycle escalates a condition that lasts past its grace, so it must not blink off.
        self.take()
        self.said = Unread("no route")
        self.assertIn("no route", self.bridge.step())
        self.now += 10
        self.assertIn("no route", self.bridge.step() or "")
        self.assertEqual(self.read, 1)

    def test_a_condition_ends_when_a_sweep_reads_the_beats_again(self):
        self.take()
        self.said = Unread("no route")
        self.assertIn("no route", self.bridge.step())
        self.said = {HOST: replace(beat(1), nonce="n1")}      # the holder's own supervisor: nothing to release
        self.now += 121
        self.assertIsNone(self.bridge.step())
        self.now += 10
        self.assertIsNotNone(self.arbiter.holder())
        self.assertIsNone(self.bridge.step())

    def test_a_release_is_said_once(self):
        self.take()
        self.assertIn("another supervisor", self.bridge.step() or "")
        self.take()
        self.now += 10
        self.assertIsNone(self.bridge.step())

    def test_the_supervisor_sweeps_with_the_beats_where_it_writes_them(self):
        # The beat goes to the snapshot store, never to the repository of the ledger.
        import tempfile
        from pathlib import Path
        from commands import register
        from supervisor import process
        from supervisor.config import Config
        from tests.support import git
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store, ledger = tmp / "store.git", tmp / "ledger.git"
            for bare in (store, ledger):
                git(tmp, "init", "-q", "--bare", str(bare))
            config = Config(ledger.as_uri(), "control", [], "ORG/vadgr-docs", store.as_uri())
            self.assertIsNone(register.heartbeat(config.store_url, HOST, "running", "", nonce="n7"))
            bridge = process.bridge_of(tmp / "home", HOST, config, lambda: None, {"stale_limit_s": 1200,
                                                                                  "lease_renewal_interval_s": 120})
            self.assertEqual(bridge._beats()[HOST].nonce, "n7")

    def test_without_a_map_nothing_is_swept(self):
        bridge = Bridge(self.arbiter, HOST, lambda: None, self.beats, interval_s=120, monotonic=lambda: self.now)
        self.take()
        self.assertIsNone(bridge.step())


class DeviceCase(TokenCase):
    def setUp(self):
        super().setUp()
        self.said, self.asked = {}, []
        self.device = Device(self.home, self.adb)
        self.tools = Tools(None, worktree=str, push_url=str, phone=self.device)
        self.apk = b"the build"
        self.sha = hashlib.sha256(self.apk).hexdigest()
        folder = self.home / "artifacts" / "phone"
        folder.mkdir(parents=True)
        (folder / f"{self.sha}.apk").write_bytes(self.apk)

    def adb(self, *args):
        self.asked.append(args)
        return self.said.get(" ".join(args[2:]), (1, ""))

    FIELDS = {"install-build": {"device": "phone", "package": "dev.vadgr.app", "artifact": ""}, "pairing-code": {"device": "phone", "request": "a" * 32}}

    def look(self, kind, **kw):
        return KINDS[kind].look(self.tools, {**self.FIELDS[kind], **kw}).state

    def command(self, kind, **kw):
        return KINDS[kind].command(self.tools, {**self.FIELDS[kind], **kw})


class InstallTests(DeviceCase):
    def test_the_hash_of_the_installed_package_decides(self):
        self.said["shell pm path dev.vadgr.app"] = (0, "package:/data/app/base.apk\n")
        for said, want in ((f"{self.sha}  /data/app/base.apk", "done"), (f"{'0' * 64}  /data/app/base.apk", "absent")):
            self.said["shell sha256sum /data/app/base.apk"] = (0, said)
            self.assertEqual(self.look("install-build", artifact=self.sha), want)

    def test_a_package_that_is_not_there_is_absent_and_no_answer_is_unknown(self):
        self.said["shell pm path dev.vadgr.app"] = (0, "")
        self.assertEqual(self.look("install-build", artifact=self.sha), "absent")
        # Android's pm path says nothing and ends 1 for a package that is not there.
        self.said["shell echo reached"] = (0, "reached\n")
        self.said["shell pm path dev.vadgr.app"] = (1, "")
        self.assertEqual(self.look("install-build", artifact=self.sha), "absent")
        self.said["shell pm path dev.vadgr.app"] = (1, "Error: something")
        self.assertEqual(self.look("install-build", artifact=self.sha), "unknown")
        del self.said["shell echo reached"]
        for said in ((1, ""), None):
            self.said["shell pm path dev.vadgr.app"] = said
            self.assertEqual(self.look("install-build", artifact=self.sha), "unknown")
        self.said["shell pm path dev.vadgr.app"] = (0, "package:/data/app/base.apk\n")
        self.said["shell sha256sum /data/app/base.apk"] = (0, "no such tool")
        self.assertEqual(self.look("install-build", artifact=self.sha), "unknown")

    def test_the_bytes_are_those_of_the_hash(self):
        self.assertEqual(self.command("install-build", artifact=self.sha)[-3:], ["install", "-r", str(self.home / "artifacts" / "phone" / f"{self.sha}.apk")])
        for bad in ("0" * 64, "x", "../" + self.sha):
            with self.assertRaises(ValueError):
                self.command("install-build", artifact=bad)
        (self.home / "artifacts" / "phone" / f"{self.sha}.apk").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.command("install-build", artifact=self.sha)

    def test_names_that_are_none(self):
        for kw in ({"device": "a;b"}, {"package": "a b"}, {"device": "-s"}):
            self.assertEqual(self.look("install-build", artifact=self.sha, **kw), "unknown", kw)
            with self.assertRaises(ValueError):
                self.command("install-build", artifact=self.sha, **kw)


class PairingTests(DeviceCase):
    def setUp(self):
        super().setUp()
        self.db = self.home / "vadgr.db"
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE devices (id TEXT)")
            db.execute("INSERT INTO devices VALUES ('one')")
            db.commit()
        self.request()

    def request(self, **kw):
        State(self.home).write(f"pairing/{'a' * 32}", {"schema": 1, "code": "AB12CD34", "database": str(self.db), "before": 1, **kw})

    def pair(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO devices VALUES ('two')")
            db.commit()

    def test_it_is_sent_at_most_once(self):
        self.assertTrue(KINDS["pairing-code"].at_most_once)
        self.assertFalse(KINDS["install-build"].at_most_once)

    def test_the_daemons_own_record_decides(self):
        self.assertEqual(self.look("pairing-code"), "absent")
        self.pair()
        self.assertEqual(self.look("pairing-code"), "done")

    def test_a_record_that_cannot_be_read_is_unknown(self):
        self.request(database=str(self.home / "none.db"))
        self.assertEqual(self.look("pairing-code"), "unknown")
        self.assertFalse((self.home / "none.db").exists())
        for kw in ({"before": "1"}, {"code": 5}):
            self.request(**kw)
            self.assertEqual(self.look("pairing-code"), "unknown", kw)
        self.assertEqual(self.look("pairing-code", request="b" * 32), "unknown")

    def test_the_code_is_typed_and_is_in_no_key_and_no_field(self):
        command = self.command("pairing-code")
        self.assertEqual(command[-4:], ["shell", "input", "text", "AB12CD34"])
        self.assertNotIn("AB12CD34", json.dumps(self.FIELDS["pairing-code"]) + key("pairing-code", self.FIELDS["pairing-code"]))

    def test_a_code_that_is_none_is_not_typed(self):
        for code in ("ab;reboot", "", "A" * 40, "$(x)"):
            self.request(code=code)
            with self.assertRaises(ValueError):
                self.command("pairing-code")


class ChildTests(TokenCase):
    """A closing child asks the main session for an effect, by a file."""

    def setUp(self):
        super().setUp()
        self.entry()
        self.child = "c" * 32
        self.alive = True
        patch = mock.patch("supervisor.tokens.child", lambda home, platform, token: mock.Mock(kind=self.kind, item="item-1") if token == self.child and self.alive else None)
        patch.start()
        self.addCleanup(patch.stop)
        self.kind = "closing"

    def ask(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ask.main([*argv, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def want(self, kind="install-build", token=None, **fields):
        fields = fields or {"device": "phone", "package": "p", "artifact": "a"}
        pairs = [part for k, v in fields.items() for part in ("--field", f"{k}={v}")]
        return self.ask("effect", token or self.child, "--kind", kind, *pairs)

    def listed(self):
        return self.ask("effects", "--nonce", self.nonce, "--token", "a" * 32)[1]["effects"]

    def test_a_closing_child_asks_and_the_main_session_sees_it(self):
        code, got = self.want()
        self.assertEqual((code, got["state"]), (0, "asked"), got)
        ((one,),) = [self.listed()]
        self.assertEqual((one["id"], one["kind"], one["item"], one["child"]), (got["effect"], "install-build", "item-1", self.child))

    def test_three_children_that_ask_for_one_build_ask_once(self):
        one = self.want()[1]["effect"]
        self.assertEqual(self.want()[1]["effect"], one)
        self.assertEqual(len(self.listed()), 1)

    def test_nothing_else_and_nobody_else(self):
        self.assertEqual(self.want("push-branch", repo="x")[1]["state"], "refused")
        self.assertEqual(self.want(token="d" * 32)[1]["state"], "refused")
        self.assertEqual(self.want(x="y")[1]["state"], "refused")
        self.kind = "review"
        self.assertEqual(self.want()[1]["state"], "refused")
        self.assertEqual(self.listed(), [])

    def test_the_answer_reaches_the_child_and_closes_it(self):
        name = self.want()[1]["effect"]
        self.assertEqual(self.ask("effect-answer", name)[1]["state"], "waiting")
        code, _ = self.ask("effect-done", name, "--result", "done", "--why", "", "--nonce", self.nonce, "--token", "a" * 32)
        self.assertEqual((code, self.ask("effect-answer", name)[1]["state"]), (0, "done"))
        self.assertEqual(self.listed(), [])

    def answered(self, name, result):
        self.ask("effect-done", name, "--result", result, "--why", "", "--nonce", self.nonce, "--token", "a" * 32)

    def test_an_install_asked_again_is_looked_at_again(self):
        for result in ("failed", "done"):
            name = self.want()[1]["effect"]
            self.answered(name, result)
            self.assertEqual(self.want()[1]["effect"], name)
            self.assertEqual(self.ask("effect-answer", name)[1]["state"], "waiting", result)
            self.assertEqual([e["id"] for e in self.listed()], [name], result)

    def test_a_code_asked_again_is_the_first_answer(self):
        name = self.want("pairing-code", device="p", request="0" * 32)[1]["effect"]
        self.answered(name, "done")
        self.want("pairing-code", device="p", request="0" * 32)
        self.assertEqual((self.ask("effect-answer", name)[1]["state"], self.listed()), ("done", []))

    def test_what_an_ended_child_asked_is_not_served(self):
        self.want()
        self.alive = False
        self.assertEqual(self.listed(), [])

    def test_what_an_ended_child_asked_is_served_for_the_next_that_asks(self):
        name = self.want()[1]["effect"]
        self.alive = False
        later = "d" * 32
        with mock.patch("supervisor.tokens.child", lambda home, platform, token: mock.Mock(kind="closing", item="item-1") if token == later else None):
            self.assertEqual(self.want(token=later)[1]["effect"], name)
            ((one,),) = [self.listed()]
        self.assertEqual((one["id"], one["child"]), (name, later))

    def test_only_the_main_session_answers(self):
        name = self.want()[1]["effect"]
        for token in ("f" * 32, self.child):
            self.assertEqual(self.ask("effect-done", name, "--result", "done", "--why", "", "--nonce", self.nonce, "--token", token)[1]["state"], "refused")
        self.assertEqual(len(self.listed()), 1)


class AuthorityTests(TokenCase):
    def test_the_phone_effects_are_of_an_item_that_this_host_holds_or_closes(self):
        self.assign()
        view = self.view()
        view.refresh()
        a = authority.Authority(view, HOST, "ORG/docs")
        for kind, fields in (("install-build", {"device": "p", "package": "x", "artifact": "y"}), ("pairing-code", {"device": "p", "request": "r"})):
            self.assertIsNone(a.why_not(kind, fields, authority.work_claim("item-1", 3)))
            self.assertIsNotNone(a.why_not(kind, fields, authority.work_claim("item-1", 2)))
            self.assertIsNotNone(a.why_not(kind, fields, authority.request_claim("0" * 12)))
        self.mine.append("request", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": "q", "what": "closing", "host": HOST, "repo": REPO,
                                     "branch": "b"})
        self.mine.push()
        view.refresh()
        from obligations.named import named
        (one,) = named(view.all_records(), HOST)
        self.assertIsNone(a.why_not("install-build", {"device": "p", "package": "x", "artifact": "y"}, authority.request_claim(one.id)))
        self.assertIsNotNone(a.why_not("push-branch", {"repo": REPO, "branch": f"{HOST}/x", "commit": "c"}, authority.request_claim(one.id)))

    def test_a_review_request_claims_no_phone_effect(self):
        self.assign()
        view = self.view()
        a = authority.Authority(view, HOST, "ORG/docs")
        self.mine.append("request", {"item": "item-1", "epoch": 3, "head": "a" * 40, "qualified": "q", "what": "code-review",
                                     "host": HOST, "repo": REPO, "branch": "b"})
        self.mine.push()
        view.refresh()
        from obligations.named import named
        (one,) = named(view.all_records(), HOST)
        self.assertIsNotNone(a.why_not("install-build", {"device": "p", "package": "x", "artifact": "y"}, authority.request_claim(one.id)))
        self.assertIsNotNone(a.why_not("pairing-code", {"device": "p", "request": "r"}, authority.request_claim(one.id)))


if __name__ == "__main__":
    unittest.main()
