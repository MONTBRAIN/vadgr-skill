import re
import subprocess
import sys
import unittest
from pathlib import Path

from tests import support

from revival import units

SKILL = Path(__file__).resolve().parents[1]


class SkillFileTests(unittest.TestCase):
    """What the file tells a session to run is there, with those words."""

    def setUp(self):
        self.text = (SKILL / "SKILL.md").read_text(encoding="utf-8")

    def test_its_head_names_the_skill(self):
        head = self.text.split("---")[1]
        self.assertIn("\nname: vadgr\n", head)
        self.assertRegex(head, r"\ndescription: \S")

    def test_the_scripts_that_take_no_nonce_are_named(self):
        # ask.py answer and read take none, and refuse one.
        rule = next(s for s in " ".join(self.text.split()).split(". ") if "takes `--nonce <nonce> --token <token>`" in s)
        self.assertIn("ask.py", rule)
        for word in ("answer", "read"):
            r = subprocess.run([sys.executable, "-B", str(SKILL / "supervisor/ask.py"), word, "--nonce", "n", "--token", "t"],
                               capture_output=True, text=True, timeout=60)
            self.assertIn("unrecognized arguments", r.stderr, word)

    def test_every_script_that_it_names_exists(self):
        named = set(re.findall(r"SKILL/([a-z]+/[a-z_]+\.py)", self.text))
        self.assertGreaterEqual(len(named), 6)
        for name in named:
            self.assertTrue((SKILL / name).exists(), name)

    def test_every_call_of_it_is_one_that_the_script_knows(self):
        for script, words in (("supervisor/tick.py", ("begin", "declare", "finish", "wait")), ("supervisor/work.py", ("list", "resume", "open", "abandon", "inherit")),
                              ("supervisor/ask.py", ("findings",)), ("effects/run.py", ("do",))):
            for word in words:
                self.assertRegex(self.text, rf"{script.rpartition('/')[2]} {word}|{word} --key|{word} --item|`work.py {word}`", (script, word))
                r = subprocess.run([sys.executable, "-B", str(SKILL / script), word, "--help"], capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, (script, word))

    def test_every_flag_of_it_is_one_that_some_script_knows(self):
        helps = ""
        for script, words in (("supervisor/tick.py", ("begin", "declare", "finish", "wait")), ("supervisor/work.py", ("resume", "inherit")),
                              ("supervisor/ask.py", ("findings",)), ("effects/run.py", ("do",)), ("gates/items.py", ("look",))):
            for word in words:
                helps += subprocess.run([sys.executable, "-B", str(SKILL / script), word, "--help"], capture_output=True, text=True,
                                        timeout=60).stdout
        for script in ("commands/resume.py", "supervisor/assign.py"):
            helps += subprocess.run([sys.executable, "-B", str(SKILL / script), "--help"], capture_output=True, text=True,
                                    timeout=60).stdout
        for flag in set(re.findall(r"(--[a-z][a-z-]+)", self.text)):
            self.assertIn(flag, helps)

    def test_it_says_what_a_refused_declaration_is(self):
        text = " ".join(self.text.split())
        self.assertIn("On `refused`", text)
        self.assertIn("150 minutes", text)

    def test_what_is_blocked_is_run_again_only_when_it_is_due(self):
        self.assertIn("in `blocked` that is `due`", " ".join(self.text.split()))

    def test_it_sends_a_session_to_what_is_blocked_first(self):
        text = " ".join(self.text.split())
        self.assertIn("items.py look --item <id>", text)
        self.assertLess(text.index("items.py look"), text.index("3. Take one next action"))

    def test_it_says_that_a_defect_comes_first(self):
        text = " ".join(self.text.split())
        self.assertIn("`--next` gives the patch that a defect asks for, or the first free minor", text)
        self.assertIn("On `added`", text)

    def test_a_session_never_has_to_find_its_home(self):
        self.assertNotIn("--home", self.text)

    def test_it_is_short_enough_to_be_read_at_every_start(self):
        self.assertLess(len(self.text), 6000)


_SPAN = re.compile(r"`([^`]+)`")
_GIVEN = {"--nonce", "--token"}             # SKILL.md says once that every script takes them


def required(script: str, word: str) -> list[set[str]]:
    """What that call cannot do without, each as the options of which one is enough."""
    r = subprocess.run([sys.executable, "-B", str(SKILL / script), *([word] if word else []), "--help"], capture_output=True, text=True, timeout=60)
    usage = " ".join(r.stdout.partition("\n\n")[0].split())
    while re.search(r"\[[^\[\]]*\]", usage):
        usage = re.sub(r"\[[^\[\]]*\]", "", usage)
    groups = [set(re.findall(r"--[a-z-]+", group)) for group in re.findall(r"\(([^()]*)\)", usage)]
    alone = re.findall(r"--[a-z-]+", re.sub(r"\([^()]*\)", "", usage))
    return [g for g in [*groups, *({name} for name in alone)] if not g <= _GIVEN]


class RequiredTests(unittest.TestCase):
    """A session that copies a call from these two files is refused by no parser."""

    def test_each_call_is_shown_once_with_all_that_it_needs(self):
        text = " ".join((SKILL / name).read_text(encoding="utf-8") for name in ("SKILL.md", "ITEM.md")).replace("```", "`")
        spans = [" ".join(span.split()) for span in _SPAN.findall(text)]
        calls = {**ItemFileTests.SCRIPTS, "supervisor/ask.py": ("child", "findings", "effect", "effects", "effect-done", "effect-answer"),
                 "supervisor/work.py": ("list", "open", "close", "resume", "abandon", "inherit"), "supervisor/tick.py": ("declare", "wait")}
        for script, words in calls.items():
            for word in words or ("",):
                base, needs = re.escape(script.rpartition("/")[2]), required(script, word)
                # One call can stand for several gates, each named beside it.
                said = rf"({re.escape(word)}|<gate>)" if word in spans else re.escape(word)
                whole = [s for s in spans if re.search(rf"(^|/){base}" + (rf" {said}( |$)" if word else ""), s)
                         and all(any(re.search(rf"{option}( |$)", s) for option in group) for group in needs)]
                self.assertTrue(whole, (script, word, needs))

    def test_the_commands_of_a_person_need_nothing_more_on_a_host(self):
        for command in ("status", "network", "stop", "halt", "level", "retry", "auto_implement"):
            self.assertEqual(required(f"commands/{command}.py", ""), [], command)

    def test_the_kinds_and_states_that_an_item_goes_through_are_named(self):
        text = " ".join((SKILL / "ITEM.md").read_text(encoding="utf-8").split())
        for word in ("`open-pull-request`", "`close-pull-request`", "`delete-branch`", "`push-branch`", "`closed`", "--field <name>=<value>",
                     "cells.py approve --id <id> --part <X> --platform <p>", "--what approval", '"result": "blocked"', "`result`"):
            self.assertIn(word, text)


class ItemFileTests(unittest.TestCase):
    """The same for the file that a session reads before it works on an item."""

    SCRIPTS = {"gates/items.py": ("plan", "move", "step", "show", "look"), "gates/review.py": ("ask", "take", "close"),
               "obligations/cells.py": ("record", "approve", "refuse", "own-cells", "every-platform", "closing-passes", "evidence"),
               "obligations/handoff.py": ("open", "request", "collect"), "obligations/archive.py": (), "obligations/owed.py": (),
               "gates/repo.py": (), "gates/plan.py": (), "gates/delivery.py": (), "gates/goldens.py": ("take",), "phone/use.py": (),
               "commands/heavy.py": ("take", "release"),
               "supervisor/ask.py": ("child", "effect", "effects", "effect-done", "effect-answer"), "supervisor/work.py": ("open", "inherit", "close"),
               "supervisor/assign.py": (),
               "fleet/relay.py": ("add", "requests", "answered"), "effects/run.py": ("do",), "gates/lessons.py": ("add", "encode", "list")}

    def setUp(self):
        self.text = (SKILL / "ITEM.md").read_text(encoding="utf-8")

    def help(self, script, *words) -> str:
        r = subprocess.run([sys.executable, "-B", str(SKILL / script), *words, "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, (script, words))
        return r.stdout

    def test_it_says_what_a_limit_is(self):
        text = " ".join(self.text.split())
        for name in ("item_attempts_per_state", "cross_platform_fix_rounds", "item_working_clock_s"):
            self.assertIn(name, text)

    def test_it_says_what_a_patch_is_and_where_its_row_goes(self):
        text = " ".join(self.text.split())
        for words in ("`patch-<repository>-<X.Y.Z>`", "add its row to `general/PATCHES.md` in the same pull request", "`Found by`",
                      "keep its evidence pull request passing until that one merges too", "assign.py --next --request <id> --repo <name>"):
            self.assertIn(words, text)

    def test_an_item_that_waits_for_another_host_is_not_blocked(self):
        self.assertIn("never `blocked` to wait for another host", " ".join(self.text.split()))

    def test_a_step_on_the_screen_is_not_the_owners(self):
        self.assertIn("\n## A step on the screen\n", self.text)
        text = " ".join(self.text.split())
        for words in ("is not the owner's", "`vadgr-computer-use`", "The owner is left with a payment, a thing to connect",
                      "Never pay, buy or accept terms or a licence", "Never look at a page while it shows a key, a token or a password",
                      "prove that the window in front is the one you mean", "never by a click on the page",
                      "`account`, a payment or an account that needs the owner's identity", "with a name for the step as its `--cell`"):
            self.assertIn(words, text)

    def test_it_does_not_say_that_the_verifying_job_is_still_to_be_built(self):
        self.assertNotIn("until it is built", " ".join(self.text.split()))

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

    def test_it_tells_the_four_hands_that_only_the_owner_has(self):
        from supervisor.blocked import OWNER
        for word in OWNER:
            self.assertIn(f"`{word}`", self.text)
        self.assertIn("--owner", self.text)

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


if __name__ == "__main__":
    unittest.main()
