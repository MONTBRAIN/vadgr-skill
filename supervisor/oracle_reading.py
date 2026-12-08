"""What a host does to read the oracle: it fetches each product's upstream into private refs, asks
git in the clones under the home and GitHub through its api, reads the plan and the patch log at the
documents' tip, and reads the one signal that lives on the ledger, the regression. The rules
themselves are the oracle's, over the answers this file gives."""

from __future__ import annotations

import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

from gates.desk import Unjudged
from gates.items import Item, current
from gates.mode import plan_at_tip
from ledger import gitcmd
from ledger.lease import NotHolder, newest
from ledger.records import Record
from oracle import signals as S
from oracle import answers as A
from oracle.brake import Brake, brake
from oracle.read import PATCH_LOG, Inputs, Reading, compute
from oracle.signals import Repo, Signal, number

_TIMEOUT_S = 600
_DOCS_REF = "refs/vadgr-work/plans"


class HostAnswers:
    """Git in each product's clone under the home, and GitHub through `api`. It holds, for its own
    life, each answer the oracle says never changes; one is built for the process."""

    def __init__(self, home: Path, api):
        self.home, self.api = Path(home), api
        self.repos: dict[str, Repo] = {}       # name -> Repo, which an answer is held for
        self._held: dict[str, Any] = {}

    def clone(self, name: str) -> Path:
        return self.home / "repos" / name

    def git(self, repo: str, *args: str) -> A.Run:
        try:
            out = gitcmd.run(self.clone(repo), *args, timeout=_TIMEOUT_S, check=False)
        except (gitcmd.GitError, OSError) as exc:      # no exit code: no answer
            raise ValueError(f"git {' '.join(args)} in {repo}: {exc}") from exc
        return A.Run(out.returncode, out.stdout, out.stderr)

    def get(self, path: str) -> Any:
        if path in self._held:
            return self._held[path]
        answer = self.api.get(path)
        repo = next((r for r in self.repos.values() if path.startswith(f"repos/{r.full}/")), None)
        if repo is not None and S.kept(repo, path, answer):
            self._held[path] = answer
        return answer


def _remote(clone: Path) -> str:
    return "upstream" if "upstream" in gitcmd.run(clone, "remote", timeout=_TIMEOUT_S).stdout.split() else "origin"


def fetched(home: Path, answers: HostAnswers, full: str) -> Repo:
    """The upstream's default branch and tags, into refs of their own, so no fork's tag is read; the
    product is known to the answers from then on."""
    name = full.rpartition("/")[2]
    clone = Path(home) / "repos" / name
    head, tags = f"refs/vadgr-work/oracle/{name}/head", f"refs/vadgr-work/oracle/{name}/tags/"
    about = A.body(answers, f"repos/{full}")
    base = about.get("default_branch") if isinstance(about, dict) else None
    if not isinstance(base, str) or not base:
        raise ValueError(f"the default branch of {full} cannot be read")
    try:
        gitcmd.run(clone, "fetch", "-q", "--prune", "--no-tags", "--refmap=", _remote(clone), f"+refs/heads/{base}:{head}",
                   f"+refs/tags/*:{tags}*", timeout=_TIMEOUT_S)
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"{full} cannot be fetched: {exc}") from exc
    repo = Repo(name, full, head, tags, base)
    answers.repos[name] = repo
    return repo


def _patch_log(home: Path, docs: str) -> str:
    clone = Path(home) / "repos" / docs.rpartition("/")[2]
    try:
        return gitcmd.run(clone, "show", f"{_DOCS_REF}:{PATCH_LOG}", timeout=_TIMEOUT_S).stdout
    except (gitcmd.GitError, OSError) as exc:
        raise ValueError(f"{PATCH_LOG} cannot be read: {exc}") from exc


def read(home: Path, settings: dict, answers: HostAnswers, records: list[Record] | None, now: str,
         first_seen: dict[tuple[str, str], str] | None = None) -> Reading:
    """One reading on this host. `records=None` leaves out the regression, as the verifying job
    does. `first_seen` gives the time an untimed tag was first seen, which it counts at; one not in
    it counts at `now`."""
    try:
        plan = plan_at_tip(home, settings["docs"])
    except Unjudged as exc:
        raise ValueError(str(exc)) from exc
    log = _patch_log(home, settings["docs"])
    products = []
    for full in settings["products"]:
        products.append(fetched(home, answers, full))
    extra: list[Signal] = []
    if records is not None:
        releases: dict[tuple[str, str], str] = {}
        for full in settings["products"]:
            for r in records:
                item = current(records, r.body.get("item")) if r.kind == "item" and not r.opaque else None
                if item is not None and item.repo == full and item.state == "released" and (full, item.minor) not in releases:
                    release = A.body(answers, f"repos/{full}/releases/tags/v{item.minor}", missing=True)
                    if isinstance(release, dict) and isinstance(release.get("published_at"), str):
                        releases[(full, item.minor)] = release["published_at"]
        extra = regressions(records, releases)
    return compute(answers, Inputs(tuple(products), plan, log, now, first_seen), extra)


def regressions(records: list[Record], releases: dict[tuple[str, str], str]) -> list[Signal]:
    """A cell that passed in an earlier released version and fails in a later one."""
    released: dict[str, Item] = {}
    for r in records:
        if r.kind == "item" and not r.opaque and isinstance(r.body.get("item"), str):
            item = current(records, r.body["item"])
            if item is not None and item.state == "released" and number(item.minor) is not None:
                released[item.item] = item
    results: dict[str, dict[tuple[str, str], tuple[str, str]]] = {}
    for name in released:
        # The oldest first by when each was written, as verify/cells.py reads them: records of
        # several hosts come in no order of time.
        rows = [r for r in records if r.kind == "cell" and not r.opaque and r.body.get("item") == name
                and isinstance(r.body.get("cells"), dict) and isinstance(r.body.get("definitions"), dict)]
        cells = [r.body for r in sorted(rows, key=lambda r: r.at or "")]
        if not cells:
            continue
        tree = cells[-1].get("qualified")
        mine: dict[tuple[str, str], tuple[str, str]] = {}
        for body in cells:
            if body.get("qualified") != tree:
                continue
            for cell, row in body["cells"].items():
                if isinstance(row, dict):
                    mine[(str(body.get("platform")), cell)] = (str(row.get("result")), str(body["definitions"].get(cell)))
        results[name] = mine
    found = []
    by_repo: dict[str, list[Item]] = {}
    for item in released.values():
        by_repo.setdefault(item.repo, []).append(item)
    for full, items in by_repo.items():
        items.sort(key=lambda i: number(i.minor))
        for n, later in enumerate(items):
            at = releases.get((full, later.minor))
            if at is None or at < S.START:          # read now: a driver may move it
                continue
            for (platform, cell), (result, definition) in sorted(results.get(later.item, {}).items()):
                if result != "fail":
                    continue
                if any(results.get(earlier.item, {}).get((platform, cell)) == ("pass", definition) for earlier in items[:n]):
                    found.append(Signal("regression", full.rpartition("/")[2], later.minor, at, frozenset({later.head}), 1,
                                        f"regression:{later.item}:{platform}:{cell}"))
    return found


# -- the conductor's chore ----------------------------------------------------------------------

INTERVAL_S = 3600


def _body(b: Brake) -> dict:
    return {"state": b.state, "tripped_at": b.tripped_at, "lifts_after": b.lifts_after, "minors": list(b.minors)}


RETRY_S = 300


class Oracle:
    """The conductor's chore: a reading each interval while it holds the lease, run away from the
    supervisor's cycle, then each defect and each change of the brake recorded, and what is new
    reported."""

    def __init__(self, *, record: Callable[[str, dict], None], records: Callable[[], list],
                 reading: Callable[[dict], Any], constants: Callable[[], dict], holds: Callable[[], bool],
                 raise_it: Callable[[str, str], None], monotonic: Callable[[], float], now: Callable[[], str],
                 interval_s: float = INTERVAL_S, run: Callable[[Callable[[], Any]], Future] | None = None):
        self._record, self._records, self._reading, self._constants = record, records, reading, constants
        self._holds, self._raise, self._monotonic, self._now, self.interval_s = holds, raise_it, monotonic, now, interval_s
        self._run = run or self._background
        self._flight: Future | None = None
        self._started = 0.0
        self._due: float | None = None
        self._unreadable, self._failures = False, 0
        self._untimed: set = set()
        self._first_seen: dict[tuple[str, str], str] = {}
        self._pending: list[tuple[str, str]] = []

    @staticmethod
    def _background(work: Callable[[], Any]) -> Future:
        """A daemon thread, so a stop or a handover never waits for a reading; a git command it
        leaves running writes only the oracle's own refs, and the next reading reads again."""
        done: Future = Future()

        def go() -> None:
            try:
                done.set_result(work())
            except BaseException as exc:      # the step reports it
                done.set_exception(exc)

        threading.Thread(target=go, name="oracle-reading", daemon=True).start()
        return done

    def step(self) -> str | None:
        """Why the reading failed, on the step that found it; None on every other."""
        if not self._holds():
            if self._flight is not None and self._flight.done():
                self._flight, self._due = None, None     # read for a holder that is gone
            return None
        if self._flight is None:
            now = self._monotonic()
            if self._due is not None and now < self._due:
                return None
            self._seed()
            first_seen = dict(self._first_seen)
            self._started, self._flight = now, self._run(lambda: self._reading(first_seen))
        if not self._flight.done():
            return None
        done, self._flight = self._flight, None
        if not self._holds():
            self._due = None             # read for a holder that is gone: read again when held
            return None
        why = self._step(done)
        self._due = self._started + (RETRY_S if why is not None else self.interval_s)
        return why

    def _report(self, condition: str, why: str) -> None:
        try:
            self._raise(condition, why)
        except Exception:            # an issue that cannot be made now is made at the next step
            self._pending.append((condition, why))

    def _seed(self) -> None:
        """An untimed tag keeps the time its lone defect record has, across a restart."""
        try:
            rows = self._records()
        except Exception:                # the step that applies the reading reads them again
            return
        for r in rows:
            body = r.body if r.kind == "defect" and not r.opaque else {}
            key = body.get("key")
            if isinstance(key, str) and key.startswith("patch:") and body.get("kinds") == ["patch"] and isinstance(body.get("at"), str):
                name = (str(body.get("repo")), key[len("patch:"):])
                self._first_seen[name] = min(self._first_seen.get(name, body["at"]), body["at"])

    def _failed(self, exc: BaseException) -> str:
        why = f"the oracle cannot read: {str(exc) or type(exc).__name__}"
        self._failures += 1
        # One failed call among some seventy reads again in five minutes; two in a row are told.
        if self._failures >= 2 and not self._unreadable:
            self._unreadable = True
            self._report("oracle-unreadable", why)
        return why

    def _step(self, done: Future) -> str | None:
        pending, self._pending = self._pending, []
        for condition, why in pending:
            self._report(condition, why)
        try:
            reading = done.result()
        except Exception as exc:         # whatever stopped it, the reading says nothing
            return self._failed(exc)
        try:
            self._apply(reading)
        except NotHolder:
            return None                  # the role is gone, and so is the right to record
        except Exception as exc:
            return self._failed(exc)
        self._unreadable, self._failures = False, 0
        return None

    def _apply(self, reading) -> None:
        # An untimed tag counts from the first reading of this process that saw it.
        self._first_seen = {key: self._first_seen.get(key, reading.now) for key in reading.untimed}
        records = self._records()
        recorded: dict[str, dict] = {}
        for r in records:
            if r.kind == "defect" and not r.opaque and isinstance(r.body.get("key"), str):
                recorded[r.body["key"]] = r.body
        for d in reading.defects:
            body = {"key": d.key, "repo": d.repo, "minors": list(d.minors), "at": d.at, "weight": d.weight,
                    "kinds": list(d.kinds), "sources": list(d.sources)}
            old = recorded.get(d.key)
            if old is None or [old.get(k) for k in ("weight", "minors", "at", "kinds")] != [body[k] for k in ("weight", "minors", "at", "kinds")]:
                self._record("defect", body)
                if old is None:
                    self._report(f"defect {d.key}", f"{d.repo} {', '.join(d.minors) or '-'}: {', '.join(d.kinds)} at {d.at}, weight {d.weight}")
        for repo, tag in reading.untimed:
            if (repo, tag) not in self._untimed:
                self._untimed.add((repo, tag))
                self._report(f"untimed-tag {repo} {tag}", f"{repo} {tag} has no release and no push run, so it counts from when it was first seen")
        values = self._constants()
        b = brake(list(reading.defects), self._now(), values["oracle_events_freeze"], values["evidence_soak_attended_s"])
        old_brake = newest(records)
        mine = (b.state, b.tripped_at, b.lifts_after, b.minors)
        if old_brake is None or mine != (old_brake.state, old_brake.tripped_at, old_brake.lifts_after, old_brake.minors):
            self._record("brake", _body(b))
            if b.state == "on" and (old_brake is None or old_brake.state != "on"):
                self._report("brake", f"tripped at {b.tripped_at}, lifts after {b.lifts_after}, minors {', '.join(b.minors)}")
