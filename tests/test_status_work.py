import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path

from tests.control_support import ControlCase, host, host_map
from tests.test_status import FakeView as View
from tests.test_work import HEAD, LINUX, MAC, NOW, WIN, WSL, ask, assigned, cell, item, rec

from commands import status as S
from commands import views as V
from commands.gone import retired
from commands.view import Halt
from fleet.verdicts import owes
from ledger import lease as L
from ledger.records import Record
from obligations.named import by_item
from verify import cells


class FakeView(View):
    def now(self):
        return NOW


def admitted(*hosts):
    return [rec("setup", {"state": "admitted"}, h, 60) for h in hosts or (WIN, WSL, LINUX, MAC)]


def view(*records, **kw):
    by_host = {}
    for r in records:
        by_host.setdefault(r.host, []).append(r)
    return FakeView(records=by_host, **kw)


def screen(*records, height=15, **kw):
    return S.render(S.gather(view(*records, **kw)), height=height)


def stale(host_id):
    return rec("first-stale", {"host": host_id, "state": "open", "date": "2026-12-01T09:00:00Z", "why": ""})


class ScreenTests(unittest.TestCase):
    def test_the_work_on_the_screen(self):
        out = screen(*admitted(), assigned(), item("i1", "proving"), assigned("i2"), item("i2", "blocked", why="no phone", age_s=14400, repo="o/vadgr-mobile", minor="0.5.1"),
                     assigned("i3", host=LINUX), item("i3", "ready", minor="0.8.1", repo="o/vadgr-computer-use", host=LINUX),
                     ask(WSL, ("A", "B"), platform="wsl"), ask(MAC), cell("A"), ask(MAC, ("B",), name="i3", by=LINUX), stale(MAC))
        self.assertEqual(out, [
            "iter 14",
            "mobile 0.5.1 blocked 4h no phone",
            "vadgr 0.4.9 proving",
            "computer-use 0.8.1 ready",
            "win-01   [C] healthy 1m m1 blocked +1",
            "wsl-01   idle 1m m1 cells 0/6",
            "linux-01 idle 1m m1 ready",
            "macos-01 away 1m m2 cells 3/6",
            "owes: wsl-01 6 cells computer-use",
            "owes: macos-01 3 cells computer-use",
            "ceiling L4, brake -",
            "lessons open: 0"])

    def test_what_waits_for_the_owner_is_under_needs_you(self):
        def looked(owner, item_="i1", name="", host_id=WIN, age_s=50, found="no phone"):
            return rec("look", {"item": item_, "epoch": 1, "cell": name, "found": found, "owner": owner}, host_id, age_s)
        rows = *admitted(), assigned(), item("i1", "blocked"), assigned("i2"), item("i2", minor="0.5.1"), ask(name="i2"), cell("A", "blocked", name="i2")
        self.assertFalse([l for l in screen(*rows) if "NEEDS" in l])
        out = screen(*rows, looked("phone"), looked("prompt", "i2", "A2", MAC, found="accept the screen prompt"))
        self.assertEqual(out[:3], ["NEEDS YOU: 2", "vadgr 0.4.9: no phone", "vadgr 0.5.1 A2: accept the screen prompt"])
        for later in (looked("", age_s=10), item("i1", "proving", age_s=10), rec("retirement", {"host": WIN, "reason": "r", "by": "owner"}, age_s=10)):
            self.assertFalse([l for l in screen(*rows, looked("phone"), later) if "NEEDS" in l], later.kind)

    def test_an_approval_that_the_owner_owes_is_under_needs_you(self):
        def asked(gate="owner-merge", age_s=50, head=HEAD, epoch=1, host_id=WIN, **more):
            return rec("gate", {"item": "i1", "epoch": epoch, "gate": gate, "head": head, "result": "refused", "why": "w", **more}, host_id, age_s)
        ready, waits = (*admitted(), assigned(), item("i1", "ready")), {"waits": ["o/vadgr#7", "o/docs#9"]}
        out = screen(*ready, asked(**waits))
        self.assertEqual(out[:2], ["NEEDS YOU: 1", "vadgr 0.4.9: approve vadgr#7, docs#9"])
        designed = *admitted(), assigned(), item("i1", "designed")
        self.assertEqual(screen(*designed, asked("owner-design", waits=["o/docs#3"]))[1], "vadgr 0.4.9: approve docs#3")
        # Its pull request gets new heads, and the item keeps the one that it had when the design was written.
        moved = asked("owner-design", waits=["o/docs#3"], head="b" * 40)
        self.assertEqual(screen(*designed, moved)[1], "vadgr 0.4.9: approve docs#3")
        for later in (asked("owner-design", head="b" * 40, age_s=10), item("i1", "implementing", age_s=10)):
            self.assertFalse([l for l in screen(*designed, moved, later) if "NEEDS" in l], later.body)
        self.assertFalse([l for l in screen(*designed, asked("owner-design", waits=["o/docs#3"], epoch=2)) if "NEEDS" in l])
        for rows in ((asked(),), (asked(**waits), asked(age_s=10)), (asked(**waits, epoch=2),), (asked(**waits, head="b" * 40),),
                     (asked(**waits, host_id=MAC),), (asked("ci", **waits),), (asked(waits="o/vadgr#7"),), (asked(waits=[5]),), (asked(waits=[]),),
                     (asked(**waits), item("i1", "merged", age_s=10))):
            self.assertFalse([l for l in screen(*ready, *rows) if "NEEDS" in l], [r.body for r in rows])

    def test_two_things_that_one_host_owes_of_one_item_are_one_line(self):
        out = screen(*admitted(), assigned(), item(), ask(LINUX, ("A",), platform="linux", definitions={"A": {"A1": "d"}}), ask(LINUX, (), "wsl-archive", "linux"))
        self.assertIn("owes: linux-01 1 cell, wsl-archive compu", out)

    def test_two_items_that_one_host_owes_are_two_lines_and_one_host(self):
        rows = [*admitted(), assigned(), item(), assigned("i2"), item("i2"), ask(), ask(name="i2", parts=("A", "B"))]
        self.assertEqual([l for l in screen(*rows) if l.startswith("owes")], ["owes: macos-01 3 cells computer-use", "owes: macos-01 6 cells computer-use"])
        self.assertIn("owes: 1 host", screen(*rows, height=10))

    def test_a_machine_says_how_many_of_its_hosts_are_down(self):
        out = screen(*SharingTests().many(), stale(WSL), stale(MAC), height=10)
        self.assertEqual(out[4:6], ["m1 3 hosts, 3 admitted, 1 down, 1m [C]", "m2 1 hosts, 1 admitted, 1 down, 1m"])

    def test_the_holder_has_no_owed_line(self):
        out = screen(*admitted(), assigned(), item(), ask(WIN, platform="windows"))
        self.assertFalse(any(l.startswith("owes") for l in out), out)

    def test_a_host_that_is_not_admitted_shows_its_setup(self):
        out = screen(*admitted(WIN), rec("setup", {"state": "waiting", "reason": "no archive"}, WSL), stale(WSL))
        self.assertIn("wsl-01   waiting 1m m1 no archive", out)

    def test_what_cannot_be_read_is_there_beside_the_rest(self):
        out = screen(*admitted(), item("i1", opaque=True), assigned("i2"), item("i2"), ask(name="i2", opaque=True, by=WIN), cell(name="i2", opaque=True))
        self.assertEqual(out[:3], ["i1 unreadable", "iter 14", "vadgr 0.4.9 proving"])
        self.assertEqual(out[7:9], ["owes: win-01 unreadable", "i2 cells unreadable"])

    def test_every_line_is_forty_columns_and_the_mark_is_never_cut(self):
        out = screen(*admitted(), assigned(), item("i1", "implementing", why="w" * 60), *(x for n in range(3) for x in (assigned(f"j{n}"), item(f"j{n}", "blocked", why="w" * 60))))
        self.assertTrue(all(len(l) <= 40 for l in out))
        self.assertTrue(any("[C]" in l for l in out))

    def test_no_work_is_no_line(self):
        self.assertEqual(len(screen(*admitted())), 4 + 2)


class SharingTests(unittest.TestCase):
    """The room that the head and the tail leave is shared in one order."""

    def many(self, items=3, owed=3, **kw):
        rows = [x for n in range(items) for x in (assigned(f"i{n}"), item(f"i{n}"))]
        return [*admitted(), *rows, *(ask(h, name="i0", platform=p) for h, p in ((WSL, "wsl"), (LINUX, "linux"), (MAC, "macos"))[:owed])]

    def test_all_of_it_when_it_fits(self):
        self.assertEqual(len(screen(*self.many(), height=13)), 1 + 3 + 4 + 3 + 2)

    def test_first_the_owed_lines_become_one(self):
        out = screen(*self.many(), height=12)
        self.assertEqual((len(out), out[8]), (11, "owes: 3 hosts"))
        out = screen(*self.many(), ask(opaque=True), height=12)
        self.assertEqual(out[8], "owes: 3 hosts, 1 unreadable")

    def test_then_the_hosts_become_machines(self):
        out = screen(*self.many(), height=10)
        self.assertEqual(out[4:7], ["m1 3 hosts, 3 admitted, 1m [C]", "m2 1 hosts, 1 admitted, 1m", "owes: 3 hosts"])

    def test_then_the_items_are_fewer(self):
        self.assertEqual(screen(*self.many(), height=8)[:3], ["iter 14", "vadgr 0.4.9 proving", "+2 items"])
        self.assertEqual(screen(*self.many(), height=7)[:2], ["3 items", "m1 3 hosts, 3 admitted, 1m [C]"])

    def test_a_blocked_or_an_unreadable_one_is_counted_where_it_is_cut(self):
        old = item("old", "blocked", iteration=3)
        out = screen(*self.many(), old, height=9)
        self.assertEqual(out[:4], ["iter 14", "vadgr 0.4.9 proving", "vadgr 0.4.9 proving", "+2 items, 1 blocked"])
        out = screen(*self.many(), old, item("x", opaque=True), item("y", opaque=True), height=6)
        self.assertEqual(out[0], "6 items, 1 blocked, 2 unreadable")

    def test_a_heading_never_stands_alone(self):
        rows = [x for n, it in (("a", 14), ("b", 13), ("c", 12)) for x in (assigned(n), item(n, iteration=it))]
        out = screen(*admitted(), *rows, height=8)
        self.assertEqual(out[:3], ["iter 14", "vadgr 0.4.9 proving", "+2 items"])

    def test_last_the_machines_are_cut(self):
        hosts = host_map([host(f"vadgr-win-{n:02d}", f"m{n:02d}", "windows", (20000, 20099), "primary" if n == 1 else "backup") for n in range(1, 31)])
        out = screen(assigned(), item(), item("i2"), hosts=hosts)
        self.assertEqual((len(out), out[0], out[12]), (15, "2 items", "+19 machines"))

    def test_each_block_keeps_one_line(self):
        self.assertEqual(screen(*self.many(), height=5)[:3], ["3 items", "+2 machines", "owes: 3 hosts"])

    def test_a_full_head_and_tail_cut_the_end(self):
        stops = [rec("stop", {"stop": "owner", "state": "held", "reason": "x"}, h, 5) for h in (WIN, WSL, LINUX, MAC)]
        needs = rec("judgement", {"what": "needs-you", "lines": [f"line {n}" for n in range(9)], "lease": [1, 1]})
        for height in (15, 9, 6, 1):
            out = screen(*self.many(), *stops, needs, halt=Halt("The Owner", "w"), height=height)
            self.assertLessEqual(len(out), height)
            self.assertTrue(height == 1 or out[0].startswith("HALT"), out)

    def test_no_height_prints_more(self):
        for height in range(1, 16):
            for items, owed in ((0, 0), (1, 1), (5, 3), (12, 3)):
                self.assertLessEqual(len(screen(*self.many(items, owed), height=height)), height, (height, items, owed))


class OddRecordTests(unittest.TestCase):
    """The ledger only grows, so a record that stops a reader would stop it for good."""

    GOOD = [*admitted(), assigned(), item(), ask(), ask(WSL, platform="wsl")]
    ODD = [rec("assignment", {"item": "i1", "epoch": 1, "host": ["x"]}), rec("assignment", {"item": "i1", "epoch": 2, "host": 5}),
           rec("closure", {"item": "i1", "finding": ["f"]}), rec("judgement", {"what": "reassign", "id": ["z"], "host": MAC}),
           ask(["x"], (), "wsl-archive", "linux"), rec("retirement", {"host": ["x"]}), rec("obligation", {"item": "i1", "host": ["x"]}),
           ask(LINUX, (), "code-review", ["x"], kind="request"), rec("gate", {"item": "i1", "epoch": 1, "head": HEAD, "gate": ["g"], "result": "fail"}),
           rec("item", {"item": ["x"], "state": "closed"}), rec("finding", {"item": ["x"]}), rec("cell", {"item": ["x"]}),
           rec("spend", {"day": "2026-12-01", "usd": float("nan"), "ceiling": float("inf")})]

    def test_each_view_prints_beside_each_of_them(self):
        for odd in self.ODD:
            v = view(*self.GOOD, odd)
            status = S.gather(v)
            lines = S.render(status)
            self.assertTrue(any(l.startswith("vadgr 0.4.9 proving") for l in lines), (odd, lines))
            # With no holder that can be read, nobody asked for anything.
            want = "i1 assignment unreadable" if odd.kind == "assignment" else "owes: macos-01 3 cells"
            self.assertTrue(any(l.startswith(want) for l in lines), (odd, lines))
            self.assertFalse(odd.kind == "assignment" and any(l.startswith("owes:") for l in lines), (odd, lines))
            for name in ("i1", "win-01", "macos-01"):
                self.assertEqual(V.named_thing(v, status, name).code, 0, odd)
            self.assertEqual(V.blocked(v, status).code, 0, odd)

    def test_the_judge_reads_past_them_too(self):
        for odd in self.ODD:
            for host in (MAC, WSL):
                self.assertIn(owes([*self.GOOD, odd], host), (True, False), odd)
            self.assertIsInstance(retired([*self.GOOD, odd]), set)

    def test_one_that_names_no_item_is_with_the_host_that_wrote_it(self):
        out = screen(*self.GOOD, rec("assignment", {"epoch": 1, "host": MAC}, LINUX))
        self.assertIn("linux-01 assignment unreadable", out)

    def test_a_request_with_a_wrong_list_is_unreadable(self):
        odd = ask(WSL, platform="wsl")
        out = screen(*self.GOOD, rec(odd.kind, {**odd.body, "refused": 5}))
        self.assertIn("owes: win-01 unreadable", out)

    def test_what_may_be_of_any_item_is_with_each(self):
        loose = [rec("cell", {"item": "i2"}, opaque=True), rec("cell", {"item": ["x"]}), rec("finding", {}), rec("owner-finding", {"item": 5})]
        plain = [item(), rec("finding", {"item": "i1"}), rec("cell", {"item": "i1"})]
        of = by_item([*loose, *plain, rec("item", {"item": ["x"]})])
        self.assertEqual((of("i1"), of("i9")), (plain + loose, loose))

    def test_a_host_that_is_no_text_holds_nothing_and_gives_nothing_back(self):
        self.assertIsNone(cells.holder([*self.GOOD, self.ODD[1]], "i1"))

    def test_a_number_that_is_none_is_no_spend(self):
        self.assertFalse(any(l.startswith("spend") for l in screen(*self.GOOD, self.ODD[-1])))


class LongNameTests(unittest.TestCase):
    def test_the_word_that_matters_is_never_cut(self):
        out = screen(*admitted(), item("i" * 90, opaque=True), assigned("j"), item("j", "blocked", why="no phone", repo="o/" + "r" * 60, age_s=7200),
                     rec("cell", {"item": "k" * 90}, MAC))
        self.assertTrue(out[0].startswith("iii") and out[0].endswith(" unreadable"), out)
        self.assertTrue(out[2].startswith("rrr") and out[2].endswith(" blocked 2h"), out)
        self.assertTrue(any(l.startswith("kkk") and l.endswith(" unreadable") for l in out), out)
        self.assertTrue(all(len(l) <= 40 for l in out))


class ManyRecordsTests(unittest.TestCase):
    def test_the_work_grows_with_the_ledger_and_not_with_its_square(self):
        def reads(items):
            rows = [x for n in range(items) for x in (assigned(f"i{n}"), item(f"i{n}", "closed"), ask(name=f"i{n}"), cell(name=f"i{n}"))]
            counted = [Counted(**{**r.__dict__, "body": Body(r.body)}) for r in [*admitted(), *rows]]
            Body.reads = 0
            S.gather(view(*counted))
            return Body.reads
        self.assertLess(reads(80), 5 * reads(20))


class Body(dict):
    reads = 0

    def get(self, *a):
        Body.reads += 1
        return super().get(*a)


class Counted(Record):
    pass


class ViewCase(unittest.TestCase):
    def answer(self, name, *records, **kw):
        v = view(*records, **kw)
        return V.named_thing(v, S.gather(v), name)


class NameTests(ViewCase):
    def test_a_host_by_both_names(self):
        rows = [*admitted(), rec("spend", {"day": "2026-12-01", "usd": 3, "ceiling": 50}, WIN), assigned(), item(age_s=7200), ask(WIN, platform="windows")]
        long, short = self.answer(WIN, *rows), self.answer("win-01", *rows)
        self.assertEqual((long.lines, long.code), (short.lines, 0))
        self.assertEqual(long.lines, ["win-01 [C] healthy 1m m1 proving", "spend $3/$50 on 2026-12-01", "holds i1: vadgr 0.4.9 proving",
                                      "owes: win-01 3 cells computer-use (i1)"])
        self.assertEqual(self.answer(WIN, *rows, item("i1", "blocked", why="x")).lines,
                         ["win-01 [C] idle 1m m1 blocked", "spend $3/$50 on 2026-12-01", "holds i1: vadgr 0.4.9 blocked 1m"])

    def test_the_whole_reason_of_a_host_that_waits(self):
        why = "the archive is not there and nobody has built it on this machine"
        out = self.answer("wsl-01", rec("setup", {"state": "waiting", "reason": why}, WSL))
        self.assertEqual(" ".join(out.lines).count(why), 1)
        self.assertTrue(all(len(l) <= 40 for l in out.lines))

    def test_a_host_that_is_stopped(self):
        out = self.answer("win-01", *admitted(), rec("stop", {"stop": "owner", "state": "held", "reason": "a holiday"}, WIN))
        self.assertTrue(any(l.startswith("STOPPED win-01") for l in out.lines), out.lines)

    def test_with_no_host_map_the_records_are_still_read(self):
        out = self.answer("i1", assigned(), item(), cell(opaque=True), hosts=None)
        self.assertEqual((out.code, out.lines[-2:]), (1, ["i1 cells unreadable", "no valid host map"]))

    def test_an_item_with_its_gates_findings_and_what_is_owed(self):
        def gate(name, result, head=HEAD, epoch=1, why="w", host=WIN):
            return rec("gate", {"item": "i1", "epoch": epoch, "gate": name, "head": head, "result": result, "why": why}, host)

        def finding(name, title):
            return rec("finding", {"item": "i1", "finding": name, "title": title, "where": "x", "detail": "y"}, MAC)
        out = self.answer("i1", *admitted(), assigned(), item(why="a race was found", age_s=7200),
                          gate("ci", "fail", why="a job failed"), gate("ci", "pass", host=MAC), gate("tests", "fail"), gate("tests", "pass"),
                          gate("style", "fail", head="b" * 40), finding("f1", "a race"), finding("f2", "closed one"),
                          rec("closure", {"item": "i1", "finding": "f2", "fix": "c", "reply": ""}), ask())
        self.assertEqual(out.lines, ["i1", "vadgr 0.4.9 proving", "a race was found", "iter 14", "held by win-01, epoch 1", "head " + "a" * 12,
                                     "gate ci fail: a job failed", "finding f1: a race", "owes: macos-01 3 cells computer-use"])
        self.assertEqual(out.facts["item"]["head"], HEAD)

    def test_an_item_that_is_closed_assigned_or_unreadable(self):
        self.assertIn("vadgr 0.4.9 closed", self.answer("i1", assigned(), item("i1", "closed")).lines)
        self.assertEqual(self.answer("i1", assigned()).lines, ["i1", "assigned and not planned yet"])
        self.assertEqual(self.answer("i1", item("i1", opaque=True)).lines, ["i1 unreadable"])
        long = "i" * 80
        self.assertTrue(all(len(l) <= 40 for l in self.answer(long, item(long, opaque=True)).lines))

    def test_unreadable_results_and_findings_are_said(self):
        out = self.answer("i1", assigned(), item(), cell(opaque=True), rec("finding", {"item": "i1"}, opaque=True)).lines
        self.assertEqual(out[-2:], ["i1 cells unreadable", "i1 findings unreadable"])
        out = self.answer("i1", assigned(), item(), rec("assignment", {"item": "i1", "epoch": 2}, opaque=True)).lines
        self.assertEqual(out[-1], "i1 assignment unreadable")
        out = self.answer("i1", assigned(), item(), rec("finding", {}, LINUX, opaque=True)).lines
        self.assertEqual(out[-1], "i1 findings unreadable")

    def test_both_and_neither(self):
        both = self.answer("win-01", assigned("win-01"), item("win-01"))
        self.assertEqual((both.code, " ".join(both.lines)), (1, "win-01 is the host vadgr-win-01 and an item"))
        self.assertEqual(self.answer(WIN, assigned("win-01"), item("win-01")).code, 0)
        none = self.answer("i9", assigned(), item())
        self.assertEqual((none.code, " ".join(none.lines)), (1, "i9 is no host and no item. Open items: i1"))


class BlockedTests(ViewCase):
    def of(self, *records, **kw):
        v = view(*records, **kw)
        return V.blocked(v, S.gather(v))

    def test_with_no_host_map(self):
        out = self.of(assigned(), item(), cell(opaque=True), hosts=None)
        self.assertEqual((out.code, out.lines), (1, ["i1 cells unreadable", "no valid host map"]))

    def test_the_items_and_the_cells_with_their_whole_reasons(self):
        why = "the phone is not connected and its wireless debugging is off"
        rows = {"A1": {"result": "blocked", "observed": "no phone", "evidence": []}}
        out = self.of(assigned(), item("i1", "blocked", why=why, age_s=7200), assigned("i2"), item("i2"), cell("A", "blocked", name="i2", rows=rows))
        self.assertEqual(out.lines[0], "i1: vadgr 0.4.9 blocked 2h")
        self.assertIn(why, " ".join(out.lines))
        self.assertEqual(out.lines[-1], "i2 macos A1 blocked: no phone")
        self.assertEqual([c["cell"] for c in out.facts["cells"]], ["A1"])

    def test_nothing_and_what_cannot_be_read(self):
        self.assertEqual(self.of(assigned(), item()).lines, ["nothing is blocked"])
        self.assertEqual(self.of(item("i1", opaque=True), cell(name="i2", opaque=True)).lines, ["i1 unreadable", "i2 cells unreadable"])


class CommandTests(ControlCase):
    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = S.main(["--clone", str(self.clone), *args])
        return code, out.getvalue().splitlines()

    def setUp(self):
        super().setUp()
        self.mine = self.joined(WIN)
        self.mine.append("setup", {"state": "admitted", "reason": ""})
        self.mine.push()
        self.clone = self.any_clone()

    def tell(self, *records):
        for r in records:
            if r.kind == "assignment":
                L.conductor_record(self.mine, r.kind, r.body)
            else:
                self.mine.append(r.kind, r.body)
        self.mine.push()

    def repository(self, place: Path) -> list[str]:
        place.mkdir(parents=True)

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=place, check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        heads = []
        for n in range(3):
            git("commit", "-q", "--allow-empty", "-m", f"c{n}")
            heads.append(git("rev-parse", "HEAD"))
        return heads

    def asked(self, head, **kw):
        one = ask(**kw)
        one.body["head"] = head
        return one

    def test_owes_lists_what_is_recorded_for_the_range(self):
        heads = self.repository(Path(self.clone).resolve().parent / "repos" / "vadgr-computer-use")
        self.tell(assigned(), item(), self.asked(heads[0]), self.asked(heads[2], parts=("A", "B")), cell("A"))
        for repo in ("vadgr-computer-use", "o/vadgr-computer-use"):
            code, out = self.run_main("--owes", repo, f"{heads[0]}..{heads[2]}")
            self.assertEqual((code, out), (0, [f"{heads[2][:8]} macos-01 macos cells A B"]), repo)
        self.assertEqual(self.run_main("--owes", "x/vadgr-computer-use", f"{heads[0]}..{heads[2]}"), (0, ["no obligation is recorded there"]))

    def test_a_platform_that_owes_no_part_says_so(self):
        heads = self.repository(Path(self.clone).resolve().parent / "repos" / "vadgr-computer-use")
        self.tell(self.asked(heads[1], parts=()), self.asked(heads[1], host=LINUX, parts=(), what="wsl-archive", platform="linux"))
        self.assertEqual(self.run_main("--owes", "vadgr-computer-use", f"{heads[0]}..")[1],
                         [f"{heads[1][:8]} macos-01 macos cells none", f"{heads[1][:8]} linux-01 linux wsl-archive"])

    def test_owes_with_another_clone(self):
        place = Path(self.clone).resolve().parent / "elsewhere"
        heads = self.repository(place)
        self.tell(self.asked(heads[1]))
        self.assertEqual(self.run_main("--owes", "vadgr-computer-use", f"{heads[0]}..", "--repo-clone", str(place))[1], [f"{heads[1][:8]} macos-01 macos cells A"])

    def test_owes_refuses_what_it_cannot_expand(self):
        place = Path(self.clone).resolve().parent / "repos" / "vadgr"
        code, out = self.run_main("--owes", "vadgr", "a..b")
        self.assertEqual((code, " ".join(out).startswith("there is no clone at")), (1, True))
        self.repository(place)
        self.assertEqual(self.run_main("--owes", "vadgr", "nosuch..HEAD")[0], 1)
        written = place / "taken it"         # with a space, argparse takes it for a value on each platform
        self.assertEqual(self.run_main("--owes", "vadgr", f"--output={written}")[0], 1)
        self.assertFalse(written.exists())
        for repo in ("../vadgr", "a/b/c", "", "..", "o/.."):
            code, out = self.run_main("--owes", repo, "HEAD")
            self.assertEqual((code, "is not the name of a repository" in " ".join(out)), (1, True), repo)

    def test_each_view_is_one_json_object(self):
        why = "w" * 90
        self.tell(assigned(), item("i1", "blocked", why=why), rec("lesson", {"lesson": "l1", "observation": why}))
        self.repository(Path(self.clone).resolve().parent / "repos" / "vadgr")
        for args, look in (((), lambda o: o["works"][0]["why"]), (("i1",), lambda o: o["item"]["why"]), (("win-01",), lambda o: o["holds"][0]["why"]),
                           (("--blocked",), lambda o: o["items"][0]["why"]), (("--lessons",), lambda o: o["lessons"][0]["observation"])):
            code, out = self.run_main(*args, "--json")
            self.assertEqual((code, len(out)), (0, 1), args)
            self.assertEqual((look(json.loads(out[0])), json.loads(out[0])["ledger"]), (why, "read"), args)
            self.assertIsNotNone(json.loads(out[0])["fetched_at"], args)
        self.assertEqual(json.loads(self.run_main("--owes", "vadgr", "HEAD", "--json")[1][0])["obligations"], [])
        code, out = self.run_main("i9", "--json")
        self.assertEqual((code, "i9 is no host" in json.loads(out[0])["error"]), (1, True))

    def test_json_has_no_number_that_json_does_not_know(self):
        self.tell(rec("lesson", {"lesson": "l1", "observation": float("nan"), "more": [float("inf")]}))

        def refuse(name):
            raise ValueError(name)
        for args in ((), ("--lessons",)):
            json.loads(self.run_main(*args, "--json")[1][0], parse_constant=refuse)

    def test_json_says_that_the_ledger_could_not_be_fetched(self):
        self.run_main()
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_main("--json")
        self.assertEqual((code, len(out), json.loads(out[0])["ledger"]), (7, 1, "unreadable"))
        self.assertIsNotNone(json.loads(out[0])["fetched_at"])

    def test_json_with_nothing_ever_fetched(self):
        self.remote.rename(self.tmp / "away.git")
        code, out = self.run_main("--json")
        self.assertEqual((code, json.loads(out[0])), (7, {"ledger": "unreadable", "fetched_at": None}))

    def test_one_thing_at_a_time(self):
        for args in (("i1", "--blocked"), ("--blocked", "--lessons"), ("--lessons", "--owes", "a", "b")):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_main(*args)


if __name__ == "__main__":
    unittest.main()
