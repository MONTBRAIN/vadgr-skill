import io
import json
import re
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
    "timeout 60 adb install x.apk", "python /v/skill/phone/use.py adb install x.apk",
    # The sixteenth audit: a quoted phone command, an install by pm, gh groups that write, commands run by another one.
    "adb shell 'input text 123456'", 'adb -s S shell "input tap 10 10"', "adb -s S shell pm install /x.apk",
    "adb shell cmd package install x", "python /v/skill/phone/use.py adb -s S shell pm install /data/x.apk",
    "gh project item-add 1 --owner o --url u", "gh ssh-key add k.pub", "gh gpg-key add k", "gh auth logout", "gh auth refresh -s x",
    "gh auth setup-git", "gh alias set p 'pr create'", "gh extension install o/x", "gh api graphql -F query=@q.graphql",
    "gh api graphql --input body.json", "git submodule foreach git push", "git submodule foreach 'git push'",
    "find . -name x -exec git -C {} push \\;", "caffeinate git push", "flock /tmp/l git push", "watch -n 5 git push",
    "curl --data-ascii x https://api.github.com/x", "curl -X POST api.github.com/repos/x",
    # Fable's review: a ${VAR} before the effect word, and what follows find, the phone's shell or graphql.
    "git -C ${DIR} push origin b", "gh -R ${REPO} pr merge 5", "gh api repos/${OWNER}/${REPO}/issues -f title=x",
    "git --git-dir=${D}/.git push", "curl https://api.github.com/repos/${R}/issues -d x", "adb -s ${S} install x.apk",
    "python ${V}/phone/use.py adb install x", "{ git push; }", "adb shell -t pm install x", "adb shell pm install-create",
    "adb shell sh -c 'pm install x'", "adb exec-out pm install x", 'gh api graphql -f query="$Q"',
    'gh api graphql -f query="$(cat q.graphql)"', "echo {; git push origin b", "git -C {x} push", "cat <<EOF\nit's $(git push)\nEOF",
    "bash <<'EOF'\ngit push\nEOF", "sh -s <<'EOF'\ngh pr merge 5\nEOF", "sudo bash <<EOF\ngit push\nEOF",
    "wsl bash <<'EOF'\ngit push\nEOF", "cat <<'EOF' | bash\ngit push\nEOF", "ssh h <<'EOF'\ngit push\nEOF",
    "source /dev/stdin <<'EOF'\ngit push\nEOF", 'cat <<< "$(git push)"',
    'jq . <<< "$(gh api -X POST repos/o/r/issues)"', "cat <<EOF\nit's `git push`\nEOF",
    "cat <<'EOF'\nx\nEOF\ngit push origin b", "cat <<'EOF'\nit's not closed\ngit push", "adb shell -t input tap 1 2",
    "adb shell sh -c 'input tap 1 2'", "adb shell su 0 input tap 1 2", "python -B \"/v/s/phone/use.py\" --nonce n adb -s S install -r x.apk",
)
ALLOWED = (
    # A message of more lines, with an apostrophe, as the shell tool writes one; and a heredoc of notes.
    "git commit -m \"$(cat <<'EOF'\nfix: retry the push that did not land\n\nThe runner's answer was lost.\nEOF\n)\"",
    "cat > findings.txt <<'EOF'\nThe child can't reach gh pr view (yet\nEOF",
    "cat <<-EOF > notes.txt\n\tgit: it's the push of $HOME\n\tEOF\ngit status",
    "bash -c 'git log'\ncat > notes.txt <<'EOF'\ngit: it's the push\nEOF",
    'cat <<< "git: the push"',
    "git commit -m \"$(cat <<'EOF'\nfix: the phone test doesn't find adb\nEOF\n)\"", "git -C ${DIR} log",
    "echo 'it's'; curl https://example.com -d x", "adb shell dumpsys input",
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
    "find . -name '*.py' -exec grep -l x {} +", "gh search repos x", "gh status", "gh pr checkout 5", "gh run download 5",
    "gh repo clone x/y", "echo ${HOME}", "ls {a,b}", "gh --version", "gh api graphql -F owner=o -f query='query { x }'",
)
# What the same session types in PowerShell: an assignment, a script block, its own escape.
PS_EFFECTS = (
    "$out = git push origin b 2>&1", "$null = git push", "$pr = gh pr create -t x", "$r = gh api -X POST repos/x/y/issues",
    "$out=git push", "[string]$o = git push", "try { git push } catch { $_ }", "Measure-Command { git push }",
    "Get-ChildItem | ForEach-Object { git -C $_ push }", "% { gh pr merge 5 }", "Invoke-Command { git push }",
    "Start-Job { git push }", "Start-Process git -ArgumentList push", "Start-Process git -ArgumentList 'push origin b'",
    'git -C "C:\\w\\" push origin b; git -C "C:\\v\\" status', 'powershell -NoProfile "git push origin b"',
    'Invoke-RestMethod -Method Post -Uri https://api.github.com/x -Body "{`"body`":`"done`"}"',
    'curl.exe -X POST https://api.github.com/x -d "{`"a`":1}"', "git -C C:\\w\\ push origin b",
    "Start-Process git -ArgumentList '-C','x','push'", "Start-Process gh -ArgumentList '--repo','o/r','pr','merge','5'",
    "Start-Process powershell -ArgumentList '-Command','git push'",
    "Start-Process -FilePath 'C:\\Program Files\\Git\\bin\\git.exe' -ArgumentList push",
    "Start-Process 'C:\\Program Files\\Git\\bin\\git.exe' push",
    'git commit -m @"\nit\'s $(git push)\n"@', "git commit -m @'\nx\n'@; git push",
    "git -C ${DIR} push origin b",
    'Invoke-RestMethod -Method Post -Headers @{ Authorization = "token $t" } -Uri https://api.github.com/repos/o/r/issues -Body $b',
    'irm -Headers @{Accept="x"} -Uri https://api.github.com/x -Method Post -Body $b',
)
PS_ALLOWED = (
    "git commit -m @'\nfix: retry the push that did not land\n\nThe runner's answer was lost.\n'@",
    'git commit -m @"\ntest: the hook\'s reading of gh pr view\n"@',
    "git commit -m @'\nfix: doesn't find adb\n'@", "$h = @{ a = 1 }; $h.a", "if ($x) { git log } else { git status }",
    "Invoke-RestMethod -Headers @{Accept='x'} -Uri https://api.github.com/repos/o/r",
    "$x = git status", "Get-ChildItem | ForEach-Object { $_.Name }", 'git -C "C:\\w\\" status', 'Write-Host "a`"b"',
    "Measure-Command { cargo test }", "$env:A = 'b'; cargo build", "git log `\n  --oneline; Write-Host 'push done'",
    'git commit -m "say `"hi`" and push"',
)


class JudgeTests(unittest.TestCase):
    def test_every_effect_is_refused(self):
        for command in EFFECTS:
            self.assertIsNotNone(H.refusal(command), command)

    def test_nothing_else_is_refused(self):
        for command in ALLOWED:
            self.assertIsNone(H.refusal(command), command)

    def test_powershell_is_read_as_powershell(self):
        for command in PS_EFFECTS:
            self.assertIsNotNone(H.refusal(command, "PowerShell"), command)
        for command in PS_ALLOWED:
            self.assertIsNone(H.refusal(command, "PowerShell"), command)

    def test_a_long_text_that_cannot_be_read_is_judged_at_once(self):
        import time
        start = time.monotonic()
        # Many names with no effect after them: read by a pattern that goes back over the text, it took
        # some seconds; once, it takes a hundredth of one. The bound is loose, for a loaded machine.
        self.assertIsNone(H.refusal("git " * 20000 + "'unclosed"))
        self.assertLess(time.monotonic() - start, 5)

    def test_a_command_that_cannot_be_read_is_refused_when_it_names_an_effect(self):
        self.assertIsNotNone(H.refusal("git push 'unclosed"))
        self.assertIsNone(H.refusal("echo 'unclosed"))
        for unread in ("curl -X POST https://api.github.com/x -d 'unclosed", "adb shell 'input text 1"):
            self.assertIsNotNone(H.refusal(unread), unread)

    def test_the_refusal_names_the_way(self):
        self.assertIn("effect runner", H.refusal("git push"))


class EventCase(unittest.TestCase):
    def run_hook(self, event) -> tuple[int, str]:
        text = event if isinstance(event, str) else json.dumps(event)
        r = subprocess.run([sys.executable, "-B", str(HOOK)], input=text, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stderr


class HookTests(EventCase):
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

    def test_an_error_inside_it_refuses(self):
        deep = "echo " + "$(echo " * 1500 + ")" * 1500 + "; ls"
        self.assertEqual(self.run_hook(self.event(deep))[0], 2)

    def test_an_event_it_cannot_read_is_refused(self):
        for event in ("", "{", "[]", "5", {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": {}},
                      {"tool_name": "Bash", "tool_input": {"command": 5}}, {"tool_name": "Bash", "tool_input": {"command": []}}, {"tool_input": {"command": "ls"}}):
            self.assertEqual(self.run_hook(event)[0], 2, event)

    def test_the_settings_call_this_hook_for_every_shell_tool(self):
        settings = H.settings("C:/Python/python.exe", Path("/v/skill"), Path("/v"))
        (entry,) = settings["hooks"]["PreToolUse"]
        for tool in ("Bash", "PowerShell", "Monitor", CUA + "shell", CUA + "http", "mcp__other__shell"):
            self.assertTrue(re.search(entry["matcher"], tool), tool)
        for tool in ("Read", "BashOutput", "MyBash", CUA + "screenshot", CUA + "browser", "mcp__x__shell_y"):
            self.assertIsNone(re.search(entry["matcher"], tool), tool)
        self.assertEqual(entry["hooks"][0]["type"], "command")
        self.assertIn("hook.py", entry["hooks"][0]["command"])
        self.assertTrue(entry["hooks"][0]["timeout"])


CUA = "mcp__vadgr-computer-use__"


class DesktopToolTests(EventCase):
    """The desktop server has a shell and a web client of its own, which are judged as the others are."""

    def cua(self, tool, **given):
        return self.run_hook({"hook_event_name": "PreToolUse", "tool_name": CUA + tool, "tool_input": given})

    def test_its_shell_makes_no_effect(self):
        for given in ({"command": "git push"}, {"command": "git status && git push", "shell_mode": True},
                      {"command": r"C:\Git\cmd\git.exe push"}, {"command": r"C:\Git\cmd\git.exe push", "shell_mode": True},
                      {"command": ["gh", "pr", "merge", "5"]}, {"command": ["bash", "-c", "cd x; git push"]},
                      {"command": "$out = git push"}, {"command": '["git","push"]'}, {"command": ' [ "gh", "pr", "merge", "5" ]'},
                      {"command": r'["C:\\Program Files\\Git\\cmd\\git.exe", "push"]'}, {"command": r'"C:\Program Files\Git\cmd\git.exe" push'}):
            code, err = self.cua("shell", op="run", **given)
            self.assertEqual(code, 2, given)
            self.assertIn("effect runner", err)

    def test_a_command_that_only_one_shell_would_run_is_refused(self):
        for command, bash, powershell in (("git \\\n push", True, False), (r"cd C:\w\; git push", False, True)):
            self.assertEqual((H.refusal(command) is not None, H.refusal(command, "PowerShell") is not None), (bash, powershell), command)
            self.assertEqual(self.cua("shell", op="run", command=command)[0], 2, command)

    def test_the_ways_of_cmd_to_run_a_command_are_refused(self):
        for command in ("call git push", "call gh pr merge 5", "CALL git push", "start git push", "start /b git push", "START /B /WAIT git push",
                        'start "" git push', 'start "" /b git push', r"start /d C:\w git push", "@git push", "@call git push", "cd w && call git push",
                        "start /usr/bin/git push", "sudo -P git push", "flock /lock git push",
                        "start -NoNewWindow git push", r"start /D C:\w git push"):
            self.assertEqual(self.cua("shell", op="run", command=command, shell_mode=True)[0], 2, command)
        for command in ("call build.cmd push", "start /b notepad git push", "@echo git push", 'start "" git status', "call", "start", "@"):
            self.assertEqual(self.cua("shell", op="run", command=command, shell_mode=True)[0], 0, command)

    def test_a_test_in_brackets_is_no_list(self):
        self.assertEqual(self.cua("shell", op="run", command="[ -f a.txt ] && git push", shell_mode=True)[0], 2)

    def test_an_operation_that_it_may_gain_is_judged(self):
        self.assertEqual(self.cua("shell", op="start", command="git push")[0], 2)

    def test_its_shell_runs_the_rest(self):
        for given in ({"op": "run", "command": "git status"}, {"op": "run", "command": ["git", "commit", "-m", "git push later"]},
                      {"op": "run", "command": '["git", "commit", "-m", "git push later"]'}, {"op": "run", "command": "[ -f a.txt ]"},
                      {"op": "which", "command": "git"}, {"op": "which", "command": "git push"}):
            self.assertEqual(self.cua("shell", **given)[0], 0, given)

    def test_its_web_client_only_reads_github(self):
        api = "https://api.github.com/repos/x/y/issues"
        for op in ("post", "put", "POST"):
            code, err = self.cua("http", op=op, url=api, body="{}")
            self.assertEqual(code, 2, op)
            self.assertIn("effect runner", err)
        self.assertEqual(self.cua("http", op="get", url=api)[0], 0)
        self.assertEqual(self.cua("http", op="post", url="http://127.0.0.1:8000/runs", body="{}")[0], 0)

    def test_what_it_cannot_read_of_them_is_refused(self):
        for tool, given in (("shell", {}), ("shell", {"op": "run"}), ("shell", {"op": "run", "command": 5}),
                            ("shell", {"op": "run", "command": ["git", 5]}), ("shell", {"op": "run", "command": '["git", 5]'}), ("shell", {"command": "ls"}),
                            ("http", {}), ("http", {"op": "post"}), ("http", {"op": 5, "url": "x"}), ("http", {"op": "post", "url": 5})):
            self.assertEqual(self.cua(tool, **given)[0], 2, (tool, given))

    def test_the_same_tools_of_a_server_with_another_name(self):
        event = {"tool_name": "mcp__other__shell", "tool_input": {"op": "run", "command": "git push"}}
        self.assertEqual(self.run_hook(event)[0], 2)

    def test_its_other_tools_pass(self):
        for tool in ("screenshot", "browser", "click", "shell_y"):
            self.assertEqual(self.cua(tool, op="run", command="git push")[0], 0, tool)


if __name__ == "__main__":
    unittest.main()
