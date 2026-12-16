"""The rules over one considered pull request, from values alone: what GitHub answered, the records
and the trees, all read before. Each gate gives no finding or one, and every gate runs, so a pull
request's findings say all that stops it at once. No token and no request: a value that cannot be
read is an `unread` finding of its gate."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from oracle.plans import Iteration, next_patch, patch_named, patched
from oracle.read import PATCH_LOG
from oracle.signals import logged_of
from verify import cells
from verify.closure import File, bytes_of
from verify.control import Mode
from verify.mode import Facts, approval as _approval
from verify.parts import parse
from verify.pulls import Pull, folder
from verify.records import current
from verify.verdict import read

# The conclusions of a check run that are green. Allowing one more loses an identifier of the gate
# check, so the owner merges that change.
GREEN = ("success", "skipped", "neutral")
KINDS = ("wait", "refused", "lost", "owner", "unread", "held")
REVIEW = "review"
EVIDENCE = "e2e_evidence/"
# GitHub lists at most 250 commits of a pull request; a list that long may be cut.
COMMITS = 250


@dataclass(frozen=True)
class Finding:
    gate: str
    kind: str        # one of KINDS
    text: str

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"{self.kind}: no kind of finding")


def _app(row: dict) -> int | None:
    app = row.get("app")
    return app.get("id") if isinstance(app, dict) and type(app.get("id")) is int else None


# -- every kind -----------------------------------------------------------------------------

def branch(role: str, kind: tuple) -> Finding | None:
    """A product's pull request must be on a branch of an iteration; anything may be other in the
    documents and in the skill."""
    if role == "product" and kind[0] == "other":
        return Finding("branch", "refused", "names no iteration branch")
    return None


def tip_held(commits: list, head: str, tip: str) -> Finding | None:
    """The tip of the base is the head, or a parent of a commit of the pull request."""
    if not isinstance(commits, list) or not all(
            isinstance(c, dict) and type(c.get("sha")) is str and isinstance(c.get("parents"), list)
            and all(isinstance(p, dict) and type(p.get("sha")) is str for p in c["parents"]) for c in commits):
        return Finding("tip", "unread", "the commits cannot be read")
    if len(commits) >= COMMITS:
        return Finding("tip", "unread", f"{COMMITS} commits or more, and GitHub lists no more")
    if head not in {c["sha"] for c in commits}:
        return Finding("tip", "unread", "the commits do not hold the head")
    if tip == head or any(p["sha"] == tip for c in commits for p in c["parents"]):
        return None
    return Finding("tip", "refused", "behind the tip")


def ci_row(runs: list, total: object, review_app: int | None) -> Finding | None:
    """Every check run of the head but the review app's review check is completed and green, and
    one succeeded."""
    if type(total) is not int or not isinstance(runs, list) or not all(
            isinstance(r, dict) and type(r.get("name")) is str and type(r.get("status")) is str
            and (r.get("app") is None or _app(r) is not None) for r in runs):
        return Finding("ci", "unread", "the check runs cannot be read")
    if len(runs) != total:
        return Finding("ci", "unread", "not every check run was listed")
    kept = [r for r in runs if not (r["name"] == REVIEW and review_app is not None and _app(r) == review_app)]
    if not kept:
        return Finding("ci", "wait", "no check has run")
    bad = sorted(r["name"] for r in kept if r["status"] == "completed" and r.get("conclusion") not in GREEN)
    if bad:
        return Finding("ci", "refused", "not green: " + ", ".join(bad))
    if any(r["status"] != "completed" for r in kept):
        return Finding("ci", "wait", "a check still runs")
    if not any(r.get("conclusion") == "success" for r in kept):
        return Finding("ci", "refused", "no check succeeded")
    return None


def review_app(required: list) -> int | None:
    """The app of the one required status check named review; None when there is none, when it
    names no app, or when two rules name it differently."""
    apps = {app for context, app in required if context == REVIEW}
    return next(iter(apps)) if len(apps) == 1 and None not in apps else None


def reviews(runs: list, app: int, head: str) -> list:
    """The review checks of that app on that head."""
    return [r for r in runs if isinstance(r, dict) and r.get("name") == REVIEW and _app(r) == app and r.get("head_sha") == head]


def _newest(mine: list) -> dict:
    return max(mine, key=lambda r: (r["completed_at"], r["id"]))


def review_check(runs: list, app: int | None, head: str) -> int | None:
    """The id of the review check `review` judges: the app's newest on the head, by completion time
    and then id. None when there is no app, no such check, or one still runs or cannot be read."""
    mine = reviews(runs, app, head) if app is not None else []
    if not mine or not all(r.get("status") == "completed" and type(r.get("completed_at")) is str
                           and type(r.get("id")) is int for r in mine):
        return None
    return _newest(mine)["id"]


def review(runs: list, app: int | None, head: str, diff: str, evidence: str) -> Finding | None:
    """The review app's newest review check on this head passed over this diff and this evidence."""
    if app is None:
        return Finding("review", "owner", "the rules name no review app")
    mine = reviews(runs, app, head)
    if not mine:
        return Finding("review", "wait", "no review check on this head")
    if any(r.get("status") != "completed" for r in mine):
        return Finding("review", "wait", "the review check still runs")
    if not all(type(r.get("completed_at")) is str and type(r.get("id")) is int for r in mine):
        return Finding("review", "unread", "the review checks cannot be read")
    newest = _newest(mine)
    output = newest.get("output")
    try:
        v = read(output.get("summary") if isinstance(output, dict) else None)
    except ValueError as e:
        return Finding("review", "unread", f"the review summary does not read: {e}")
    if (newest.get("conclusion") == "success") != (v.verdict == "pass"):
        return Finding("review", "unread", "the review check's conclusion is unlike its verdict")
    if v.verdict == "error":
        return Finding("review", "wait", "the review ended in an error")
    if v.verdict == "fail":
        return Finding("review", "refused", "the review failed")
    if v.diff != diff:
        return Finding("review", "wait", "the review is of another diff")
    if v.evidence != evidence:
        return Finding("review", "wait", "the review is of other evidence")
    return None


def approval(reviews: list, owner: str, head: str) -> Finding | None:
    """In an A iteration: the owner's latest deciding review approves this head."""
    if _approval(reviews, owner, head) is None:
        return Finding("approval", "wait", f"the owner has not approved {head[:12]}")
    return None


def mode(kind: tuple, modes: dict | None, open_name: str | None) -> str:
    """The mode a pull request is judged in: a design or an item takes its iteration's, any other
    the open iteration's. A when the modes cannot be read, or the iteration has none."""
    if modes is None:
        return "A"
    name = f"{kind[1]}.{kind[2]}" if kind[0] in ("design", "item") else open_name
    return modes.get(name, "A") if name is not None else "A"


# -- the iteration --------------------------------------------------------------------------

def _patch(pull: Pull, name: str, item: str, order: list[Iteration], tags: list, waiting: list[int]) -> Finding | None:
    """A patch is the next one of its own repository, which the plan does not name, on the branch of
    the iteration that it patches, and it carries no merge that is not released."""
    repo, (named, version) = pull.repo.rpartition("/")[2], patch_named(item)
    due = next_patch(tags)
    if named != repo:
        return Finding("iteration", "refused", f"the patch is of {named}")
    if version != due:
        return Finding("iteration", "refused", f"the next patch of {repo} is {due}" if due else f"{repo} has no release")
    if any(version in it.versions.get(repo, ()) for it in order):
        return Finding("iteration", "refused", f"the plan names {version} of {repo}")
    of = patched(order, repo, version)
    if of is None or of[0].name != name:
        return Finding("iteration", "refused", f"{version} of {repo} patches {'no iteration' if of is None else of[0].name}, not {name}")
    if waiting:
        return Finding("iteration", "wait", f"{', '.join(f'#{n}' for n in waiting)} merged and not released")
    return None


def iteration(pull: Pull, kind: tuple, order: list[Iteration], tags: list, open_name: str | None,
              waiting: list[int], unknown: str = "") -> Finding | None:
    """An item is of the open iteration, a patch by the rules above, and a design of a row of the
    plan. waiting are the merges of the repository that its highest release does not hold."""
    what, phase, number, item, _ = kind
    name = f"{phase}.{number}"
    if unknown and what in ("item", "patch", "design"):
        return Finding("iteration", "unread", unknown)       # the plan or the facts were not read
    if what == "item":
        if item == "design":
            return Finding("iteration", "refused", "an item named design: a design pull request is in the documents only")
        if name != open_name:
            return Finding("iteration", "refused", f"iteration {name} is not the open iteration")
    elif what == "patch":
        return _patch(pull, name, item, order, tags, waiting)
    elif what == "design" and not any(it.name == name for it in order):
        return Finding("iteration", "refused", f"the plan has no iteration {name}")
    return None


def design_held(it: Iteration, facts: Facts, record: Mode, schedule: dict[str, str]) -> Finding | None:
    """In an A iteration, each merged design of the iteration that needed his approval at its merge
    merged after he approved it. One merged before his mode A, in an iteration the schedule made B,
    did not need it."""
    for p in facts.pulls:
        if not p.design or (p.phase, p.iteration) != (it.phase, it.number) or p.merged is None:
            continue
        if schedule.get(it.name) == "B" and record.mode == "A" and record.since is not None and p.merged < record.since:
            continue
        if p.approved is None or p.approved > p.merged:
            return Finding("design", "owner", f"design #{p.number} of {it.name} merged before the owner approved it")
    return None


# -- the item -------------------------------------------------------------------------------

def _text(said: object) -> str | None:
    return said if type(said) is str else None


def _evidence_qualified(records: list, name: str, head: str) -> str | Finding:
    """The qualified hash the item's cell and gate records name on the item record's head: an evidence
    pull request's own head is a documents commit, so no tree of it gives the hash. A commit that leaves
    the hash as it was has no cell of its own, and its evidence gate names it. None or two is a guess."""
    named = set()
    for r in records:
        if r.kind == "gate" and not r.opaque and r.body.get("item") == name and r.body.get("head") == head and "qualified" in r.body:
            named.add(_text(r.body["qualified"]))
        if r.kind != "cell":
            continue
        if r.opaque or type(r.body.get("item")) is not str:
            return Finding("evidence", "unread", "a cell record cannot be read")
        if r.body["item"] == name and r.body.get("head") == head:
            named.add(_text(r.body.get("qualified")))
    if len(named) != 1 or None in named:
        return Finding("evidence", "unread", f"the records name {len(named)} qualified hashes on the item's head, not one")
    return named.pop()


def unlogged(files: dict[str, File], repo: str, version: str) -> str:
    """Why the patch log of these documents does not say what found that patch; "" when it does."""
    text = bytes_of(files, PATCH_LOG).decode("utf-8", "replace") if PATCH_LOG in files else ""
    return "" if logged_of(text, repo).get(version) else f"{PATCH_LOG} has no row of {repo} {version}"


def item_gates(pull: Pull, kind: tuple, records: list, files: dict[str, File], rows: list[str], hosts: dict,
               committed: dict[str, File], products: tuple | list) -> list[Finding]:
    """The gates of the item an item, patch or evidence pull request names. files is the head's
    manifest and committed the manifest of the evidence commit. For an item or a patch, rows are the
    head's `git ls-tree -r -z` rows and give the qualified hash. For an evidence pull request rows are
    not read: its head is a documents commit, and the hash is the one the item's records name on
    the item record's head. products are the product repositories, one of which an evidence pull
    request's item must be of."""
    what, phase, number, name, _ = kind
    if what not in ("item", "patch", "evidence"):
        return []
    try:
        rec = current(records, name)
    except ValueError:
        return [Finding("item", "unread", f"the record of item {name} cannot be read")]
    if rec is None:
        return [Finding("item", "wait", f"no record of item {name}")]
    if (rec.repo == pull.repo) != (what != "evidence") or (what == "evidence" and rec.repo not in products):
        return [Finding("item", "refused", f"the item is of {rec.repo}")]
    if (rec.phase, rec.iteration) != (phase, number):
        return [Finding("item", "refused", f"the item is of iteration {rec.phase}.{rec.iteration}")]
    patch = patch_named(name)
    if patch is not None and rec.minor != patch[1]:
        return [Finding("item", "refused", f"the item is of version {rec.minor}")]
    if what != "evidence" and rec.state != "ready":
        return [Finding("item", "wait", f"the item is {rec.state}")]
    if what != "evidence" and rec.head != pull.head:
        return [Finding("item", "wait", "the item is ready on another head")]
    found = []
    if what == "evidence":
        qualified = _evidence_qualified(records, name, rec.head)
        if isinstance(qualified, Finding):
            return [qualified]
    else:
        qualified = cells.qualified(rows)
        path = f"E2E/{rec.minor}/e2e.md"
        book = None
        if path not in files:
            found.append(Finding("cells", "refused", f"no runbook at {path}"))
        else:
            data = bytes_of(files, path)          # NotFetched when the fetch job did not read it
            try:
                book = parse(data.decode("utf-8"))
            except ValueError as e:
                found.append(Finding("cells", "refused", f"the runbook at {path} does not read: {e}"))
                book = None
        if book is not None:
            why = cells.every(book, records, name, qualified)
            if why:
                found.append(Finding("cells", "wait", why))
            why = cells.closing(book, records, name, qualified, hosts)
            if why:
                found.append(Finding("closing", "wait", why))
    top = folder(rec)
    mine = {path: f for path, f in committed.items() if path.startswith(top)}
    why = cells.evidence(records, name, qualified, {f.blob for f in mine.values()})
    if not why and getattr(mine.get(f"{top}.gitattributes"), "blob", None) != cells.blob(cells.ATTRIBUTES):
        why = cells.CONVERTED                # the rule saw its id; here it must be at the top of the folder
    if not why and patch is not None:
        why = unlogged(committed, *patch)
    if why:
        found.append(Finding("evidence", "wait", why))
    return found


# -- the product of an evidence pull request ------------------------------------------------

def _same_branch(row: object, ref: str, machine: str) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get("head"), dict) or not isinstance(row.get("user"), dict):
        raise ValueError("a pull request of the product cannot be read")
    login = row["user"].get("login")
    return row["head"].get("ref") == ref and type(login) is str and login.casefold() == machine.casefold()


def product(pull: Pull, kind: tuple, records: list, products: tuple | list, machine: str, open_pulls: list[Pull],
            rows: dict[str, list]) -> Finding | None:
    """An evidence pull request's product pull request, on the same branch in the item's product
    repository: considered and open, or merged exactly once. open_pulls are the considered product
    pull requests and rows each product's list of every pull request. With no item record, every
    product is searched. A row that cannot be read raises ValueError."""
    if kind[0] != "evidence":
        return None
    try:
        rec = current(records, kind[3])
    except ValueError:
        return Finding("product", "unread", f"the record of item {kind[3]} cannot be read")
    if rec is not None and rec.repo not in products:
        return Finding("product", "refused", f"the item is of {rec.repo}, which is no product repository")
    repos = [rec.repo] if rec is not None else list(products)
    if any(p.repo in repos and p.ref == pull.ref for p in open_pulls):
        return None
    mine = [row for full in repos for row in rows.get(full, []) if _same_branch(row, pull.ref, machine)]
    merged = [row for row in mine if type(row.get("merged_at")) is str]
    if len(merged) > 1:
        return Finding("product", "unread", f"{len(merged)} merged product pull requests on the branch")
    if merged:
        if rec is not None and merged[0]["head"].get("sha") != rec.head:
            return Finding("product", "unread", "the merged product head is not the item record's head")
        return None
    if any(row.get("state") == "closed" for row in mine):
        return Finding("product", "refused", "its product pull request was closed without a merge")
    return Finding("product", "wait", "no product pull request on its branch yet")


# -- the digests ----------------------------------------------------------------------------

def _digest(rows: list) -> str:
    rows = sorted(rows, key=lambda r: r[0].encode("utf-8", "surrogateescape"))
    text = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def diff_digest(base: dict[str, File], head: dict[str, File]) -> str:
    """The sha256 of each [path, mode, blob] that differs between the two trees, a removed path as
    [path, null, null], with the evidence folders left out."""
    rows = []
    for path in set(base) | set(head):
        if path.startswith(EVIDENCE) or base.get(path) == head.get(path):
            continue
        got = head.get(path)
        rows.append([path, None, None] if got is None else [path, got.mode, got.blob])
    return _digest(rows)


def evidence_digest(files: dict[str, File], top: str) -> str:
    """The sha256 of each [path, mode, blob] under the evidence folder."""
    return _digest([[path, f.mode, f.blob] for path, f in files.items() if path.startswith(top)])
