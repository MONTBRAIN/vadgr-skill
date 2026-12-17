"""A GitHub, a machine and an agent login in the fully protected state.
Each test breaks one thing in it."""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path

from commands.probes import Call

OWNER, BOT = "the-owner", "vadgr-bot"
DOCS, STORE, SKILL = "ORG/docs", "ORG/store", "ORG/skill"
PRODUCTS = ["ORG/vadgr", "ORG/vadgr-mobile"]
NAMED = {repo.rpartition("/")[2]: repo for repo in (*PRODUCTS, DOCS, SKILL)}         # as the constants name them
RECORDED = ("bypass_actors", "collaborators", "members_cannot_create", "fork_workflows_read_only",
            "store_actions_off", "secretless_trusts", "tailnet_copy_rule", "tailnet_host_policy",
            "agent_login_connectors_off", "workflow_tokens_read_only", "no_secret_outside_an_environment")
SETTINGS = {"schema": 1, "owner": OWNER, "docs": DOCS, "store": STORE, "skill": SKILL, "products": PRODUCTS,
            "recorded": {key: "2026-12-01" for key in RECORDED},
            "plan": {"name": "enterprise", "renews": "2027-06-01"}}
CEILING = {"schema": 1, "ceiling": "L2", "frozen": False}

READ = {"admin": False, "maintain": False, "push": False, "triage": False, "pull": True}
ENVIRONMENTS = {"read": "READER_APP_KEY", "merge": "RELEASE_APP_KEY", "review": "CLAUDE_CODE_OAUTH_TOKEN",
                "review-post": "REVIEW_APP_KEY"}
WRITE = dict(READ, push=True, triage=True)
PR_RULE = {"type": "pull_request", "parameters": {"require_code_owner_review": True,
                                                  "dismiss_stale_reviews_on_push": True,
                                                  "require_last_push_approval": True}}


def rules(*types: str) -> list:
    return [{"type": t, "parameters": None} for t in types]


LOCKED = rules("creation", "update", "deletion")


def content(text: str) -> dict:
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def tag_ruleset(include: list[str]) -> dict:
    return {"id": 7, "target": "tag", "enforcement": "active",
            "conditions": {"ref_name": {"include": include, "exclude": []}}, "rules": LOCKED}


class FakeGitHub:
    def __init__(self):
        a: dict[str, object] = {}
        a["user"] = {"login": BOT}
        for repo in PRODUCTS + [SKILL, DOCS, STORE]:
            private = repo in (DOCS, STORE)
            a[f"repos/{repo}"] = {"private": private, "default_branch": "main", "allow_forking": True,
                                  "permissions": WRITE if private else READ}
            a[f"repos/{repo}/collaborators?affiliation=all&per_page=100"] = [
                {"login": OWNER, "role_name": "admin"},
                {"login": BOT, "role_name": "write" if private else "read"}]
            a[f"repos/{repo}/teams?per_page=100"] = []
            a[f"repos/{repo}/keys?per_page=100"] = []
        for repo in PRODUCTS + [SKILL, DOCS]:
            a[f"repos/{repo}/rules/branches/main?per_page=100"] = [PR_RULE] + rules("update")
            a[f"repos/{repo}/codeowners/errors"] = {"errors": []}
            a[f"repos/{repo}/contents/.github/CODEOWNERS"] = content(f"* @{OWNER}\n")
            a[f"repos/{repo}/contents/.github/workflows"] = [{"path": ".github/workflows/ci.yml", "type": "file"}]
            a[f"repos/{repo}/contents/.github/workflows/ci.yml"] = content(
                "on:\n  push:\n  pull_request:\n# pull_request_target is forbidden here\njobs: {}\n")
        for repo in PRODUCTS + [DOCS]:
            a[f"repos/{repo}/rulesets?targets=tag&per_page=100"] = [{"id": 7}]
            a[f"repos/{repo}/rulesets/7"] = tag_ruleset(
                ["refs/tags/v*"] if repo == "ORG/vadgr" else ["~ALL"])
        a[f"repos/{DOCS}/rules/branches/ledger?per_page=100"] = rules("non_fast_forward", "deletion")
        a[f"repos/{DOCS}/rules/branches/control?per_page=100"] = copy.deepcopy(LOCKED)
        a[f"repos/{DOCS}/rules/branches/owner%2Fprobe?per_page=100"] = copy.deepcopy(LOCKED)
        a[f"repos/{DOCS}/rulesets?targets=push&per_page=100"] = [{"id": 9}]
        a[f"repos/{DOCS}/rulesets/9"] = {
            "id": 9, "target": "push", "enforcement": "active",
            "rules": [{"type": "file_path_restriction",
                       "parameters": {"restricted_file_paths": [".github/workflows/**/*"]}}]}
        for name, secret in ENVIRONMENTS.items():
            at = f"repos/{DOCS}/environments/{name}"
            a[at] = {"name": name, "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
            a[f"{at}/deployment-branch-policies?per_page=100"] = {
                "total_count": 1, "branch_policies": [{"id": 1, "name": "main", "type": "branch"}]}
            a[f"{at}/secrets?per_page=100"] = {"total_count": 1, "secrets": [{"name": secret}]}
        self.answers = copy.deepcopy(a)
        self.status: dict[str, int | None] = {}
        self.good_body_on_errors = False
        self.scopes = "repo, workflow, read:org"
        self.logins = [BOT]
        self.agent = {"loggedIn": True, "email": "fleet@secret.example"}
        self.fable: Call | None = None      # overrides the answer of the model
        self.mcp = "Checking MCP server health" + chr(10) + chr(10) + "No MCP servers configured." + chr(10)
        self.cmdkey = "Currently stored credentials:" + chr(10)
        self.helpers = ""        # what `git config --show-scope --get-regexp` lists of credential helpers
        self.keychain = None     # the account of a Mac's keychain item for github.com
        self.helpers_code = None  # the exit of that git config call, when not the usual one
        self.asked: list[str] = []

    def __call__(self, args: list[str], timeout_s: float, cwd: str | None = None, env: dict | None = None) -> Call:
        if args[:3] == ["gh", "auth", "status"]:
            self.auth_env = env
        if args[:3] == ["gh", "api", "--include"]:
            return self._api(args[3])
        if args[:3] == ["gh", "auth", "status"]:
            return Call(0, json.dumps({"hosts": {"github.com": [{"login": l} for l in self.logins]}}), "")
        if args[:3] == ["claude", "auth", "status"]:
            return Call(0, json.dumps(self.agent), "")
        if args[:2] == ["claude", "-p"]:
            return self.fable or Call(0, json.dumps({"is_error": False, "modelUsage": {"claude-fable-5-2": {}}}), "")
        if args[:3] == ["claude", "mcp", "list"]:
            return Call(0, self.mcp, "")
        if args[0] == "tailscale":
            return Call(None, "", "tailscale is not installed")
        if args[0] == "cmdkey":
            return Call(0, self.cmdkey, "")
        if args[:2] == ["git", "config"]:
            return Call(self.helpers_code if self.helpers_code is not None else 0 if self.helpers else 1, self.helpers, "")
        if args[0] == "security":
            return Call(44, "", "") if self.keychain is None else Call(0, f'    "acct"<blob>="{self.keychain}"\n', "")
        raise AssertionError(f"unexpected call {args}")

    def _api(self, path: str) -> Call:
        self.asked.append(path)
        status = self.status.get(path, 200 if path in self.answers else 404)
        if status is None:
            return Call(None, "", "gave no answer")
        good = status == 200 or self.good_body_on_errors
        body = self.answers.get(path, {}) if good else {"message": "refused"}
        text = body if isinstance(body, str) else json.dumps(body)
        head = [f"HTTP/2.0 {status} X", "Content-Type: application/json", f"X-Oauth-Scopes: {self.scopes}", "", ""]
        return Call(0 if status == 200 else 1, chr(10).join(head) + text, "")


class FakeView:
    def __init__(self, hosts: dict):
        self.texts = {"authority/ceiling.json": json.dumps(CEILING),
                      "authority/settings.json": json.dumps(SETTINGS)}
        self.hosts = hosts

    def host_map(self):
        return self.hosts

    def control_text(self, path: str):
        return self.texts.get(path)


def empty_home(root: Path) -> Path:
    home = root / "user"
    home.mkdir()
    return home
