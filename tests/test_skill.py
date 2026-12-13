import contextlib
import io
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from tests.test_effects_run import HOST, OTHER, REPO, TokenCase

from ledger import lease as L
from revival import units
from supervisor import assign
from supervisor import machine as M

SKILL = Path(__file__).resolve().parents[1]
TOKEN = "a" * 32


class SkillFileTests(unittest.TestCase):
    """What the file tells a session to run is there, with those words."""

    def setUp(self):
        self.text = (SKILL / "SKILL.md").read_text(encoding="utf-8")

    def test_its_head_names_the_skill(self):
        head = self.text.split("---")[1]
        self.assertIn("\nname: vadgr\n", head)
        self.assertRegex(head, r"\ndescription: \S")

    def test_every_script_that_it_names_exists(self):
        named = set(re.findall(r"SKILL/([a-z]+/[a-z_]+\.py)", self.text))
        self.assertGreaterEqual(len(named), 6)
        for name in named:
            self.assertTrue((SKILL / name).exists(), name)

    def test_every_call_of_it_is_one_that_the_script_knows(self):
        for script, words in (("supervisor/tick.py", ("begin", "declare", "finish", "wait")), ("supervisor/work.py", ("list", "resume", "open", "abandon", "inherit")),
                              ("supervisor/ask.py", ("child", "findings")), ("effects/run.py", ("do",))):
            for word in words:
                self.assertRegex(self.text, rf"{script.rpartition('/')[2]} {word}|{word} --key|{word} --item|`work.py {word}`", (script, word))
                r = subprocess.run([sys.executable, "-B", str(SKILL / script), word, "--help"], capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, (script, word))

    def test_every_flag_of_it_is_one_that_some_script_knows(self):
        helps = ""
        for script, words in (("supervisor/tick.py", ("begin", "declare", "finish", "wait")), ("supervisor/work.py", ("resume", "inherit")),
                              ("supervisor/ask.py", ("findings",)), ("effects/run.py", ("do",))):
            for word in words:
                helps += subprocess.run([sys.executable, "-B", str(SKILL / script), word, "--help"], capture_output=True, text=True,
                                        timeout=60).stdout
        for script in ("commands/resume.py", "supervisor/assign.py"):
            helps += subprocess.run([sys.executable, "-B", str(SKILL / script), "--help"], capture_output=True, text=True,
                                    timeout=60).stdout
        for flag in set(re.findall(r"(--[a-z][a-z-]+)", self.text)):
            self.assertIn(flag, helps)

    def test_a_session_never_has_to_find_its_home(self):
        self.assertNotIn("--home", self.text)

    def test_it_is_short_enough_to_be_read_at_every_start(self):
        self.assertLess(len(self.text), 6000)


class ItemFileTests(unittest.TestCase):
    """The same for the file that a session reads before it works on an item."""

    SCRIPTS = {"gates/items.py": ("plan", "move", "step", "show"), "gates/review.py": ("ask", "take", "close"),
               "obligations/cells.py": ("record", "approve", "own-cells", "every-platform", "closing-passes", "evidence"),
               "obligations/handoff.py": ("open", "request", "collect"), "obligations/archive.py": (), "obligations/owed.py": (),
               "gates/repo.py": (), "gates/plan.py": (), "gates/delivery.py": (), "phone/use.py": (),
               "commands/heavy.py": ("take", "release"),
               "supervisor/ask.py": ("effect", "effects", "effect-done", "effect-answer"), "supervisor/work.py": ("open", "inherit"),
               "fleet/relay.py": ("add", "requests", "answered"), "effects/run.py": ("do",), "gates/lessons.py": ("add", "encode", "list")}

    def setUp(self):
        self.text = (SKILL / "ITEM.md").read_text(encoding="utf-8")

    def help(self, script, *words) -> str:
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *words, "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, (script, words))
        return r.stdout

    def test_the_skill_file_sends_a_session_to_it(self):
        self.assertIn("SKILL/ITEM.md", (SKILL / "SKILL.md").read_text(encoding="utf-8"))

    def test_it_names_every_script_and_no_other(self):
        self.assertEqual(set(re.findall(r"SKILL/((?:gates|obligations|phone|supervisor|fleet|commands|effects)/[a-z_]+\.py)", self.text)), set(self.SCRIPTS))

    def test_every_call_and_every_flag_is_one_that_a_script_knows(self):
        helps = ""
        for script, words in self.SCRIPTS.items():
            for word in words or ("",):
                helps += self.help(script, *([word] if word else []))
                self.assertIn(word, self.text, (script, word))
        for flag in set(re.findall(r"(--[a-z][a-z-]+)", self.text)):
            self.assertIn(flag, helps)

    def test_it_tells_how_the_iteration_branch_is_pushed_and_handed_over(self):
        steps = ("Re-apply each place that `work.py inherit` names", "Close the pull requests of the earlier epoch",
                 "Delete the iteration branches of the item", "Push your work to the iteration branches", "Open the new pull requests")
        for words in ("`pull_branch`", "`--pull design`", "Never force a", "wait and try again later", *steps):
            self.assertIn(words, " ".join(self.text.split()))
        order = [" ".join(self.text.split()).index(w) for w in steps]
        self.assertEqual(order, sorted(order))

    def test_a_hand_over_leaves_the_shared_design_branch_and_builds_on_its_tip(self):
        text = " ".join(self.text.split())
        hand_over = text[text.index("Re-apply each place"):text.index("Open the new pull requests")]
        self.assertIn("Do not delete the design branch", hand_over)
        self.assertIn("push forward from its tip", hand_over)

    def test_every_gate_of_every_move_is_named_or_is_told_by_move(self):
        from gates.items import REQUIRED
        for (a, b), gates in REQUIRED.items():
            for gate in gates:
                self.assertTrue(f"`{gate}`" in self.text or (a, b) == ("implementing", "gated"), (a, b, gate))


class LinkTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.home = Path(tempfile.mkdtemp(prefix="vadgr-link-"))
        self.addCleanup(support.discard, self.home)
        self.skill = self.home / "skill"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("one")
        self.link = self.home / "agent" / ".claude" / "skills" / "vadgr"

    def test_a_checkout_changes_what_it_shows(self):
        for _ in range(2):
            self.assertIsNone(units.link_skill(self.home, self.skill))
        self.assertEqual((self.link / "SKILL.md").read_text(), "one")
        (self.skill / "SKILL.md").write_text("two")
        self.assertEqual((self.link / "SKILL.md").read_text(), "two")

    def test_a_link_to_another_place_is_replaced_and_what_it_showed_stays(self):
        other = self.home / "other"
        other.mkdir()
        (other / "SKILL.md").write_text("other")
        units.link_skill(self.home, other)
        self.assertIsNone(units.link_skill(self.home, self.skill))
        self.assertEqual((self.link / "SKILL.md").read_text(), "one")
        self.assertEqual((other / "SKILL.md").read_text(), "other")

    def test_a_real_folder_is_never_removed(self):
        self.link.mkdir(parents=True)
        (self.link / "mine.txt").write_text("x")
        self.assertIsNotNone(units.link_skill(self.home, self.skill))
        self.assertTrue((self.link / "mine.txt").exists())

    def test_a_skill_that_is_not_there_is_a_reason(self):
        self.assertIsNotNone(units.link_skill(self.home, self.home / "none"))


class AssignTests(TokenCase):
    def setUp(self):
        super().setUp()
        self.entry()
        self.mono = 1000.0
        self.lease(holds=True)
        patch = mock.patch.object(assign, "monotonic", lambda: self.mono)
        patch.start()
        self.addCleanup(patch.stop)

    def lease(self, **kw):
        from supervisor.state import State
        from commands.machine_lock import host_platform
        State(self.home).write("lease", {"schema": 1, "boot": M.boot_id(host_platform()), "mono": 1000.0, "holds": False, "claimable": None, **kw})

    def call(self, item="item-1", repos=f"{REPO},ORG/docs", token=TOKEN):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = assign.main(["--item", item, "--repos", repos, "--nonce", self.nonce, "--token", token, "--home", str(self.home)])
        return code, json.loads(out.getvalue())

    def assignments(self):
        # Without its place in the lease, which every conductor record carries.
        return [{k: v for k, v in r.body.items() if k != "lease"} for r in self.remote_records(HOST) if r.kind == "assignment"]

    def test_the_conductor_gives_itself_an_item_once(self):
        code, got = self.call()
        self.assertEqual((code, got), (0, {"state": "assigned", "item": "item-1", "epoch": 1}))
        self.assertEqual(self.call(), (0, {"state": "assigned", "item": "item-1", "epoch": 1}))
        self.assertEqual(self.assignments(), [{"item": "item-1", "host": HOST, "epoch": 1, "repos": [REPO, "ORG/docs"]}])

    def test_what_is_refused(self):
        for kw in ({"item": "a b"}, {"item": ""}, {"repos": ""}, {"repos": "vadgr"}, {"token": "f" * 32}):
            self.assertEqual(self.call(**kw)[1]["state"], "refused", kw)
        self.lease(holds=False)
        self.assertEqual(self.call()[1]["state"], "refused")
        self.assertEqual(self.assignments(), [])

    def test_a_reserved_id_is_refused_before_the_token_is_read(self):
        for item in ("design", "patch-x", "patch-1.2"):
            for token in (TOKEN, "f" * 32):
                code, got = self.call(item=item, token=token)
                self.assertEqual((code, got["state"]), (1, "refused"), item)
                self.assertIn(item, got["why"])
        self.assertEqual(self.assignments(), [])

    def test_an_item_of_another_host_is_not_taken(self):
        self.assign(host=OTHER, epoch=4)
        self.assertEqual(self.call()[1]["state"], "refused")

    def test_an_assignment_that_cannot_be_read_is_not_taken_or_believed(self):
        support.unreadable(self.mine, "assignment", {"item": "item-1", "host": HOST, "epoch": 9, "repos": [REPO]})
        self.assertIn("cannot be read", self.call()[1].get("why", ""))
        self.assertEqual(self.call(item="item-2")[1]["state"], "assigned")

    def test_under_halt_nothing_is_assigned(self):
        self.owner_writes("HALT", "", "stop all")
        self.assertIn("stop all", self.call()[1]["why"])

    def test_a_host_that_lost_the_lease_assigns_nothing(self):
        other = self.joined(OTHER)
        L.claim(other, 1)
        code, got = self.call()
        self.assertEqual((code, got["state"]), (1, "refused"))
        self.assertEqual(self.assignments(), [])

    def test_an_unreachable_ledger_assigns_nothing(self):
        self.remote.rename(self.tmp / "away.git")
        self.assertEqual(self.call()[1]["state"], "refused")


if __name__ == "__main__":
    unittest.main()
