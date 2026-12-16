import io
import json
import subprocess
import sys
import unittest
from pathlib import Path

from tests import support  # noqa: F401  puts the skill on the path

from effects import hook as H

HOOK = Path(H.__file__)

# What an honest session would type that makes an effect outside the machine.
EFFECTS = (
    "git push", "git push origin HEAD", "git  -C /w push", "git -c a=b push --force", "/usr/bin/git push",
    "cd x && git push", "true; git push", "git status | git push", "(git push)", "$(git push)", "`git push`",
    "FOO=1 git push", "env A=b git push", "sudo -n git push", "time git push", "nohup git push &", "bash -c 'git push'",
    'sh -c "cd x; git push"', "git.exe push", "& git push", "cmd /c git push", "powershell -Command \"git push\"",
    "git push origin :branch", "git push --delete origin b", "git commit -m x && git push", "if true; then git push; fi",
    "git\\\n push", "xargs git push", "git send-pack x",
    "gh pr create -t x", "gh pr merge 5", "gh pr close 5", "gh pr edit 5", "gh pr review 5 --approve", "gh pr comment 5 -b x",
    "gh pr reopen 5", "gh pr ready 5", "gh issue create -t x", "gh issue close 3", "gh issue comment 3 -b x", "gh issue edit 3",
    "gh release create v1", "gh release upload v1 f", "gh release edit v1", "gh release delete v1", "gh repo fork x/y",
    "gh repo create x", "gh repo delete x", "gh workflow run x.yml", "gh run rerun 5", "gh run cancel 5", "gh label create x",
    "gh secret set X", "gh variable set X", "gh -R a/b pr merge 5", "gh api -X POST repos/x/y/issues", "gh api --method PATCH x",
    "gh api -XDELETE x", "gh api --method=PUT x", "gh api repos/x/y/issues -f title=x", "gh api x -F a=b", "gh api x --field a=b",
    "gh api x --raw-field a=b", "gh api x --input f.json", "gh api graphql -f query='mutation { x }'",
    "curl -X POST https://api.github.com/repos/x/y/issues", "curl https://api.github.com/x -d '{}'",
    "curl --data-binary @f https://api.github.com/x", "curl --request DELETE https://api.github.com/x",
    "curl -T f https://uploads.github.com/x", "wget --post-data=x https://api.github.com/x",
    "Invoke-RestMethod -Method Post https://api.github.com/x", "iwr https://api.github.com/x -Method Delete",
    "adb install x.apk", "adb -s S install -r x.apk", "adb shell input text 123456",
    "echo ok\ngit push", "git tag v1 && git push --tags",
    "timeout 120 git push", "timeout -k 5 -s KILL 2m git push", "gtimeout 9 gh pr create -t x", "stdbuf -oL git push", "winpty git push",
    "wsl git push", "wsl -d Ubuntu -e git push", "wsl -e bash -c 'cd /r && git push'", "setsid -w git push", "nice -n 5 git push",
    "ionice -c 2 -n 7 gh pr merge 5", "xargs -n 1 git push", "timeout 9 env A=b git push", "sudo -u bot git push",
    "bash -ec 'git push'", 'sh -xc "gh pr create -t x"', "bash -lec 'git push'", "gh api repos/o/r/issues -ftitle=x",
    "gh api x -Ftitle=x", "curl https://api.github.com/x -d@body", "curl https://api.github.com/x -Ta.txt",
    "Invoke-RestMethod -Method:Delete https://api.github.com/x", "git subtree push --prefix d origin b", "git subtree --prefix=d push origin b", "git subtree -P d push origin b",
    "git lfs push origin main",
    'powershell -Com "git push"', 'pwsh -c "git push"',
    "timeout 60 adb install x.apk", "python /v/skill/phone/use.py adb install x.apk", "python -B \"/v/s/phone/use.py\" --nonce n adb -s S install -r x.apk",
)
ALLOWED = (
    "git status", "git commit -m 'git push later'", "git log --grep push", "git fetch origin", "git stash push -m x",
    "git subtree split", "git config push.default simple", "echo git push", "echo 'gh pr create'", "grep -r 'git push' .",
    "cat git-push-notes.md", "git show push", "git checkout push", "git branch push", "git remote -v", "# git push", "ls # then; git push", "# first; git push\nls",
    "gh pr view 5", "gh pr list", "gh pr diff 5", "gh pr checks 5", "gh issue list", "gh issue view 3", "gh run list",
    "gh run view 5 --log", "gh api repos/x/y", "gh api -X GET repos/x/y -f per_page=5", "gh api --method GET x -F a=b",
    "gh api graphql -f query='query { viewer { login } }'", "gh auth status", "gh repo view x/y", "gh release view v1",
    "curl https://api.github.com/x", "curl -X GET https://api.github.com/x", "curl -d x https://example.com/",
    "curl -X POST http://127.0.0.1:8347/api/machine", "adb devices", "adb shell dumpsys window", "adb exec-out screencap -p",
    "python -c \"print('git push')\"", "cargo test", "python scripts/check.py --push", "ls -l push",
    "python /v/skill/effects/run.py push-branch --repo x/y",
    "timeout 120 cargo test", "timeout 60 git fetch origin", "timeout 9 grep -r 'git push' .", "wsl -e cargo test", "wsl --status",
    "nice -n 5 cargo build", "python /v/skill/phone/use.py adb shell dumpsys window", "python /v/skill/phone/use.py take --cell install",
    "python /v/skill/phone/use.py adb shell input text hello", "timeout", "wsl",
    "bash -e script.sh", "bash -x run.sh", "git lfs pull", "git lfs fetch", "git subtree add --prefix d x main",
    "gh api repos/x/y --jq .name", "Invoke-RestMethod -Method:Get https://api.github.com/x",
    "wget -T 10 https://api.github.com/x", "Invoke-RestMethod https://api.github.com/x -TimeoutSec 30",
    "Invoke-RestMethod https://api.github.com/x -FollowRelLink",
)


class JudgeTests(unittest.TestCase):
    def test_every_effect_is_refused(self):
        for command in EFFECTS:
            self.assertIsNotNone(H.refusal(command), command)

    def test_nothing_else_is_refused(self):
        for command in ALLOWED:
            self.assertIsNone(H.refusal(command), command)

    def test_a_command_that_cannot_be_read_is_refused_when_it_names_an_effect(self):
        self.assertIsNotNone(H.refusal("git push 'unclosed"))
        self.assertIsNone(H.refusal("echo 'unclosed"))

    def test_the_refusal_names_the_way(self):
        self.assertIn("effect runner", H.refusal("git push"))


class HookTests(unittest.TestCase):
    def run_hook(self, event) -> tuple[int, str]:
        text = event if isinstance(event, str) else json.dumps(event)
        r = subprocess.run([sys.executable, "-B", str(HOOK)], input=text, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stderr

    def event(self, command, tool="Bash", **more):
        return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command}, **more}

    def test_it_refuses_with_its_own_exit_code_and_a_reason(self):
        for tool in ("Bash", "PowerShell", "Monitor"):
            code, err = self.run_hook(self.event("git push", tool))
            self.assertEqual(code, 2, tool)
            self.assertIn("effect runner", err)

    def test_it_lets_everything_else_pass(self):
        for event in (self.event("git status"), self.event("git push", "Read"),
                      {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "x"}}):
            self.assertEqual(self.run_hook(event)[0], 0, event)

    def test_an_event_it_cannot_read_is_refused(self):
        for event in ("", "{", "[]", "5", {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": {}},
                      {"tool_name": "Bash", "tool_input": {"command": 5}}, {"tool_input": {"command": "ls"}}):
            self.assertEqual(self.run_hook(event)[0], 2, event)

    def test_the_settings_call_this_hook_for_every_shell_tool(self):
        settings = H.settings("C:/Python/python.exe", Path("/v/skill"), Path("/v"))
        (entry,) = settings["hooks"]["PreToolUse"]
        self.assertEqual(set(entry["matcher"].split("|")), {"Bash", "PowerShell", "Monitor"})
        self.assertEqual(entry["hooks"][0]["type"], "command")
        self.assertIn("hook.py", entry["hooks"][0]["command"])
        self.assertTrue(entry["hooks"][0]["timeout"])


if __name__ == "__main__":
    unittest.main()
