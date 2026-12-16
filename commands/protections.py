"""Setup step 2: the credentials by name, and every protection the hosts
rely on, read back. Each check returns the reasons it fails for; an
empty list is a pass. Nothing here prints a value or a login."""

from __future__ import annotations

import base64
import binascii
import json
import ntpath
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from commands import expiry, probes
from ledger.control import CEILING, ceiling_of
from verify.control import RECORDED, settings  # noqa: F401  RECORDED is read by callers
from verify.owners import Owners

_API_TIMEOUT_S = 60
_PAGE = 100
_CODE_OWNERS = ".github/CODEOWNERS"
# read:org because gh stores a login only for a token that may read the organisation (HasMinimumScopes).
_SCOPES = {"repo", "workflow", "read:org"}
_LOCK = ("creation", "update", "deletion")
_PR_FLAGS = ("require_code_owner_review", "dismiss_stale_reviews_on_push", "require_last_push_approval")
# The environments of the documents repository and the secret that only each one's job may read.
# The review has one of two forms, and never both.
ENVIRONMENTS = {"read": {"READER_APP_KEY"}, "merge": {"RELEASE_APP_KEY"}, "review": {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"},
                "review-post": {"REVIEW_APP_KEY"}}
PLANS = ("team", "business", "enterprise")      # those with rules for a private repository
_WORKFLOW_PATHS = {".github/workflows/**", ".github/workflows/**/*", ".github/**", ".github/**/*"}


@dataclass(frozen=True)
class Answer:
    status: int | None        # None: no answer
    body: Any
    headers: dict[str, str]

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def said(self) -> str:
        return "no answer" if self.status is None else str(self.status)


class Api:
    """Read-only calls to GitHub with the host's own token."""

    def __init__(self, run: probes.Run):
        self._run = run

    def get(self, path: str) -> Answer:
        call = self._run(["gh", "api", "--include", path], _API_TIMEOUT_S)
        head, _, text = call.out.partition("\n\n")
        lines = head.splitlines()
        status = re.match(r"HTTP/\S+ (\d{3})", lines[0]) if lines else None
        if call.code is None or status is None:
            return Answer(None, None, {})
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        try:
            body = json.loads(text)
        except (ValueError, RecursionError):
            body = None
        return Answer(int(status.group(1)), body, headers)


# -- the owner's records ------------------------------------------------------

def check_records(view) -> tuple[dict | None, list[str]]:
    # No ceiling is the default, L4; one that cannot be read is a reason.
    why = ceiling_of(view.control_text(CEILING)).why
    reasons = [f"{why}: it must have exactly ceiling, frozen and schema 1, with a ceiling of L0 to L4"] if why else []
    found, more = settings(view.control_text("authority/settings.json"))
    return found, reasons + more + (_plan(found) if found is not None else [])


def _plan(found: dict) -> list[str]:
    """What the machine account cannot read, so the owner writes it. The rules of a private repository need Team."""
    plan = found.get("plan")
    if not isinstance(plan, dict) or set(plan) != {"name", "renews"} or plan["name"] not in PLANS \
            or expiry.plan(found).at is None:
        return [f"authority/settings.json: plan must have a name of {', '.join(PLANS)}, and the date when it renews"]
    return []


# -- reading lists, safely ------------------------------------------------------

def _objects(answer: Answer, *texts: str) -> list[dict] | None:
    """A complete list of objects that each have these text fields."""
    if not answer.ok or not isinstance(answer.body, list) or len(answer.body) >= _PAGE:
        return None
    for item in answer.body:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in texts):
            return None
    return answer.body


def _file_text(answer: Answer) -> str | None:
    body = answer.body
    if not answer.ok or not isinstance(body, dict) or body.get("encoding") != "base64":
        return None
    try:
        return base64.b64decode(body.get("content") or "").decode("utf-8")
    except (TypeError, ValueError, binascii.Error):
        return None


# -- branches, tags and pushes ------------------------------------------------

def _branch_rules(api: Api, repo: str, branch: str) -> tuple[list[dict] | None, str]:
    answer = api.get(f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page={_PAGE}")
    found = _objects(answer, "type")
    return found, f"{repo}: the rules of {branch} cannot be read ({answer.said})"


def _default_branch(api: Api, repo: str, branch: str) -> list[str]:
    found, why = _branch_rules(api, repo, branch)
    if found is None:
        return [why]
    reasons = []
    pulls = [r["parameters"] for r in found if r["type"] == "pull_request" and isinstance(r.get("parameters"), dict)]
    if not any(r["type"] == "pull_request" for r in found):
        reasons.append(f"{repo}: the default branch has no pull request rule")
    else:
        # Several rules add up, so one of them is enough for each flag.
        for flag in _PR_FLAGS:
            if not any(p.get(flag) is True for p in pulls):
                reasons.append(f"{repo}: the default branch does not set {flag}")
    if not any(r["type"] == "update" for r in found):
        reasons.append(f"{repo}: the default branch does not restrict update to the owner")
    return reasons


def _ledger_branch(api: Api, repo: str) -> list[str]:
    found, why = _branch_rules(api, repo, "ledger")
    if found is None:
        return [why]
    types = {r["type"] for r in found}
    reasons = [f"{repo}: the ledger branch does not refuse {t}"
               for t in ("non_fast_forward", "deletion") if t not in types]
    # Any other rule could stop a host's plain push or its merge commits.
    reasons += [f"{repo}: the ledger branch has the rule {t}, which can stop a host's push"
                for t in sorted(types - {"non_fast_forward", "deletion"})]
    return reasons


def _locked_branch(api: Api, repo: str, branch: str, shown: str) -> tuple[list[str], list[dict]]:
    found, why = _branch_rules(api, repo, branch)
    if found is None:
        return [why], []
    types = {r["type"] for r in found}
    return [f"{repo}: {shown} does not restrict {t} to the owner" for t in _LOCK if t not in types], found


def _rulesets(api: Api, repo: str, target: str) -> tuple[list[dict] | None, str]:
    """The active rulesets of one target, in full."""
    why = f"{repo}: the {target} rulesets cannot be read"
    answer = api.get(f"repos/{repo}/rulesets?targets={target}&per_page={_PAGE}")
    listed = _objects(answer)
    if listed is None or any(type(r.get("id")) is not int for r in listed):
        return None, why
    full = []
    for item in listed:
        body = api.get(f"repos/{repo}/rulesets/{item['id']}")
        if not body.ok or not isinstance(body.body, dict) or not isinstance(body.body.get("rules"), list):
            return None, why
        if body.body.get("target") == target and body.body.get("enforcement") == "active":
            full.append(body.body)
    return full, ""


def _tags(api: Api, repo: str, every: bool) -> list[str]:
    found, why = _rulesets(api, repo, "tag")
    if found is None:
        return [why]
    whole, partly = [], []              # the patterns and the rule types, and the patterns that it leaves out
    for ruleset in found:
        conditions = ruleset.get("conditions")
        names = conditions.get("ref_name") if isinstance(conditions, dict) else None
        if not isinstance(names, dict) or not all(isinstance(names.get(k), list) for k in ("include", "exclude")):
            continue
        one = {i for i in names["include"] if isinstance(i, str)}, {r.get("type") for r in ruleset["rules"] if isinstance(r, dict)}
        partly.append((*one, names["exclude"])) if names["exclude"] else whole.append(one)

    def locked(pattern: str, more: list[tuple[set, set]]) -> bool:
        return set(_LOCK) <= set().union(*(types for patterns, types in more if patterns & {"~ALL", pattern}))

    # A ruleset that leaves a pattern out counts when that pattern has rules of its own, as the version tags have.
    whole += [(patterns, types) for patterns, types, out in partly if all(isinstance(o, str) and locked(o, whole) for o in out)]
    if locked("~ALL" if every else "refs/tags/v*", whole):
        return []
    return [f"{repo}: {'every tag' if every else 'a v* tag'} can be created, updated or deleted by a host"]


def _workflow_push_rule(api: Api, repo: str) -> list[str]:
    found, why = _rulesets(api, repo, "push")
    if found is None:
        return [why]
    for ruleset in found:
        for rule in ruleset["rules"]:
            if not isinstance(rule, dict) or rule.get("type") != "file_path_restriction":
                continue
            parameters = rule.get("parameters")
            paths = parameters.get("restricted_file_paths") if isinstance(parameters, dict) else None
            if isinstance(paths, list) and any(p in _WORKFLOW_PATHS for p in paths if isinstance(p, str)):
                return []
    return [f"{repo}: no push rule restricts .github/workflows/ to the owner"]


# -- environments ---------------------------------------------------------------

def _listed(answer: Answer, key: str, *texts: str) -> list[dict] | None:
    """The list that an answer keeps under a name."""
    body = answer.body.get(key) if isinstance(answer.body, dict) else None
    return _objects(Answer(answer.status, body, {}), *texts)


def _environments(api: Api, repo: str, branch: str) -> list[str]:
    """A host can push a branch here, and an environment without its limit gives that branch the key."""
    reasons = []
    for name, secrets in ENVIRONMENTS.items():
        at, shown = f"repos/{repo}/environments/{name}", f"{repo}: the environment {name}"
        answer = api.get(at)
        limit = answer.body.get("deployment_branch_policy") if answer.ok and isinstance(answer.body, dict) else None
        allowed = _listed(api.get(f"{at}/deployment-branch-policies?per_page={_PAGE}"), "branch_policies", "name", "type")
        if not isinstance(limit, dict) or limit.get("custom_branch_policies") is not True \
                or allowed is None or [(p["name"], p["type"]) for p in allowed] != [(branch, "branch")]:
            reasons.append(f"{shown} is not there for {branch} alone ({answer.said})")
        held = _listed(api.get(f"{at}/secrets?per_page={_PAGE}"), "secrets", "name")
        if held is None or len(secrets & {s["name"] for s in held}) != 1:
            reasons.append(f"{shown} does not show one secret {' or '.join(sorted(secrets))}")
    return reasons


# -- code owners and workflows -----------------------------------------------

def _code_owners(api: Api, repo: str, owner: str, constants: dict) -> list[str]:
    """The owner alone for each file that only the owner may change: the file itself, the workflows and the
    code that the constants list. The verifying job reads the rest of what those run at each merge."""
    errors = api.get(f"repos/{repo}/codeowners/errors")
    if not errors.ok or not isinstance(errors.body, dict) or not isinstance(errors.body.get("errors"), list):
        return [f"{repo}: the code owners file cannot be checked ({errors.said})"]
    if errors.body["errors"]:
        return [f"{repo}: the code owners file has errors"]
    answer = api.get(f"repos/{repo}/contents/{_CODE_OWNERS}")
    text = _file_text(answer)
    if text is None:
        return [f"{repo}: {_CODE_OWNERS} cannot be read ({answer.said})"]
    # As the verifying job finds the lists: by the name that the constants give the repository.
    name = next((short for short, full in constants["repositories"].items() if full == repo), None)
    if name is None:
        return [f"{repo}: the constants on the control branch do not name it"]
    found, alone = Owners.read({_CODE_OWNERS: text.encode()}), {"@" + owner.lower()}
    reasons = [f"{repo}: the code owners line {why}" for _, why in found.refused]
    reasons += [f"{repo}: the code owners line for {line.pattern} does not name the owner alone" for line in found.lines if line.owners != alone]
    if not reasons:
        paths = [_CODE_OWNERS, *constants["set_one_workflows"].get(name, []), *constants["set_one_code"].get(name, [])]
        # A folder is covered when any file in it is, and any in a folder of it.
        reasons += [f"{repo}: code owners do not cover {p}" for p in paths
                    if any(found.of(p + x) != alone for x in (("any", "any/any") if p.endswith("/") else ("",)))]
    return reasons


_BASE_CONTEXT = re.compile(r"\b(pull_request_target|workflow_run)\b")
# With these the token of one workflow starts another one.
_STARTS_ANOTHER = re.compile(r"\brepository_dispatch\b|(?<![\w-])actions['\"]?\s*:\s*['\"]?write\b|\bwrite-all\b")
_HOST_EVENT = re.compile(r"\b(issue_comment|issues|discussion|discussion_comment|commit_comment|"
                         r"pull_request_review|pull_request_review_comment)\b")
_NAMES_A_HEAD = re.compile(r"refs/pull|\bpull/|head\.(sha|ref)\b|\bhead_ref\b|\bpr checkout\b")
_HAS_PERMISSIONS = re.compile(r"^permissions:", re.MULTILINE)
_MORE_THAN_READ = re.compile(r"\bwrite(-all)?\b|\bsecrets\b|\benvironment:")


def _workflow_risk(text: str) -> bool:
    # A `#` after a quote can be part of a text, so that line is read whole.
    text = "\n".join(re.sub(r"^([^'\"]*?)(?:^|\s)#.*$", r"\1", line) for line in text.splitlines())
    if _BASE_CONTEXT.search(text) or _STARTS_ANOTHER.search(text):
        return True
    if not _HOST_EVENT.search(text) or not _NAMES_A_HEAD.search(text):
        return False
    # A read-only token and no secret is the most such a run can reach.
    return not _HAS_PERMISSIONS.search(text) or bool(_MORE_THAN_READ.search(text))


def _workflows(api: Api, repo: str) -> list[str]:
    folder = f"repos/{repo}/contents/.github/workflows"
    answer = api.get(folder)
    if answer.status == 404:
        return []
    listed = _objects(answer, "path", "type")
    if listed is None:
        return [f"{repo}: the workflows cannot be read ({answer.said})"]
    reasons = []
    for item in listed:
        if item["type"] != "file":
            continue
        name = item["path"].rpartition("/")[2]
        text = _file_text(api.get(f"repos/{repo}/contents/{quote(item['path'], safe='/')}"))
        if text is None:
            reasons.append(f"{repo}: the workflow {name} cannot be read")
        elif _workflow_risk(text):
            reasons.append(f"{repo}: the workflow {name} can run a host's code with the repository's token")
    return reasons


# -- who may do what -----------------------------------------------------------

def _principals(api: Api, repo: str, owner: str, machine_account: str, may_write: bool) -> list[str]:
    reasons = []

    def hidden(answer: Answer) -> bool:
        # GitHub hides these lists from a token without the right; the owner's
        # dated record stands for them, and check_records requires it.
        return answer.status in (403, 404)

    answer = api.get(f"repos/{repo}/collaborators?affiliation=all&per_page={_PAGE}")
    people = _objects(answer, "login", "role_name")
    if people is None:
        if not hidden(answer):
            reasons.append(f"{repo}: the collaborators cannot be read ({answer.said})")
    else:
        bad = 0
        for p in people:
            login, role = p["login"].lower(), p["role_name"]
            if login == owner.lower() or role == "read":
                continue
            bad += not (login == machine_account.lower() and may_write and role == "write")
        if bad:
            reasons.append(f"{repo}: {bad} account(s) other than the owner hold more than they may")

    answer = api.get(f"repos/{repo}/teams?per_page={_PAGE}")
    teams = _objects(answer, "permission")
    if teams is None:
        if not hidden(answer):
            reasons.append(f"{repo}: the teams cannot be read ({answer.said})")
    elif any(t["permission"] not in ("pull", "read") for t in teams):
        reasons.append(f"{repo}: a team holds more than read")

    answer = api.get(f"repos/{repo}/keys?per_page={_PAGE}")
    keys = _objects(answer)
    if keys is None or any(type(k.get("read_only")) is not bool for k in keys):
        if not hidden(answer):
            reasons.append(f"{repo}: the deploy keys cannot be read ({answer.said})")
    elif not all(k["read_only"] for k in keys):
        reasons.append(f"{repo}: a deploy key can write")
    return reasons


def _own_role(info: dict, repo: str, may_write: bool) -> list[str]:
    reasons = []
    permissions = info.get("permissions") if isinstance(info.get("permissions"), dict) else {}
    if may_write:
        if not (permissions.get("pull") is True and permissions.get("push") is True
                and permissions.get("maintain") is False and permissions.get("admin") is False):
            reasons.append(f"{repo}: the machine account must have write and nothing more")
        if info.get("private") is not True:
            reasons.append(f"{repo}: is not private")
        return reasons
    if permissions.get("pull") is not True or any(
            permissions.get(k) is not False for k in ("push", "triage", "maintain", "admin")):
        reasons.append(f"{repo}: the machine account must have read and nothing more")
    if info.get("allow_forking") is not True:
        reasons.append(f"{repo}: forking is not allowed, so a host cannot work in its fork")
    return reasons


def check_repositories(api: Api, settings: dict, machine_account: str, constants: dict) -> list[str]:
    if not {"repositories", "set_one_workflows", "set_one_code"} <= set(constants):
        return ["the constants on the control branch cannot be read, so nobody knows what only the owner may change"]
    reasons = []
    docs, store, skill, owner = settings["docs"], settings["store"], settings["skill"], settings["owner"]
    for repo in [*settings["products"], skill, docs, store]:
        product, may_write = repo in settings["products"], repo in (docs, store)
        answer = api.get(f"repos/{repo}")
        info = answer.body if answer.ok and isinstance(answer.body, dict) else None
        if info is None or not isinstance(info.get("default_branch"), str):
            reasons.append(f"{repo}: the repository cannot be read ({answer.said})")
            continue
        reasons += _own_role(info, repo, may_write)
        reasons += _principals(api, repo, owner, machine_account, may_write)
        if repo == store:
            continue
        reasons += _default_branch(api, repo, info["default_branch"])
        if repo == skill:
            # Held like a product, which the account reads and forks; it has no releases.
            reasons += _code_owners(api, repo, owner, constants)
            reasons += _workflows(api, repo)
            continue
        reasons += _tags(api, repo, every=not product or repo.rpartition("/")[2].lower() == "vadgr-mobile")
        reasons += _code_owners(api, repo, owner, constants)
        reasons += _workflows(api, repo)
        if product:
            continue
        reasons += _ledger_branch(api, repo)
        locked, rules = _locked_branch(api, repo, "control", "the control branch")
        reasons += locked
        if any(r["type"] == "pull_request" for r in rules):
            reasons.append(f"{repo}: the control branch has a pull request rule, so HALT is not one commit")
        reasons += _locked_branch(api, repo, "owner/probe", "an owner/ branch")[0]
        reasons += _workflow_push_rule(api, repo)
        reasons += _environments(api, repo, info["default_branch"])
    return reasons


# -- credentials, by name ------------------------------------------------------

def check_token(api: Api, machine_account: str) -> list[str]:
    answer = api.get("user")
    login = answer.body.get("login") if answer.ok and isinstance(answer.body, dict) else None
    if not isinstance(login, str):
        return [f"the GitHub token cannot read its own account ({answer.said})"]
    reasons = []
    if login.lower() != machine_account.lower():
        reasons.append("the GitHub token is not the machine account's")
    scopes = {s.strip() for s in answer.headers.get("x-oauth-scopes", "").split(",") if s.strip()}
    if scopes != _SCOPES:
        missing, extra = sorted(_SCOPES - scopes), sorted(scopes - _SCOPES)
        reasons.append("the GitHub token scopes are not exactly repo, workflow and read:org"
                       + (f"; missing: {', '.join(missing)}" if missing else "")
                       + (f"; not allowed: {', '.join(extra)}" if extra else ""))
    return reasons


def _stored_logins(run: probes.Run) -> set[str] | None:
    """The logins gh keeps. With a token in the environment gh shows that one, not what it keeps, so it is
    asked without one."""
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    call = run(["gh", "auth", "status", "--json", "hosts"], _API_TIMEOUT_S, env=env)
    if call.code != 0:
        return None
    try:
        hosts = json.loads(call.out)["hosts"]
        logins = [a["login"] for accounts in hosts.values() for a in accounts]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return {l.lower() for l in logins} if all(isinstance(l, str) for l in logins) else None


def _private_keys(user_home: Path) -> bool | None:
    folder = user_home / ".ssh"
    try:
        if not folder.is_dir():
            return False
        for path in folder.rglob("*"):
            if path.is_file():
                with open(path, "rb") as fh:
                    if b"PRIVATE KEY-----" in fh.read(4096):
                        return True
    except OSError:
        return None
    return False


# gh's own helper, as `gh auth setup-git` writes it: gh by its name, or by the path where gh is.
_GH_HELPER = re.compile(r"""!(['"]?)(?P<program>.+?)\1\s+auth\s+git-credential""")
_KEYCHAIN_NOT_FOUND = 44


def _gh(helper: str, platform: str, gh: str | None) -> bool:
    found = _GH_HELPER.fullmatch(helper)
    if found is None:
        return False
    program, same = found.group("program"), (ntpath.normcase if platform == "windows" else str)
    return program in ("gh", "gh.exe") or (gh is not None and same(program) == same(gh))


def _readable(helper: str, platform: str, gh: str | None) -> bool:
    """Whether a credential helper keeps nothing this check cannot read: none, the cache, the file read
    below, gh's, and the stores read here of Windows and macOS."""
    words = helper.split()
    return (not words or words[0] == "cache" or words == ["store"] or _gh(helper, platform, gh)
            or (platform == "windows" and words[0] in ("manager", "manager-core"))
            or (platform == "macos" and words == ["osxkeychain"]))


def _helpers(run: probes.Run, platform: str) -> str | None:
    call = run(["git", "config", "--show-scope", "--get-regexp", r"^credential\..*helper$"], _API_TIMEOUT_S)
    if call.code == 1 and not call.out.strip():
        return None             # no helper at all
    if call.code != 0:
        return "the credential helpers of git cannot be read"
    for line in call.out.splitlines():
        helper = line.partition("\t")[2].partition(" ")[2].strip()
        if not _readable(helper, platform, shutil.which("gh")):
            return "git has a credential helper whose store this check cannot read"
    return None


def _keychain(run: probes.Run, bot: str) -> str | None:
    """The account of the keychain's item for github.com; the secret is never asked, so nothing prompts."""
    call = run(["security", "find-internet-password", "-s", "github.com"], _API_TIMEOUT_S)
    if call.code == _KEYCHAIN_NOT_FOUND:
        return None
    found = re.search(r'"acct"<blob>="([^"]*)"', call.out) if call.code == 0 else None
    if call.code != 0:
        return "the keychain cannot be read"
    return None if found is not None and found.group(1).lower() == bot else "a keychain item for GitHub is not the machine account's"


def check_owner_credentials(run: probes.Run, user_home: Path, platform: str, machine_account: str) -> list[str]:
    reasons, bot = [], machine_account.lower()
    logins = _stored_logins(run)
    if logins is None:
        reasons.append("the stored GitHub logins cannot be read")
    else:
        if logins - {bot}:
            reasons.append("a GitHub login other than the machine account's is stored on this machine")
        if bot not in logins:
            reasons.append("the machine account is not in the stored logins, so a supervisor that a reboot "
                           "starts has no GitHub login: sign gh in with its token, then run gh auth setup-git")
    keys = _private_keys(user_home)
    if keys is None:
        reasons.append("the SSH folder cannot be read")
    elif keys:
        reasons.append("an SSH private key is on this machine")
    # git-credential-store reads ~/.git-credentials, then $XDG_CONFIG_HOME/git/credentials, or
    # ~/.config/git/credentials when that variable is not set; both places are looked at.
    xdg = os.environ.get("XDG_CONFIG_HOME")
    stores = [user_home / ".git-credentials", user_home / ".config" / "git" / "credentials",
              *([Path(xdg) / "git" / "credentials"] if xdg else [])]
    if any(store.exists() for store in stores):
        reasons.append("git credentials are stored in a file on this machine")
    helpers = _helpers(run, platform)
    if helpers is not None:
        reasons.append(helpers)
    if platform == "macos":
        held = _keychain(run, bot)
        if held is not None:
            reasons.append(held)
    if platform == "windows":
        call = run(["cmdkey", "/list"], _API_TIMEOUT_S)
        if call.code != 0:
            reasons.append("the Windows credential store cannot be read")
        else:
            # Read by value and not by label, because Windows translates labels.
            entries = [e for e in re.split(r"\n\s*\n", call.out) if "github.com" in e.lower()]
            owned = [any(line.rpartition(": ")[2].strip().lower() == bot for line in e.splitlines()) for e in entries]
            if not all(owned):
                reasons.append("a Windows credential for GitHub is not the machine account's; gh keeps the "
                               "machine account's login in its own file with gh auth login --insecure-storage")
    return reasons


def check_agent(run: probes.Run) -> list[str]:
    reasons = []
    login = probes.agent(run)
    if login.result != "pass":
        reasons.append(login.why)
    # From an empty folder: the settings of the folder setup starts in could hide a connector
    # that every other session shows, or give the question another model.
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty:
            call = run(["claude", "mcp", "list"], 2 * _API_TIMEOUT_S, cwd=empty)
            if login.result == "pass" and (can := probes.fable(run, empty)).result != "pass":
                reasons.append(can.why)
    except OSError:
        return [*reasons, "there is no empty folder to ask the agent from"]
    if call.code != 0:
        reasons.append("the connectors of the agent login cannot be read")
    elif any(line.startswith("claude.ai") for line in call.out.splitlines()):
        reasons.append("the agent login has a connector")
    return reasons
