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


class CommandTests(ControlCase):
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
