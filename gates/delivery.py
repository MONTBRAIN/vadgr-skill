"""The gates of the delivery, read from GitHub and from the default branches: what the owner
did, and what the checks of a pull request say. One JSON answer.

    delivery.py <gate> --item <id> --head <commit> [--pr <number>] --nonce <n> --token <t>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import host as H  # noqa: E402
from commands.probes import run_tool  # noqa: E402
from commands.protections import Api  # noqa: E402
from effects.branches import design_branch, item_branch  # noqa: E402
from effects.github import Unreadable, branch_repo  # noqa: E402
from effects.run import tools  # noqa: E402
from gates.desk import Desk, Refused, Unjudged  # noqa: E402
from gates.items import Item, current as current_item  # noqa: E402
from gates import decided, reviewed  # noqa: E402
from gates.mode import approval, current, digest, listed, settings_of  # noqa: E402
from ledger.control import MODE, mode_of  # noqa: E402
from ledger import gitcmd  # noqa: E402
from oracle.plans import patch_named  # noqa: E402
from supervisor.worktrees import Registry  # noqa: E402
from verify import checks  # noqa: E402
from verify.facts import Facts  # noqa: E402
from verify.mode import as_of, open_iteration  # noqa: E402
from verify.review_fetch import used_today  # noqa: E402

_HEAD = re.compile(r"\A[0-9a-f]{40}\Z")
_NUMBER = re.compile(r"\A[1-9][0-9]*\Z")
_PAGE, _PAGES, _TIMEOUT_S = 100, 20, 600


def now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def api_of() -> Any:
    return Api(run_tool)


def download(docs: str, run: int, folder: Path, name: str = "verdict") -> bool:
    """An artifact of a run, into a folder."""
    return run_tool(["gh", "run", "download", str(run), "-R", docs, "-n", name, "-D", str(folder)], _TIMEOUT_S).code == 0


def fork_of(desk: Desk, repo: str) -> str:
    return branch_repo(tools(desk.home, run_tool), repo)


class NotApproved(Refused):
    """Only the owner's approval is missing."""


class Delivery:
    def __init__(self, desk: Desk, item: Item, head: str, number: str | None):
        self.desk, self.item, self.head, self.number, self.api = desk, item, head, number, api_of()
        self.more: dict = {}         # what the gate record also says
        self.name = item.repo.rpartition("/")[2]

    # -- reading -----------------------------------------------------------------------

    def read(self, path: str, missing: bool = False) -> dict | None:
        """None for a 404 that the caller takes for an absence. No answer is none."""
        answer = self.api.get(path)
        if missing and answer.status == 404:
            return None
        if answer.status != 200 or not isinstance(answer.body, dict):
            raise Unjudged(f"{path}: {answer.status}")
        return answer.body

    def pull(self, repo: str | None = None) -> dict:
        """The pull request of this head to the default branch of the item's repository, or of repo."""
        repo = repo or self.item.repo
        if not self.number or not _NUMBER.match(self.number):
            raise Unjudged("give the number of the pull request")
        pull = self.read(f"repos/{repo}/pulls/{self.number}")
        head, base = pull.get("head"), pull.get("base")
        base_repo = base.get("repo") if isinstance(base, dict) else None
        if not isinstance(head, dict) or not isinstance(base_repo, dict):
            raise Unjudged("the pull request cannot be read")
        if head.get("sha") != self.head:
            raise Refused(f"#{self.number} is of another head")
        if base_repo.get("full_name") != repo or not base.get("ref") or base["ref"] != base_repo.get("default_branch"):
            raise Refused(f"#{self.number} does not go to the default branch of {repo}")
        return pull

    def fetched(self, name: str, *refs: str) -> Path:
        clone = self.desk.home / "repos" / name
        remote = "upstream" if "upstream" in self.git(clone, "remote").split() else "origin"
        self.git(clone, "fetch", "-q", "--no-tags", "--refmap=", remote, *refs)
        return clone

    @staticmethod
    def git(clone: Path, *args: str) -> str:
        return gitcmd.run(clone, *args, timeout=_TIMEOUT_S).stdout.strip()

    def holds(self, clone: Path, ref: str, commit: str) -> bool:
        return gitcmd.run(clone, "merge-base", "--is-ancestor", commit, ref, timeout=_TIMEOUT_S, check=False).returncode == 0

    # -- the gates -----------------------------------------------------------------------

    def runs(self, repo: str, commit: str) -> tuple[list[dict], object]:
        """The check runs of a commit, and how many GitHub counts."""
        rows: list[dict] = []
        for page in range(1, _PAGES + 1):
            got = self.read(f"repos/{repo}/commits/{commit}/check-runs?per_page={_PAGE}&page={page}")
            some = got.get("check_runs")
            if not isinstance(some, list) or not all(isinstance(r, dict) for r in some):
                raise Unjudged("the checks cannot be read")
            rows += some
            if len(some) < _PAGE:
                break
        return rows, got.get("total_count")

    def review_app(self, repo: str, pull: dict) -> int | None:
        return checks.review_app(Facts(self.api, {repo: repo}).required(repo, pull["base"]["ref"]))

    def ci(self) -> str:
        pull = self.pull()
        if pull.get("state") != "open":
            raise Refused(f"#{self.number} is not open")
        # The review check has a gate of its own, so a review that stopped is no red CI.
        found = checks.ci_row(*self.runs(self.item.repo, self.head), self.review_app(self.item.repo, pull))
        older = self.read(f"repos/{self.item.repo}/commits/{self.head}/status")
        states = [older.get("state")] if older.get("total_count") else []
        if found is not None and found.kind == "refused":
            raise Refused(found.text)
        if any(s not in ("success", "pending") for s in states):
            raise Refused("not green: the commit status")
        if found is not None or "pending" in states:
            raise Unjudged(found.text if found is not None else "a check still runs")
        return ""

    # -- the review check ------------------------------------------------------------------

    def review(self) -> str:
        return self._reviewed(self.item.repo)

    def review_docs(self) -> str:
        return self._reviewed(settings_of(self.desk.view)["docs"])

    def _reviewed(self, repo: str) -> str:
        self.more = {"pr": self.number}       # the documents have two of an item
        pull = self.pull(repo)
        if pull.get("state") != "open":
            raise Unjudged(f"#{self.number} is not open")
        app = self.review_app(repo, pull)
        if app is None:
            raise Unjudged("the rules name no review app")
        rows = self._whole(repo, self.head)
        try:
            now, unread = reviewed.newest(rows, app, self.head), None
        except ValueError as exc:
            now, unread = None, str(exc)
        if now is not None and now.verdict.verdict == "pass":
            return ""
        fails = self._fails(repo, app, rows, now)
        if unread is not None:
            raise Unjudged(unread)
        if now is not None:
            raise Refused(now.title if now.verdict.verdict == "error" else f"fail on {' and '.join(now.verdict.on)}")
        if fails:
            last = fails[-1]
            raise Refused(f"fail on {' and '.join(last.verdict.on)} of {last.commit[:12]}, unless its input changed")
        docs, branch = self._docs()
        if used_today(self.api.get, docs, branch, now_text()[:10]) >= self.desk.view.constants()["review_daily_cap"]:
            raise Refused(reviewed.CAP)
        raise Unjudged("no review yet")

    def _docs(self) -> tuple[str, str]:
        """The repository of the documents, and its default branch."""
        docs = settings_of(self.desk.view)["docs"]
        return docs, str(self.read(f"repos/{docs}").get("default_branch"))

    def _whole(self, repo: str, commit: str) -> list[dict]:
        rows, total = self.runs(repo, commit)
        if len(rows) != total:
            raise Unjudged("not every check was listed")
        return rows

    def _fails(self, repo: str, app: int, rows: list[dict], now: reviewed.Said | None) -> list[reviewed.Said]:
        """The fails that still stand on the pull request, each copied to the ledger."""
        commits = [c.get("sha") for c in listed(self.api, f"repos/{repo}/pulls/{self.number}/commits?")]
        if len(commits) >= checks.COMMITS or self.head not in commits:
            raise Unjudged("the commits of the pull request cannot be read whole")
        fails = reviewed.standing({c: rows if c == self.head else self._whole(repo, c) for c in commits}, app, now)
        records, docs = self.desk.view.all_records(), settings_of(self.desk.view)["docs"]
        for said in fails:
            if not reviewed.copied(records, self.item.item, said):
                why = reviewed.reasons(self.api, lambda run, folder: download(docs, run, folder), self.desk.home, docs, repo, said)
                self.desk.append(*(("finding", b) for b in reviewed.bodies(self.item.item, self.item.epoch, said, why)))
        return fails

    # -- what the verifying workflow decided -------------------------------------------------

    def decided(self) -> str:
        return self._decided(self.item.repo)

    def decided_docs(self) -> str:
        return self._decided(settings_of(self.desk.view)["docs"])

    def _decided(self, repo: str) -> str:
        """Why the verifying workflow does not merge this pull request, or does not release the merged item."""
        self.more = {"pr": self.number}
        pull = self.pull(repo)
        released = pull.get("merged") is True and repo == self.item.repo and self.item.state == "merged"
        if pull.get("merged") is True and not released:
            return ""
        docs, branch = self._docs()
        decision = decided.newest(self.api, lambda run, folder: download(docs, run, folder, decided.ARTIFACT), self.desk.home, docs, branch)
        run = f"(the run of {decision.run['started']})"
        if released:
            version, state = decided.of_release(decision, repo) or (None, "the verifying workflow has not read it")
            if (version, state) == (f"v{self.item.minor}", "released"):
                return ""
            raise (Refused if state.startswith("refused") else Unjudged)(f"{version or 'no version'}: {state}")
        found = decided.of_pull(decision, repo, int(str(self.number)), self.head, self.item.state in ("ready", "merged"))
        if found is None:
            raise Unjudged(f"the verifying workflow has not read #{self.number} at this head {run}")
        stops, waits = found
        if stops:
            raise Refused("; ".join(stops))
        # The act job reads GitHub again before it merges, and can stop there.
        raise Unjudged(f"{'; '.join(waits) or 'nothing stops it, and it is not merged yet'} {run}")

    def _merge(self, clone: Path) -> str:
        pull = self.pull()
        commit = pull.get("merge_commit_sha")
        if pull.get("merged") is not True or not isinstance(commit, str) or not _HEAD.match(commit):
            raise Refused(f"#{self.number} is not merged")
        if not self.holds(clone, "refs/vadgr-work/delivered", commit):
            raise Refused(f"the merge of #{self.number} is not on the default branch")
        return commit

    def merged(self) -> str:
        self._merge(self.fetched(self.name, "+HEAD:refs/vadgr-work/delivered"))
        return ""

    def released(self) -> str:
        tag = f"v{self.item.minor}"
        commit = self._merge(self.fetched(self.name, "+HEAD:refs/vadgr-work/delivered"))
        release = self.read(f"repos/{self.item.repo}/releases/tags/{tag}", missing=True)
        if release is None or release.get("draft") is not False or release.get("prerelease") is True:
            raise Refused(f"{tag} is not published")
        try:
            clone = self.fetched(self.name, f"+refs/tags/{tag}:refs/vadgr-work/tag")
        except gitcmd.GitError as exc:
            # Only the remote's own answer is an absence; a time-out says nothing.
            if "couldn't find remote ref" not in str(exc):
                raise Unjudged(f"the tag {tag} cannot be read: {exc}")
            raise Refused(f"there is no tag {tag}")
        if not self.holds(clone, "refs/vadgr-work/tag", commit):
            raise Refused(f"{tag} does not hold the merge of #{self.number}")
        return ""

    def tracker(self) -> str:
        clone = self.fetched(self.desk.config.home_repo.rpartition("/")[2], "+HEAD:refs/vadgr-work/delivered")
        try:
            text = self.git(clone, "show", "refs/vadgr-work/delivered:PROGRESS.md")
        except gitcmd.GitError:
            raise Refused("there is no PROGRESS.md")
        for line in text.partition("\n## Shipped")[2].partition("\n## ")[0].splitlines():
            cells = [part.strip().strip("*") for part in line.strip().strip("|").split("|")]
            if cells[:2] == [f"`{self.name}`", f"`{self.item.minor}`"]:
                return ""
        raise Refused(f"PROGRESS.md has no shipped row of {self.name} {self.item.minor}")

    # -- the owner's approvals, in an A iteration ---------------------------

    def _iteration(self) -> str:
        return f"{self.item.phase}.{self.item.iteration}"

    def _b_iteration(self, patch: dict | None = None) -> str | None:
        """Why his approval is not needed in a B iteration; None in an A iteration. `patch` is the pull
        request of a patch: whatever iteration it patches, it is judged by the one that is open, or that
        was open when it merged, and as A when there is none."""
        record = self.desk.view.control_text(MODE)
        self.found = current(self.desk.home, self.desk.view, self.api, now_text())
        modes = self.found.modes
        if self._iteration() not in modes:
            raise Refused(f"PLANS.md at the tip of the documents has no iteration {self._iteration()}")
        self.judged = self._iteration()
        if patch is not None:
            merged = patch.get("merged_at")
            then = open_iteration(self.found.order, as_of(self.found.facts, merged)) if isinstance(merged, str) else self.found.open
            self.judged = then.name if then is not None else None
        if modes.get(self.judged) != "B":
            return None
        # A pass of a B iteration holds only while the record of his mode that it read stands.
        self.more = {"mode": digest(record)}
        return f"a B iteration: {self.judged} needs no approval of the owner"

    def _approved(self, repo: str, pull: dict, branch: str) -> str:
        if pull.get("state") != "open" and pull.get("merged") is not True:
            raise Refused(f"#{self.number} is closed")
        if pull["head"].get("ref") != branch:
            raise Refused(f"#{self.number} is not on {branch}, its branch of iteration {self._iteration()}")
        merged, record = pull.get("merged_at"), mode_of(self.desk.view.control_text(MODE))
        if pull.get("merged") is True and record.mode == "A" and isinstance(merged, str) and merged < str(record.since) \
                and self.found.schedule.get(self.judged) == "B":
            # His mode A asks his approval of what is not merged yet; this merged before it, in an
            # iteration that the schedule made B.
            return f"#{self.number} merged before his mode A of {record.since}, in a B iteration"
        at = approval(listed(self.api, f"repos/{repo}/pulls/{self.number}/reviews?"), settings_of(self.desk.view)["owner"],
                      self.head)
        if at is None:
            self.more.setdefault("waits", []).append(f"{repo}#{self.number}")
            raise NotApproved(f"the owner has not approved {self.head[:12]} of #{self.number}")
        if pull.get("merged") is True and (not isinstance(merged, str) or at > merged):
            raise Refused(f"#{self.number} merged before the owner approved it")
        return ""

    def owner_design(self) -> str:
        why = self._b_iteration()
        if why is not None:
            return why
        docs = settings_of(self.desk.view)["docs"]
        return self._approved(docs, self.pull(docs), design_branch(self.item.phase, self.item.iteration))

    def owner_merge(self) -> str:
        why = self._b_iteration(self.pull() if patch_named(self.item.item) is not None else None)
        if why is not None:
            return why
        branch, left = item_branch(self.item.phase, self.item.iteration, self.item.item), []
        try:
            why = self._approved(self.item.repo, self.pull(), branch)
        except NotApproved as exc:
            left.append(str(exc))
        left += self._evidence(branch)
        if left:
            raise Refused("; ".join(left))
        return why

    def _evidence(self, branch: str) -> list[str]:
        """The open evidence of the item that the owner has not approved. He sees both requests at once."""
        rules, left = settings_of(self.desk.view), []
        docs = rules["docs"]
        try:
            pulls = [(p["number"], p["head"]["sha"], p["head"]["ref"]) for p in listed(self.api, f"repos/{docs}/pulls?state=open&")]
        except (KeyError, TypeError):
            raise Unjudged(f"the open pull requests of {docs} cannot be read") from None
        for number, sha, ref in pulls:
            if ref == branch and approval(listed(self.api, f"repos/{docs}/pulls/{number}/reviews?"), rules["owner"], sha) is None:
                self.more.setdefault("waits", []).append(f"{docs}#{number}")
                left.append(f"the owner has not approved {sha[:12]} of #{number} in {docs}")
        return left

    def clean(self) -> str:
        left = [w.key for w in Registry(self.desk.home).read() if w.item == self.item.item]
        branches = set()
        for r in self.desk.view.all_records():
            claim = r.body.get("claim") if isinstance(r.body, dict) else None
            if r.kind != "intent" or r.opaque or not isinstance(claim, dict) or claim.get("item") != self.item.item \
                    or r.body.get("kind") != "push-branch":
                continue
            fields = r.body.get("fields")
            if not isinstance(fields, dict) or not all(isinstance(fields.get(k), str) for k in ("repo", "branch")):
                raise Unjudged("a push of this item cannot be read")
            branches.add((fields["repo"], fields["branch"]))
        # The design branch is the iteration's: every item pushes it, and its patches build on it later.
        branches = {(repo, branch) for repo, branch in branches if branch != design_branch(self.item.phase, self.item.iteration)}
        for repo, branch in sorted(branches):
            if self.read(f"repos/{fork_of(self.desk, repo)}/git/ref/heads/{branch}", missing=True) is not None:
                left.append(f"{repo} {branch}")
        if left:
            raise Refused("left: " + ", ".join(left))
        return ""


GATES: dict[str, Callable[[Delivery], str]] = {
    "ci": Delivery.ci, "merged-upstream": Delivery.merged, "released-upstream": Delivery.released, "tracker": Delivery.tracker,
    "clean-trees": Delivery.clean, "owner-design": Delivery.owner_design, "owner-merge": Delivery.owner_merge,
    "review": Delivery.review, "review-docs": Delivery.review_docs, "decided": Delivery.decided,
    "decided-docs": Delivery.decided_docs}

# Once a tick while they wait.
ASKED_AGAIN = (*reviewed.GATES, "owner-design", "owner-merge", "decided", "decided-docs")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gates/delivery.py")
    parser.add_argument("gate", choices=sorted(GATES))
    parser.add_argument("--home", type=Path, default=H.default_home())
    for name in ("item", "head", "nonce", "token"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--pr")
    args = parser.parse_args(argv)
    host, code = H.opened(args.home)
    if host is None:
        return code
    try:
        desk = Desk(args.home, host, args.nonce, args.token)
        desk.refresh()
        item = current_item(desk.view.all_records(), args.item)
        if item is None or not _HEAD.match(args.head):
            raise Unjudged("give a planned item, and the whole commit")
        desk.mine(item.item, item.epoch)
        one = Delivery(desk, item, args.head, args.pr)
        got = desk.judged(item.item, item.epoch, args.gate, args.head, lambda: GATES[args.gate](one), lambda: one.more,
                          now_text()[:10] if args.gate in ASKED_AGAIN else "")
    except (Unjudged, Unreadable, ValueError, gitcmd.GitError, OSError) as exc:
        got = {"result": "error", "why": str(exc)}
    print(json.dumps(got))
    return 0 if got["result"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
