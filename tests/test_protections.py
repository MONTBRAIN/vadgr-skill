import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.control_support import VERSION_ONE
from tests.fake_github import (BOT, CEILING, DOCS, ENVIRONMENTS, LOCKED, NAMED, OWNER, PR_RULE, PRODUCTS, READ, RECORDED,
                               SETTINGS, SKILL, STORE, WRITE, FakeGitHub, FakeView, content, empty_home, rules, tag_ruleset)

from commands import protections as P
from commands.probes import Call

MOBILE = "ORG/vadgr-mobile"
CONSTANTS = {"repositories": NAMED,
             "set_one_workflows": {"docs": [".github/workflows/verify.yml"], "vadgr": [".github/workflows/secret-scan.yml"]},
             "set_one_code": {"skill": ["verify/", "oracle/"]}}


def repositories(github) -> list[str]:
    return P.check_repositories(P.Api(github), SETTINGS, BOT, CONSTANTS)


class ProtectedStateTests(unittest.TestCase):
    def test_the_protected_state_passes(self):
        github = FakeGitHub()
        self.assertEqual(repositories(github), [])
        self.assertEqual(P.check_token(P.Api(github), BOT), [])
        self.assertEqual(P.check_agent(github), [])
        self.assertEqual(P.check_records(FakeView(VERSION_ONE)), (SETTINGS, []))


class MissingProtectionTests(unittest.TestCase):
    def broken(self, path: str, change) -> list[str]:
        github = FakeGitHub()
        self.assertIn(path, github.answers)
        github.answers[path] = change(copy.deepcopy(github.answers[path]))
        return repositories(github)

    def one_reason(self, path, change, *words):
        reasons = self.broken(path, change)
        self.assertEqual(len(reasons), 1, reasons)
        for word in words:
            self.assertIn(word, reasons[0])

    def test_default_branch_rules(self):
        for repo in PRODUCTS + [SKILL, DOCS]:
            path = f"repos/{repo}/rules/branches/main?per_page=100"
            self.one_reason(path, lambda r: rules("update"), repo, "pull request")
            self.one_reason(path, lambda r: [PR_RULE], repo, "update")
            for key in PR_RULE["parameters"]:
                weak = {"type": "pull_request", "parameters": dict(PR_RULE["parameters"], **{key: False})}
                self.one_reason(path, lambda r, w=weak: [w] + rules("update"), repo, key)
                gone = {"type": "pull_request", "parameters": {k: v for k, v in PR_RULE["parameters"].items() if k != key}}
                self.one_reason(path, lambda r, g=gone: [g] + rules("update"), repo, key)

    def test_one_of_two_pull_request_rules_is_enough(self):
        weak = {"type": "pull_request", "parameters": {}}
        self.assertEqual(self.broken(f"repos/{DOCS}/rules/branches/main?per_page=100",
                                     lambda r: [weak, PR_RULE] + rules("update")), [])

    def test_ledger_branch(self):
        path = f"repos/{DOCS}/rules/branches/ledger?per_page=100"
        self.one_reason(path, lambda r: rules("deletion"), "ledger", "non_fast_forward")
        self.one_reason(path, lambda r: rules("non_fast_forward"), "ledger", "deletion")
        for blocked in ("update", "creation", "pull_request", "required_status_checks"):
            self.one_reason(path, lambda r, b=blocked: r + rules(b), "ledger", blocked)

    def test_control_and_owner_branches(self):
        for name in ("control", "owner%2Fprobe"):
            path = f"repos/{DOCS}/rules/branches/{name}?per_page=100"
            for kind in ("creation", "update", "deletion"):
                self.one_reason(path, lambda r, k=kind: [x for x in r if x["type"] != k], kind)
        self.one_reason(f"repos/{DOCS}/rules/branches/control?per_page=100", lambda r: r + [PR_RULE],
                        "control", "pull request")

    def test_tags(self):
        for repo in PRODUCTS + [DOCS]:
            path = f"repos/{repo}/rulesets/7"
            self.one_reason(path, lambda r: dict(r, enforcement="evaluate"), repo, "tag")
            self.one_reason(path, lambda r: dict(r, enforcement="disabled"), repo, "tag")
            self.one_reason(path, lambda r: dict(r, target="branch"), repo, "tag")
            self.one_reason(path, lambda r: tag_ruleset(["refs/tags/claims/**"]), repo, "tag")
            excluded = tag_ruleset(["~ALL"])
            excluded["conditions"]["ref_name"]["exclude"] = ["refs/tags/v9*"]
            self.one_reason(path, lambda r, e=excluded: e, repo, "tag")
            for kind in ("creation", "update", "deletion"):
                fewer = dict(tag_ruleset(["~ALL"]), rules=[x for x in LOCKED if x["type"] != kind])
                self.one_reason(path, lambda r, f=fewer: f, repo, "tag")
            self.one_reason(f"repos/{repo}/rulesets?targets=tag&per_page=100", lambda r: [], repo, "tag")
        for repo in (MOBILE, DOCS):
            self.one_reason(f"repos/{repo}/rulesets/7", lambda r: tag_ruleset(["refs/tags/v*"]), repo, "every tag")

    def test_a_rule_of_every_tag_is_enough_for_each_repository(self):
        for repo in PRODUCTS + [DOCS]:
            self.assertEqual(self.broken(f"repos/{repo}/rulesets/7", lambda r: tag_ruleset(["~ALL"])), [], repo)

    def test_each_pattern_that_a_rule_leaves_out_needs_rules_of_its_own(self):
        every = tag_ruleset(["~ALL"])
        every["conditions"]["ref_name"]["exclude"] = ["refs/tags/v*", "refs/tags/claims/**"]
        for mine, good in ((["refs/tags/v*"], False), (["refs/tags/v*", "refs/tags/claims/**"], True)):
            github = FakeGitHub()
            github.answers[f"repos/{DOCS}/rulesets?targets=tag&per_page=100"] = [{"id": 7}, {"id": 8}]
            github.answers.update({f"repos/{DOCS}/rulesets/7": every, f"repos/{DOCS}/rulesets/8": dict(tag_ruleset(mine), id=8)})
            self.assertEqual(repositories(github) == [], good, mine)

    def test_a_tag_that_the_rule_of_every_tag_leaves_out_has_a_rule_of_its_own(self):
        """The release app may create a version tag, so the rule of every other tag leaves those out."""
        every = tag_ruleset(["~ALL"])
        every["conditions"]["ref_name"]["exclude"] = ["refs/tags/v*"]
        versions = dict(tag_ruleset(["refs/tags/v*"]), id=8)
        for repo in PRODUCTS + [DOCS]:
            for own, good in ((versions, True), (dict(versions, rules=LOCKED[:2]), False), (dict(versions, enforcement="evaluate"), False),
                              (dict(tag_ruleset(["refs/tags/v1*"]), id=8), False), (dict(every, id=8), False)):
                github = FakeGitHub()
                github.answers[f"repos/{repo}/rulesets?targets=tag&per_page=100"] = [{"id": 7}, {"id": 8}]
                github.answers.update({f"repos/{repo}/rulesets/7": every, f"repos/{repo}/rulesets/8": own})
                self.assertEqual(repositories(github) == [], good, (repo, own))

    def test_workflow_push_rule(self):
        path = f"repos/{DOCS}/rulesets/9"
        self.one_reason(path, lambda r: dict(r, enforcement="evaluate"), "workflows")
        self.one_reason(path, lambda r: dict(r, target="branch"), "workflows")
        self.one_reason(path, lambda r: dict(r, rules=[]), "workflows")
        for paths in ([], ["src/**"], [".github/workflows/ci.yml"], [".github/workflows/*"]):
            rule = {"type": "file_path_restriction", "parameters": {"restricted_file_paths": paths}}
            self.one_reason(path, lambda r, x=rule: dict(r, rules=[x]), "workflows")

    def test_the_skill_repository_has_no_tag_rule_to_check(self):
        github = FakeGitHub()
        self.assertEqual(repositories(github), [])
        self.assertIn(f"repos/{SKILL}/contents/.github/CODEOWNERS", github.asked)
        self.assertNotIn(f"repos/{SKILL}/rulesets?targets=tag&per_page=100", github.asked)
        self.assertFalse([p for p in github.asked if p.startswith(f"repos/{SKILL}/rules/branches/")
                          and "/main?" not in p])

    def test_code_owners_hold_what_only_the_owner_may_change(self):
        """Each file that the owner alone may change has the owner as its one code owner, and an ordinary file needs none."""
        own = f"/.github/CODEOWNERS @{OWNER}\n"
        asked = {SKILL: ["/verify/", "/oracle/"], DOCS: ["/.github/workflows/verify.yml"], "ORG/vadgr": ["/.github/workflows/secret-scan.yml"], MOBILE: []}
        for repo, paths in asked.items():
            self.one_reason(f"repos/{repo}/codeowners/errors", lambda r: {"errors": [{"line": 1}]}, repo, "code owners")
            at, lines = f"repos/{repo}/contents/.github/CODEOWNERS", [f"{p} @{OWNER}\n" for p in paths]
            whole = own + "".join(lines)
            for text in (whole, f"* @{OWNER}\n", "# a note\n" + whole.replace(OWNER, OWNER.upper())):
                self.assertEqual(self.broken(at, lambda c, t=text: content(t)), [], (repo, text))
            self.one_reason(at, lambda c: content("".join(lines)), repo, ".github/CODEOWNERS")
            for n, path in enumerate(paths):
                rest = "".join(lines[:n] + lines[n + 1:])
                self.one_reason(at, lambda c, t=own + rest: content(t), repo, path.strip("/"))
            for text in ("", f"# * @{OWNER}\n", f"*.md @{OWNER}\n"):
                self.assertEqual(len(self.broken(at, lambda c, t=text: content(t))), 1 + len(paths), (repo, text))

    def test_without_the_list_of_what_the_owner_alone_changes_nothing_passes(self):
        for constants in ({}, *({k: v for k, v in CONSTANTS.items() if k != gone} for gone in CONSTANTS)):
            reasons = P.check_repositories(P.Api(FakeGitHub()), SETTINGS, BOT, constants)
            self.assertEqual((len(reasons), "constants" in reasons[0]), (1, True), reasons)

    def test_the_lists_are_found_by_the_name_that_the_constants_give_the_repository(self):
        own, at = f"/.github/CODEOWNERS @{OWNER}\n", f"repos/{DOCS}/contents/.github/CODEOWNERS"
        github = FakeGitHub()
        github.answers[at] = content(own)
        named = {**CONSTANTS, "repositories": {**CONSTANTS["repositories"], "papers": DOCS},
                 "set_one_workflows": {**CONSTANTS["set_one_workflows"], "papers": [".github/workflows/verify.yml"]}}
        for gone in (named["repositories"], named["set_one_workflows"]):
            gone.pop("docs")
        reasons = P.check_repositories(P.Api(github), SETTINGS, BOT, named)
        self.assertEqual((len(reasons), "verify.yml" in reasons[0]), (1, True), reasons)
        named["repositories"].pop("papers")
        reasons = P.check_repositories(P.Api(FakeGitHub()), SETTINGS, BOT, named)
        self.assertEqual((len(reasons), DOCS in reasons[0], "constants" in reasons[0]), (1, True, True), reasons)

    def test_a_folder_is_covered_with_the_folders_in_it(self):
        own, at = f"/.github/CODEOWNERS @{OWNER}\n", f"repos/{SKILL}/contents/.github/CODEOWNERS"
        self.one_reason(at, lambda c: content(own + f"/verify/* @{OWNER}\n/oracle/ @{OWNER}\n"), SKILL, "verify/")

    def test_a_line_of_the_code_owners_names_the_owner_alone(self):
        at = f"repos/{DOCS}/contents/.github/CODEOWNERS"
        for line in ("/scripts/", f"/scripts/ @{BOT}", f"/scripts/ @{OWNER} @{BOT}"):
            self.one_reason(at, lambda c, x=line: content(f"* @{OWNER}\n{x}\n"), DOCS, "/scripts/")

    def test_a_line_that_github_reads_in_another_way_refuses(self):
        at = f"repos/{DOCS}/contents/.github/CODEOWNERS"
        self.one_reason(at, lambda c: content(f"* @{OWNER}\n!/scripts/ @{OWNER}\n"), DOCS, "!/scripts/")

    def test_the_accounts_own_role(self):
        for repo in PRODUCTS + [SKILL]:
            for key in ("push", "maintain", "admin", "triage"):
                self.one_reason(f"repos/{repo}", lambda r, k=key: dict(r, permissions=dict(READ, **{k: True})), repo)
            self.one_reason(f"repos/{repo}", lambda r: dict(r, permissions=dict(READ, pull=False)), repo)
            self.one_reason(f"repos/{repo}", lambda r: dict(r, allow_forking=False), repo, "fork")
        for repo in (DOCS, STORE):
            for key in ("maintain", "admin"):
                self.one_reason(f"repos/{repo}", lambda r, k=key: dict(r, permissions=dict(WRITE, **{k: True})), repo)
            self.one_reason(f"repos/{repo}", lambda r: dict(r, permissions=READ), repo)
            self.one_reason(f"repos/{repo}", lambda r: dict(r, private=False), repo, "private")

    def test_other_principals(self):
        for repo in PRODUCTS + [SKILL, DOCS, STORE]:
            path = f"repos/{repo}/collaborators?affiliation=all&per_page=100"
            for role in ("write", "maintain", "admin", "triage", "a-custom-role"):
                self.one_reason(path, lambda r, x=role: r + [{"login": "stranger", "role_name": x}], repo)
            self.assertEqual(self.broken(path, lambda r: r + [{"login": "stranger", "role_name": "read"}]), [])
            self.one_reason(path, lambda r: [{"login": BOT, "role_name": "admin"}], repo)
            if repo in PRODUCTS + [SKILL]:
                self.one_reason(path, lambda r: [{"login": BOT, "role_name": "write"}], repo)
            self.one_reason(f"repos/{repo}/teams?per_page=100", lambda r: [{"slug": "t", "permission": "push"}], repo)
            self.assertEqual(self.broken(f"repos/{repo}/teams?per_page=100",
                                         lambda r: [{"slug": "t", "permission": "pull"}]), [])
            self.one_reason(f"repos/{repo}/keys?per_page=100", lambda r: [{"id": 1, "read_only": False}], repo)
            self.assertEqual(self.broken(f"repos/{repo}/keys?per_page=100",
                                         lambda r: [{"id": 1, "read_only": True}]), [])

    def test_a_full_page_is_not_read_as_the_whole_list(self):
        path = f"repos/{DOCS}/collaborators?affiliation=all&per_page=100"
        self.assertTrue(self.broken(path, lambda r: [{"login": f"u{n}", "role_name": "read"} for n in range(100)]))

    def test_workflows(self):
        for repo in PRODUCTS + [SKILL, DOCS]:
            path = f"repos/{repo}/contents/.github/workflows/ci.yml"
            for text in ("on: pull_request_target\n", "on:\n  workflow_run:\n", "on: [push, pull_request_target]\n",
                         '"on": {"workflow_run": {}}\n',
                         "on: issue_comment\njobs: x refs/pull/1/head\n",
                         "on: pull_request_review\njobs: ${{ github.event.pull_request.head.sha }}\n",
                         "on: issues\njobs: gh pr checkout 3\n",
                         "on: repository_dispatch\n", "on: push\npermissions:\n  actions: write\n", "on: push\npermissions: {contents: read, actions: write}\n",
                         "on: push\npermissions:\n  actions : write\n", "on: push\npermissions: {'actions' : write}\n",
                         "on: push\nx: {name: ' #1', permissions: {actions: write}}\n",
                         "on: push\npermissions:\n  actions: 'write'\n", "on: push\npermissions: write-all\n"):
                self.one_reason(path, lambda c, t=text: content(t), repo, "ci.yml")
            read_only = "on: issue_comment\npermissions:\n  contents: read\njobs: ${{ github.event.pull_request.head.sha }}\n"
            for more in ("\n      issues: write\n", "\npermissions: write-all\n", "\n x: ${{ secrets.TOKEN }}\n",
                         "\n    environment: release\n"):
                self.one_reason(path, lambda c, t=read_only + more: content(t), repo, "ci.yml")
            self.assertEqual(self.broken(path, lambda c: content(read_only)), [])
            for text in ("on: push # pull_request_target\n", "on: issue_comment\njobs: echo hi\n",
                         "on: push\njobs: refs/pull/1/head\n", "on: push\npermissions:\n  actions: read\n",
                         "on: push\nwith:\n  permission-actions: write\n"):
                self.assertEqual(self.broken(path, lambda c, t=text: content(t)), [], text)

    def test_a_repository_without_workflows_passes(self):
        github = FakeGitHub()
        github.status[f"repos/{DOCS}/contents/.github/workflows"] = 404
        self.assertEqual(repositories(github), [])

    def test_an_environment_gives_its_secret_to_the_default_branch_alone(self):
        for name, secret in ENVIRONMENTS.items():
            at = f"repos/{DOCS}/environments/{name}"
            for limit in (None, {"protected_branches": True, "custom_branch_policies": False}):
                self.one_reason(at, lambda r, x=limit: dict(r, deployment_branch_policy=x), DOCS, f"environment {name} ", "main")
            main = {"name": "main", "type": "branch"}
            for allowed in ([], [main, {"name": "x/*", "type": "branch"}], [{"name": "*", "type": "branch"}],
                            [{"name": "main", "type": "tag"}], [{"name": "other", "type": "branch"}]):
                self.one_reason(f"{at}/deployment-branch-policies?per_page=100",
                                lambda r, x=allowed: {"total_count": len(x), "branch_policies": x},
                                DOCS, f"environment {name} ", "main")
            for held in ([], [{"name": "ANOTHER"}]):
                self.one_reason(f"{at}/secrets?per_page=100", lambda r, x=held: {"total_count": len(x), "secrets": x},
                                DOCS, f"environment {name} ", secret)
            more = [{"name": secret}, {"name": "ANOTHER"}]
            self.assertEqual(self.broken(f"{at}/secrets?per_page=100", lambda r, x=more: {"secrets": x}), [])

    def test_the_review_has_one_of_two_secrets_and_never_both(self):
        at = f"repos/{DOCS}/environments/review/secrets?per_page=100"
        login, key = {"name": "CLAUDE_CODE_OAUTH_TOKEN"}, {"name": "ANTHROPIC_API_KEY"}
        for held in ([login], [key]):
            self.assertEqual(self.broken(at, lambda r, x=held: {"secrets": x}), [])
        for held in ([], [login, key]):
            self.one_reason(at, lambda r, x=held: {"secrets": x}, DOCS, "environment review ", "one secret")


class UnreadableTests(unittest.TestCase):
    HIDDEN = ("/collaborators?", "/teams?", "/keys?")

    def test_an_unreadable_answer_refuses(self):
        paths = [p for p in FakeGitHub().answers if p != "user"]
        for path in paths:
            for status in (403, 404, 500, None):
                github = FakeGitHub()
                github.status[path] = status
                reasons = repositories(github)
                hidden = any(h in path for h in self.HIDDEN) and status in (403, 404)
                absent = path.endswith("/contents/.github/workflows") and status == 404
                if hidden or absent:
                    self.assertEqual(reasons, [], (path, status))
                else:
                    self.assertTrue(reasons, (path, status))

    def test_a_good_looking_body_with_an_error_status_refuses(self):
        for path in [p for p in FakeGitHub().answers if p != "user"]:
            github = FakeGitHub()
            github.good_body_on_errors = True
            github.status[path] = 500
            self.assertTrue(repositories(github), path)
        github = FakeGitHub()
        github.good_body_on_errors = True
        github.status["user"] = 500
        self.assertTrue(P.check_token(P.Api(github), BOT))

    def test_malformed_text_refuses(self):
        for path in [p for p in FakeGitHub().answers if p != "user"]:
            for body in ("not json", "null", "7", '"x"', "[7]", '{"x": 1}', "[[]]", '[{"x": 1}]'):
                github = FakeGitHub()
                github.answers[path] = body
                self.assertTrue(repositories(github), (path, body))

    def test_every_answer_is_used(self):
        github = FakeGitHub()
        repositories(github)
        self.assertEqual(set(github.answers) - set(github.asked), {"user"})


class TokenTests(unittest.TestCase):
    def check(self, **changes) -> list[str]:
        github = FakeGitHub()
        for key, value in changes.items():
            setattr(github, key, value)
        return P.check_token(P.Api(github), BOT)

    def test_scopes_are_exact(self):
        # read:org, because gh stores a login only for a token that may read the organisation.
        for scopes in ("repo", "workflow", "", "repo, workflow", "repo, workflow, read:org, gist",
                       "repo, workflow, write:org", "admin:org"):
            self.assertEqual(len(self.check(scopes=scopes)), 1, scopes)
        self.assertEqual(self.check(scopes="read:org,workflow,repo"), [])

    def test_a_missing_scope_is_named_and_an_extra_one_too(self):
        self.assertIn("read:org", self.check(scopes="repo, workflow")[0])
        self.assertIn("gist", self.check(scopes="repo, workflow, read:org, gist")[0])

    def test_login(self):
        self.assertEqual(len(self.check(answers={"user": {"login": OWNER}})), 1)
        self.assertNotIn(OWNER, self.check(answers={"user": {"login": OWNER}})[0])
        self.assertTrue(self.check(answers={}))
        self.assertTrue(self.check(status={"user": None}))
        self.assertTrue(self.check(answers={"user": {"login": 4}}))

    def test_a_token_without_the_scope_header_refuses(self):
        github = FakeGitHub()
        answer = github(["gh", "api", "--include", "user"], 1)
        bare = lambda args, t: Call(0, answer.out.replace("X-Oauth-Scopes", "X-Other"), "")  # noqa: E731
        self.assertTrue(P.check_token(P.Api(bare), BOT))


class RecordTests(unittest.TestCase):
    def check(self, name: str, value) -> list[str]:
        view = FakeView(VERSION_ONE)
        if value is None:
            del view.texts[name]
        else:
            view.texts[name] = value if isinstance(value, str) else json.dumps(value)
        return P.check_records(view)[1]

    def test_the_plan(self):
        name = "authority/settings.json"
        for plan in ({"name": "team", "renews": "2027-06-01"}, {"name": "enterprise", "renews": "2020-01-01"}):
            self.assertEqual(self.check(name, dict(SETTINGS, plan=plan)), [])
        self.assertEqual(len(self.check(name, {k: v for k, v in SETTINGS.items() if k != "plan"})), 1)
        for plan in (None, [], "team", {}, {"name": "free", "renews": "2027-06-01"}, {"name": "Team", "renews": "2027-06-01"}, {"name": "team"},
                     {"name": "team", "renews": None}, {"name": "team", "renews": "2027-13-01"}, {"name": "team", "renews": "1 June"},
                     {"name": "team", "renews": "2027-06-01", "more": 1}):
            reasons = self.check(name, dict(SETTINGS, plan=plan))
            self.assertEqual((len(reasons), "plan" in reasons[0]), (1, True), plan)

    def test_ceiling(self):
        for value in ("{", "[]", {}, dict(CEILING, ceiling="L5"), dict(CEILING, ceiling=2), dict(CEILING, ceiling="l2"),
                      dict(CEILING, schema=2), dict(CEILING, frozen="no"), dict(CEILING, extra=1)):
            self.assertEqual(len(self.check("authority/ceiling.json", value)), 1, value)
        for level in ("L0", "L1", "L2", "L3", "L4"):
            self.assertEqual(self.check("authority/ceiling.json", dict(CEILING, ceiling=level)), [])
        # No ceiling is the default, L4.
        self.assertEqual(self.check("authority/ceiling.json", None), [])
        self.assertEqual(self.check("authority/ceiling.json", dict(CEILING, frozen=True)), [])

    def test_settings(self):
        for value in (None, "{", "[]", {}, dict(SETTINGS, schema=2), dict(SETTINGS, owner=""),
                      dict(SETTINGS, owner=[]), dict(SETTINGS, products=[]), dict(SETTINGS, products="x"),
                      dict(SETTINGS, products=[3]), dict(SETTINGS, docs="nodash"), dict(SETTINGS, store="a/b/c"),
                      dict(SETTINGS, recorded=[]), dict(SETTINGS, extra=1), dict(SETTINGS, docs=SETTINGS["store"]),
                      dict(SETTINGS, products=["ORG/x?y"]), {k: v for k, v in SETTINGS.items() if k != "skill"},
                      dict(SETTINGS, skill=None), dict(SETTINGS, skill="nodash"), dict(SETTINGS, skill=DOCS),
                      dict(SETTINGS, skill=PRODUCTS[0])):
            settings, reasons = None, self.check("authority/settings.json", value)
            self.assertTrue(reasons, value)

    def test_each_recorded_setting(self):
        for key in RECORDED:
            for bad in (None, "", "yes", "2026-13-01", "2026-12-01T00:00:00Z", True, 20261201):
                recorded = dict(SETTINGS["recorded"])
                if bad is None:
                    del recorded[key]
                else:
                    recorded[key] = bad
                reasons = self.check("authority/settings.json", dict(SETTINGS, recorded=recorded))
                self.assertEqual(len(reasons), 1, (key, bad))
                self.assertIn(key, reasons[0])
        self.assertTrue(self.check("authority/settings.json",
                                   dict(SETTINGS, recorded=dict(SETTINGS["recorded"], unknown="2026-12-01"))))


class MachineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="vadgr-user-"))
        self.user = empty_home(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def check(self, platform="windows", **changes) -> list[str]:
        github = FakeGitHub()
        for key, value in changes.items():
            setattr(github, key, value)
        return P.check_owner_credentials(github, self.user, platform, BOT)

    def test_a_clean_machine_passes(self):
        for platform in ("windows", "wsl", "linux", "macos"):
            self.assertEqual(self.check(platform), [])

    def test_another_github_login_refuses_and_is_not_named(self):
        reasons = self.check(logins=[BOT, OWNER])
        self.assertEqual(len(reasons), 1)
        self.assertNotIn(OWNER, reasons[0])
        self.assertEqual(self.check(logins=[BOT.upper()]), [])

    def test_the_machine_accounts_login_must_be_stored(self):
        # A supervisor that a reboot starts has no token in its environment, only what gh stores.
        reasons = self.check(logins=[])
        self.assertEqual(len(reasons), 1)
        self.assertIn("not in the stored logins", reasons[0])
        # Only the owner's login: the bot's is missing and another is there, so both are said.
        reasons = self.check(logins=[OWNER])
        self.assertEqual(len(reasons), 2)
        self.assertTrue(any("not in the stored logins" in r for r in reasons))

    def test_the_stored_logins_are_read_without_a_token_in_the_environment(self):
        github = FakeGitHub()
        with mock.patch.dict(os.environ, {"GH_TOKEN": "x", "GITHUB_TOKEN": "y"}):
            P.check_owner_credentials(github, self.user, "linux", BOT)
        self.assertIsNotNone(github.auth_env)
        self.assertFalse({"GH_TOKEN", "GITHUB_TOKEN"} & set(github.auth_env))

    def test_an_unreadable_login_list_refuses(self):
        for call in (Call(None, "", "absent"), Call(0, "x", ""), Call(0, "[]", ""), Call(0, '{"hosts": 3}', ""),
                     Call(0, '{"hosts": {"github.com": [{"login": 3}]}}', ""), Call(1, "{}", ""),
                     Call(1, json.dumps({"hosts": {"github.com": [{"login": BOT}]}}), "")):
            github = FakeGitHub()
            run = lambda a, t, c=call, **_: c if a[:2] == ["gh", "auth"] else github(a, t)  # noqa: E731
            self.assertTrue(P.check_owner_credentials(run, self.user, "linux", BOT), call)

    def test_an_ssh_private_key_refuses_and_a_public_one_does_not(self):
        ssh = self.user / ".ssh"
        ssh.mkdir()
        (ssh / "known_hosts").write_text("x", encoding="utf-8")
        (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAAA", encoding="utf-8")
        self.assertEqual(self.check(), [])
        (ssh / "work_key").write_text("-----BEGIN OPENSSH " + "PRIVATE KEY-----" + chr(10) + "x", encoding="utf-8")
        reasons = self.check()
        self.assertEqual(len(reasons), 1)
        self.assertNotIn("work_key", reasons[0])

    def test_a_stored_git_credential_refuses(self):
        (self.user / ".git-credentials").write_text("https://x:y@github.com", encoding="utf-8")
        reasons = self.check()
        self.assertEqual(len(reasons), 1)
        self.assertNotIn("x:y", reasons[0])

    def test_a_windows_credential_of_another_login_refuses(self):
        entry = "    Target: LegacyGeneric:target=git:https://github.com" + chr(10) + "    Type: Generic" + chr(10) + \
                "    User: {}" + chr(10) + chr(10)
        self.assertEqual(self.check(cmdkey=entry.format(BOT)), [])
        reasons = self.check(cmdkey=entry.format(BOT) + entry.format(OWNER))
        self.assertEqual(len(reasons), 1)
        self.assertNotIn(OWNER, reasons[0])
        self.assertEqual(len(self.check(cmdkey=entry.replace("    User: {}" + chr(10), ""))), 1)
        self.assertEqual(self.check("linux", cmdkey=entry.format(OWNER)), [])

    def test_the_credential_file_of_git_in_its_config_folder_refuses(self):
        (self.user / ".config" / "git").mkdir(parents=True)
        (self.user / ".config" / "git" / "credentials").write_text("https://x:y@github.com", encoding="utf-8")
        for platform in ("linux", "macos"):
            reasons = self.check(platform)
            self.assertEqual(len(reasons), 1, platform)
            self.assertNotIn("x:y", reasons[0])

    def test_the_credential_file_where_xdg_config_home_points_refuses(self):
        other = self.root / "xdg"
        (other / "git").mkdir(parents=True)
        (other / "git" / "credentials").write_text("https://x:y@github.com", encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "none")}):
            self.assertEqual(self.check("linux"), [])
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(other)}):
            self.assertEqual(len(self.check("linux")), 1)

    def test_a_credential_helper_that_this_check_cannot_read_refuses(self):
        gh = "global\tcredential.https://github.com.helper \nglobal\tcredential.https://github.com.helper !/usr/bin/gh auth git-credential\n"
        where = {"linux": "/usr/bin/gh", "windows": "C:\\Program Files\\GitHub CLI\\gh.exe", "macos": None, "wsl": None}
        fine = {"linux": ["", gh, "global\tcredential.helper cache --timeout=3600\n", "global\tcredential.helper store\n"],
                "windows": ["system\tcredential.helper manager\n", "global\tcredential.helper !'C:\\Program Files\\GitHub CLI\\gh.exe' auth git-credential\n"],
                "macos": ["system\tcredential.helper osxkeychain\n"]}
        for platform, helpers in fine.items():
            for text in helpers:
                with mock.patch.object(P.shutil, "which", lambda name, at=where[platform]: at):
                    self.assertEqual(self.check(platform, helpers=text), [], (platform, text))
        for platform, text in (("linux", "global\tcredential.helper libsecret\n"), ("linux", "system\tcredential.helper manager\n"),
                               ("linux", "global\tcredential.helper store --file /x\n"), ("wsl", "global\tcredential.helper /mnt/c/x/git-credential-manager.exe\n"),
                               ("macos", "global\tcredential.helper libsecret\n"), ("linux", "global\tcredential.helper osxkeychain\n")):
            self.assertEqual(len(self.check(platform, helpers=text)), 1, (platform, text))

    def test_a_list_of_helpers_that_ends_badly_is_not_read_as_none(self):
        self.assertEqual(len(self.check("linux", helpers="global\tcredential.helper cache\n", helpers_code=1)), 1)

    def test_gh_is_the_helper_only_by_its_name_or_where_it_is(self):
        line = "global\tcredential.helper !{} auth git-credential\n"
        with mock.patch.object(P.shutil, "which", lambda name: "/usr/bin/gh"):
            for prog in ("gh", "/usr/bin/gh", "'/usr/bin/gh'"):
                self.assertEqual(self.check("linux", helpers=line.format(prog)), [], prog)
            for prog in ("/tmp/x/gh", "'/opt/a b/gh'", "/usr/bin/gh-other"):
                self.assertEqual(len(self.check("linux", helpers=line.format(prog))), 1, prog)
        with mock.patch.object(P.shutil, "which", lambda name: None):
            self.assertEqual(len(self.check("linux", helpers=line.format("/usr/bin/gh"))), 1)
        with mock.patch.object(P.shutil, "which", lambda name: "C:\\Program Files\\GitHub CLI\\gh.exe"):
            self.assertEqual(self.check("windows", helpers=line.format("'c:/program files/github cli/gh.exe'")), [])

    def test_a_keychain_item_of_another_login_refuses_and_is_not_named(self):
        self.assertEqual(self.check("macos", keychain=BOT), [])
        reasons = self.check("macos", keychain=OWNER)
        self.assertEqual(len(reasons), 1)
        self.assertNotIn(OWNER, reasons[0])
        self.assertEqual(self.check("linux", keychain=OWNER), [])

    def test_an_unreadable_credential_store_refuses(self):
        github = FakeGitHub()
        run = lambda a, t, **_: Call(None, "", "absent") if a[0] == "cmdkey" else github(a, t)  # noqa: E731
        self.assertTrue(P.check_owner_credentials(run, self.user, "windows", BOT))


class AgentTests(unittest.TestCase):
    def check(self, **changes) -> list[str]:
        github = FakeGitHub()
        for key, value in changes.items():
            setattr(github, key, value)
        return P.check_agent(github)

    def test_a_connector_refuses_and_is_not_named(self):
        reasons = self.check(mcp="Checking" + chr(10) + chr(10) + "claude.ai Secret Docs: https://x - Connected" + chr(10))
        self.assertEqual(len(reasons), 1)
        self.assertNotIn("Secret", reasons[0])

    def test_a_local_server_is_not_a_connector(self):
        self.assertEqual(self.check(mcp="vadgr-cua: vadgr-cua - Connected" + chr(10)), [])

    def test_not_logged_in_and_unreadable(self):
        self.assertEqual(len(self.check(agent={"loggedIn": False})), 1)
        github = FakeGitHub()
        for call in (Call(None, "", "absent"), Call(1, "", "failed")):
            run = lambda a, t, cwd=None, c=call: c if a[:2] == ["claude", "mcp"] else github(a, t)  # noqa: E731
            self.assertTrue(P.check_agent(run))

    def test_the_connectors_are_read_where_no_project_can_hide_them(self):
        github, seen = FakeGitHub(), []

        def run(args, timeout_s, cwd=None):
            if args[:2] in (["claude", "mcp"], ["claude", "-p"]):
                seen.append((cwd, os.listdir(cwd)))
            return github(args, timeout_s)

        self.assertEqual(P.check_agent(run), [])
        self.assertEqual([held for _, held in seen], [[], []])
        for cwd, _ in seen:
            self.assertNotEqual(Path(cwd).resolve(), Path.cwd().resolve())
            self.assertFalse(Path(cwd).exists())

    def test_a_login_that_cannot_use_fable(self):
        answered = Call(0, json.dumps({"is_error": False, "modelUsage": {"claude-opus-5-5": {}}}), "")
        self.assertEqual(self.check(fable=answered), ["this login cannot use Fable"])

    def test_a_login_that_is_not_good_is_not_asked(self):
        self.assertEqual(self.check(agent={"loggedIn": False}, fable=Call(1, "", "")), ["the agent is not logged in"])

    def test_no_empty_folder_is_a_reason(self):
        with mock.patch.object(P.tempfile, "TemporaryDirectory", side_effect=PermissionError("no")):
            self.assertEqual(self.check(), ["there is no empty folder to ask the agent from"])

    def test_no_value_is_printed(self):
        self.assertNotIn("secret.example", repr(self.check(agent={"loggedIn": False, "email": "fleet@secret.example"})))


if __name__ == "__main__":
    unittest.main()
