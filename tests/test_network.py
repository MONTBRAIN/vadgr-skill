import contextlib
import io
import unittest
from unittest import mock

from tests.control_support import VERSION_ONE, ControlCase, host, host_map
from tests.test_status import FakeView, record

from commands import network as N
from commands import probes as P
from commands.view import Halt

PASS, FAIL = P.Probe("pass", ""), P.Probe("fail", "why")


def node(name: str, last: int, online: bool = True) -> P.Node:
    return P.Node(name, [f"100.64.0.{last}"], online)


ALL = [node("M1-GUEST", 5), node("M2", 2)]


class FakeRun:
    """Answers as the tools do: which addresses answer, and which logins work."""

    def __init__(self, here="M1", peers=(), silent=(), login="vadgr-bot", agent=True, tailnet=True):
        self.here, self.peers, self.silent = here, list(peers), set(silent)
        self.login, self.agent, self.tailnet_up = login, agent, tailnet
        self.pinged: list[str] = []

    def __call__(self, args, timeout_s):
        import json
        if args[:2] == ["tailscale", "status"]:
            if not self.tailnet_up:
                return P.Call(None, "", "not installed")
            as_json = lambda n: {"HostName": n.name, "TailscaleIPs": n.addresses, "Online": n.online}  # noqa: E731
            return P.Call(0, json.dumps({
                "BackendState": "Running", "Self": as_json(node(self.here, 1)),
                "Peer": {str(i): as_json(p) for i, p in enumerate(self.peers)}}), "")
        if args[:2] == ["tailscale", "ping"]:
            self.pinged.append(args[-1])
            return P.Call(1, "", "timed out") if args[-1] in self.silent else P.Call(0, "", "")
        if args[0] == "gh":
            return P.Call(0, self.login, "")
        return P.Call(0, json.dumps({"loggedIn": self.agent}), "")


def lines(view=None, run=None, phone=PASS, **kwargs) -> list[str]:
    view = view or FakeView()
    run = run or FakeRun(peers=ALL)
    return N.render(N.gather(view, run, lambda: phone), **kwargs)


class ScreenTests(unittest.TestCase):
    def test_network_groups_hosts_by_machine(self):
        view = FakeView(records={"vadgr-win-01": [record("vadgr-win-01", "event", 120)]})
        self.assertEqual(lines(view), [
            "conductor win-01 #4",
            "m1",
            " win-01   answers 2m [C]",
            " wsl-01   answers -",
            " linux-01 answers -",
            "m2",
            " macos-01 answers -",
            "here: tailnet pass github pass",
            "      agent pass",
            "phone m2 not run",
        ])

    def test_a_retired_host_is_named_after_the_phone(self):
        gone = record("vadgr-win-01", "retirement", 60)
        gone.body.update({"host": "vadgr-macos-01", "reason": "x"})
        # The conductor that wrote it may have left the map since.
        out = lines(FakeView(records={"vadgr-linux-09": [gone]}))
        self.assertEqual(out[-2:], ["phone m2 not run", "retired: macos-01"])

    def test_halt_comes_first(self):
        self.assertEqual(lines(FakeView(halt=Halt("O", "stop")))[0], "HALT by O: stop")

    def test_no_lease_prints_no_conductor(self):
        self.assertFalse(any("conductor" in l or "[C]" in l for l in lines(FakeView(holder=None))))

    def test_a_silent_machine_and_a_missing_machine_are_told_apart(self):
        silent = lines(run=FakeRun(peers=[node("M2", 2)], silent=["100.64.0.2"]))
        missing = lines(run=FakeRun(peers=[]))
        self.assertIn(" macos-01 silent -", silent)
        self.assertIn(" macos-01 not on tailnet -", missing)

    def test_a_guest_is_its_own_node(self):
        out = lines(run=FakeRun(peers=ALL, silent=["100.64.0.5"]))
        self.assertEqual([l for l in out if "01   answers" in l or "linux" in l],
                         [" win-01   answers - [C]", " wsl-01   answers -", " linux-01 silent -"])
        inside = lines(run=FakeRun(here="M1-GUEST", peers=[node("M1", 1), node("M2", 2)], silent=["100.64.0.1"]))
        self.assertIn(" linux-01 answers -", inside)
        self.assertIn(" win-01   silent - [C]", inside)

    def test_two_hosts_with_one_name_are_pinged_once(self):
        run = FakeRun(here="M2", peers=[node("M1", 1), node("M1-GUEST", 5)])
        lines(run=run)
        self.assertEqual(sorted(run.pinged), ["100.64.0.1", "100.64.0.5"])

    def test_a_ping_decides_not_the_online_flag(self):
        self.assertIn(" macos-01 answers -", lines(run=FakeRun(peers=[node("M2", 2, online=False)])))
        self.assertIn(" macos-01 silent -",
                      lines(run=FakeRun(peers=[node("M2", 2, online=True)], silent=["100.64.0.2"])))

    def test_names_match_without_case(self):
        out = lines(run=FakeRun(here="m1", peers=[node("m2", 2)]))
        self.assertIn(" macos-01 answers -", out)
        self.assertFalse(any("not a host" in l for l in out))

    def test_two_nodes_with_one_name_are_one_host(self):
        run = FakeRun(here="M1", peers=[node("M1", 9), node("M2", 2), node("M2", 3)], silent=["100.64.0.2"])
        out = lines(run=run)
        self.assertIn(" win-01   answers - [C]", out)
        self.assertIn(" macos-01 answers -", out)
        self.assertFalse(any("not a host" in l for l in out))

    def test_this_machine_is_not_pinged(self):
        run = FakeRun(peers=[node("M2", 2)])
        lines(run=run)
        self.assertEqual(run.pinged, ["100.64.0.2"])

    def test_a_foreign_node_is_not_a_host_and_is_not_pinged(self):
        run = FakeRun(peers=[node("M2", 2), node("printer", 7)])
        self.assertEqual(lines(run=run)[-1], "printer not a host")
        self.assertNotIn("100.64.0.7", run.pinged)

    def test_without_a_tailnet_no_machine_is_called_missing(self):
        out = lines(run=FakeRun(tailnet=False))
        self.assertIn(" win-01   not run - [C]", out)
        self.assertIn(" macos-01 not run -", out)
        self.assertFalse(any("not on tailnet" in l or "not a host" in l for l in out))
        self.assertIn("here: tailnet fail github pass", out)

    def test_connector_failures(self):
        out = lines(run=FakeRun(peers=[node("M2", 2)], login="the-owner", agent=False))
        self.assertIn("here: tailnet pass github fail", out)
        self.assertIn("      agent fail", out)
        self.assertNotIn("the-owner", "\n".join(out))

    def test_another_hosts_connectors_are_not_run(self):
        text = "\n".join(lines())
        self.assertEqual(text.count("github"), 1)
        self.assertEqual(text.count("agent"), 1)

    def test_the_phone_with_its_holder_from_the_bridge_hosts_record(self):
        said = {"holder": {"host": "vadgr-linux-01", "cell": "M-PAIR-1"}, "reachable": True, "why": ""}
        view = FakeView(records={"vadgr-macos-01": [record("vadgr-macos-01", "phone", 30, said)]})
        self.assertIn("phone m2 not run held linux-01 M-PAIR-1", lines(view))
        free = FakeView(records={"vadgr-macos-01": [record("vadgr-macos-01", "phone", 30, {**said, "holder": None})]})
        self.assertIn("phone m2 not run free", lines(free))

    def test_the_phone_is_probed_only_on_the_bridge_machine(self):
        self.assertIn("phone m2 not run", lines())
        for phone, word in ((PASS, "pass"), (FAIL, "fail")):
            self.assertIn(f"phone m2 {word}", lines(run=FakeRun(here="M2", peers=[node("M1", 2)]), phone=phone))
        # On a machine that carries a guest, the guest's own port is not the bridge.
        obj = host_map([host("vadgr-win-01", "m1", "windows", (20000, 20099)),
                        host("vadgr-linux-01", "m1", "linux", (20100, 20199), hostname="GUEST")])
        self.assertIn("phone m1 pass", lines(FakeView(hosts=obj), FakeRun(here="M1", peers=[node("GUEST", 5)])))
        self.assertIn("phone m1 not run", lines(FakeView(hosts=obj), FakeRun(here="GUEST", peers=[node("M1", 1)])))
        guest_first = host_map([host("vadgr-wsl-01", "m1", "wsl", (20100, 20199), hostname="GUEST"), host("vadgr-win-01", "m1", "windows", (20000, 20099))])
        self.assertIn("phone m1 pass", lines(FakeView(hosts=guest_first), FakeRun(here="M1", peers=[node("GUEST", 5)])))
        called = []
        N.gather(FakeView(), FakeRun(), lambda: called.append(1) or PASS)
        self.assertEqual(called, [])

    def test_a_machine_outside_the_map_is_not_a_host(self):
        run = FakeRun(here="LAPTOP", peers=[node("M1", 1), node("M2", 2)])
        out = lines(run=run)
        self.assertIn("here: not a host", out)
        self.assertNotIn("LAPTOP not a host", out)
        self.assertFalse(any("github" in l for l in out))

    def test_words_are_the_projects_words(self):
        text = "\n".join(lines(run=FakeRun(tailnet=False))).lower()
        for word in ("deferred", "healthy", "stuck", "heartbeat", "retired"):
            self.assertNotIn(word, text)

    def test_escapes_in_a_node_name_never_reach_the_screen(self):
        out = lines(run=FakeRun(peers=[node("M2", 2), node("x" + chr(27) + "[2J" + chr(10), 7)]))
        self.assertTrue(all(32 <= ord(c) < 127 for l in out for c in l))

    def test_network_fits_a_phone(self):
        hosts = [host(f"vadgr-win-{n:02d}", f"m{n}", "windows", (20000, 20099),
                      "primary" if n == 1 else "backup") for n in range(1, 16)]
        view = FakeView(hosts=host_map(hosts), halt=Halt("O" * 50, "w" * 50))
        out = lines(view, FakeRun(peers=[node("n" * 70 + str(n), n) for n in range(20)]))
        self.assertLessEqual(len(out), 15)
        self.assertTrue(all(len(l) <= 40 for l in out))
        self.assertTrue(out[0].startswith("HALT"))
        self.assertTrue(any(l.startswith("here:") for l in out))
        self.assertTrue(any(l.startswith("phone") for l in out))
        self.assertEqual(out[-1], "+20 not a host")
        self.assertTrue(any(l.startswith("+") and "machines" in l for l in out))

    def test_hosts_fold_into_their_machine_before_a_machine_is_left_out(self):
        hosts = [host(f"vadgr-{p}-{m}", f"m{m}", p, ports, "primary" if m == 1 else "backup")
                 for m in range(1, 6) for p, ports in (("windows", (20000, 20099)), ("linux", (20100, 20199)))]
        out = lines(FakeView(hosts=host_map(hosts)), FakeRun(peers=[node(f"M{n}", n) for n in range(2, 6)]))
        self.assertIn("m1 answers 2 hosts -", out)
        self.assertIn("m5 answers 2 hosts -", out)
        self.assertLessEqual(len(out), 15)


    def test_foreign_names_stay_when_folded_hosts_leave_room(self):
        hosts = [host(f"vadgr-{p}-{m}", f"m{m}", p, ports, "primary" if m == 1 else "backup")
                 for m in range(1, 6) for p, ports in (("windows", (20000, 20099)), ("linux", (20100, 20199)))]
        peers = [node(f"M{n}", n) for n in range(2, 6)] + [node("printer", 8), node("camera", 9)]
        out = lines(FakeView(hosts=host_map(hosts)), FakeRun(peers=peers))
        self.assertIn("m5 answers 2 hosts -", out)
        self.assertEqual(out[-2:], ["printer not a host", "camera not a host"])

    def test_a_folded_machine_says_how_many_of_its_hosts_answer(self):
        hosts = [host(f"vadgr-{p}-{m}", f"m{m}", p, ports, "primary" if m == 1 else "backup", hostname=f"{p}{m}")
                 for m in range(1, 6) for p, ports in (("windows", (20000, 20099)), ("linux", (20100, 20199)))]
        peers = [node(h["hostname"], n) for n, h in enumerate(hosts, 20)]
        out = lines(FakeView(hosts=host_map(hosts)), FakeRun(here="windows1", peers=peers, silent=["100.64.0.21"]))
        self.assertIn("m1 1/2 answer -", out)
        self.assertIn("m2 answers 2 hosts -", out)


class OneHostTests(unittest.TestCase):
    def one(self, name, run=None, view=None, phone=PASS, platform="windows"):
        self.run = run or FakeRun(peers=ALL)
        with mock.patch.object(N, "host_platform", lambda: platform):
            return N.one_host(view or FakeView(), self.run, lambda: phone, name)

    def test_this_host_with_its_connectors(self):
        view = FakeView(records={"vadgr-win-01": [record("vadgr-win-01", "event", 120)]})
        got = self.one("win-01", view=view)
        self.assertEqual((got.code, got.lines), (0, [
            "vadgr-win-01, windows on m1", "answers", "newest record 2m ago", "conductor #4",
            "tailnet pass", "github pass", "agent pass"]))
        self.assertEqual(self.run.pinged, [])
        self.assertEqual(self.one("vadgr-win-01", view=view).lines, got.lines)

    def test_every_reason_is_whole(self):
        why = "the service answered with an error that is longer than one line of a phone"
        run = FakeRun(peers=ALL, login="the-owner", agent=False)
        got = self.one("win-01", run)
        text = " ".join(got.lines)
        self.assertIn("github fail: the login is not the machine account", text)
        self.assertIn("agent fail: ", text)
        self.assertNotIn("the-owner", text)
        with mock.patch.object(P, "answers", lambda run, node: P.Probe("fail", why)):
            long = self.one("macos-01")
        self.assertIn(f"silent: {why}", " ".join(long.lines))
        self.assertTrue(all(len(line) <= 40 for line in got.lines + long.lines))

    def test_another_host_is_asked_alone_and_none_of_its_connectors(self):
        got = self.one("macos-01")
        self.assertEqual((got.code, got.lines), (0, ["vadgr-macos-01, macos on m2", "answers", "no record"]))
        self.assertEqual(self.run.pinged, ["100.64.0.2"])

    def test_any_node_of_the_name_decides(self):
        run = FakeRun(peers=[node("M2", 2), node("M2", 3)], silent=["100.64.0.2"])
        self.assertIn("answers", self.one("macos-01", run).lines)
        silent = FakeRun(peers=[node("M2", 2), node("M2", 3)], silent=["100.64.0.2", "100.64.0.3"])
        self.assertIn("silent: timed out", self.one("macos-01", silent).lines)

    def test_a_host_that_is_not_there(self):
        self.assertIn("not on tailnet", self.one("macos-01", FakeRun(peers=[])).lines)
        self.assertIn("not run: not installed", self.one("macos-01", FakeRun(tailnet=False)).lines)

    def test_wsl_is_not_the_windows_host_of_its_machine(self):
        self.assertIn("github pass", self.one("win-01").lines)
        self.assertNotIn("github pass", self.one("wsl-01").lines)
        self.assertIn("github pass", self.one("wsl-01", platform="wsl").lines)

    def test_without_a_tailnet_this_host_is_known_by_its_own_name(self):
        with mock.patch.object(N, "os_hostname", lambda platform: "m1"):
            text = " ".join(self.one("win-01", FakeRun(tailnet=False)).lines)
        for part in ("not run: not installed", "tailnet fail: not installed", "github pass"):
            self.assertIn(part, text)
        with mock.patch.object(N, "os_hostname", lambda platform: None):
            self.assertNotIn("github", " ".join(self.one("win-01", FakeRun(tailnet=False)).lines))

    def test_the_phone_on_its_own_machine_alone(self):
        said = {"holder": {"host": "vadgr-linux-01", "cell": "M-PAIR-1"}, "reachable": True, "why": ""}
        view = FakeView(records={"vadgr-macos-01": [record("vadgr-macos-01", "phone", 30, said)]})
        got = self.one("macos-01", FakeRun(here="M2", peers=[node("M1", 1)]), view, phone=P.Probe("fail", "no device"), platform="macos")
        self.assertEqual(got.lines[-2:], ["phone fail: no device", "phone held linux-01 M-PAIR-1"])
        self.assertEqual(got.facts["phone_holder"], "held linux-01 M-PAIR-1")
        for name, run, platform in (("macos-01", None, "windows"), ("win-01", None, "windows")):
            called = []
            with mock.patch.object(N, "host_platform", lambda: platform):
                N.one_host(view, run or FakeRun(peers=ALL), lambda: called.append(1) or PASS, name)
            self.assertEqual(called, [], name)

    def test_halt_comes_first_and_a_record_with_no_time_is_said(self):
        view = FakeView(halt=Halt("O", "stop"), records={"vadgr-macos-01": [record("vadgr-macos-01", "event", 0, at="soon")]})
        got = self.one("macos-01", view=view)
        self.assertEqual((got.lines[0], got.lines[-1]), ("HALT by O: stop", "its newest record has no time"))
        self.assertEqual((got.facts["halt"], got.facts["phone_holder"]), ({"who": "O", "why": "stop"}, None))

    def test_a_name_that_is_no_host_lists_them(self):
        got = self.one("mac")
        self.assertEqual(got.code, 1)
        self.assertEqual(" ".join(got.lines), "mac is no host. Hosts: win-01, wsl-01, linux-01, macos-01")
        self.assertEqual(self.run.pinged, [])

    def test_a_whole_id_is_before_a_short_name(self):
        hosts = [host("vadgr-vadgr-x", "m1", "windows", (20000, 20099)), host("vadgr-x", "m2", "linux", (20000, 20099))]
        self.assertEqual([self.one(name, view=FakeView(host_map(hosts))).facts.get("host_id")
                          for name in ("vadgr-x", "vadgr-vadgr-x", "x")], ["vadgr-x", "vadgr-vadgr-x", "vadgr-x"])

    def test_the_facts_are_the_same(self):
        got = self.one("win-01", FakeRun(peers=ALL, login="x"))
        self.assertEqual((got.facts["host_id"], got.facts["state"], got.facts["conductor"], got.facts["here"]["github"]),
                         ("vadgr-win-01", "answers", 4, {"result": "fail", "why": "the login is not the machine account"}))


class CommandTests(ControlCase):
    def test_one_host(self):
        self.joined("vadgr-win-01")
        with mock.patch.object(P, "run_tool", FakeRun(peers=ALL)), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(N.main(["--clone", str(self.any_clone()), "--host", "macos-01"]), 0)
        self.assertEqual(out.getvalue().splitlines()[:2], ["vadgr-macos-01, macos on m2", "answers"])

    def run_main(self, clone, run) -> tuple[int, list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(P, "run_tool", run), mock.patch.object(P, "phone", lambda: PASS):
            code = N.main(["--clone", str(clone)])
        return code, out.getvalue().splitlines()

    def test_the_command_reads_the_real_ledger(self):
        self.joined("vadgr-win-01")
        code, out = self.run_main(self.any_clone(), FakeRun(peers=[node("M2", 2)]))
        self.assertEqual((code, out[0], out[1]), (0, "conductor win-01 #1", "m1"))

    def test_unreadable_ledger_still_probes_and_exits_7(self):
        self.joined("vadgr-win-01")
        clone = self.any_clone()
        self.run_main(clone, FakeRun(peers=[node("M2", 2)]))
        self.remote.rename(self.tmp / "away.git")
        run = FakeRun(peers=[node("M2", 2)], silent=["100.64.0.2"])
        code, out = self.run_main(clone, run)
        self.assertEqual(code, 7)
        self.assertRegex(out[0], r"^LEDGER UNREADABLE, state from \d+s ago$")
        self.assertIn(" macos-01 silent -", out)
        self.assertLessEqual(len(out), 15)

    def test_no_valid_host_map_exits_1(self):
        self.joined("vadgr-win-01")
        self.owner_writes("hosts.json", "{", "bad")
        code, out = self.run_main(self.any_clone(), FakeRun())
        self.assertEqual((code, out), (1, ["conductor win-01 #1", "no valid host map"]))

    def test_never_fetched_exits_7_with_the_label_alone(self):
        code, out = self.run_main(self.any_clone(), FakeRun())
        self.assertEqual((code, out), (7, ["LEDGER UNREADABLE, never fetched"]))


if __name__ == "__main__":
    unittest.main()
