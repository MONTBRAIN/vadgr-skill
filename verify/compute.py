"""The compute job of the verifying workflow: it holds no token and makes no request. Its only input
is the fetch job's record; from it alone it builds what the gates of every considered pull request
take, runs them all, chooses the merges, and writes one decision file.

    python -B -m verify.compute --store DIR --record SHA --out FILE
                                prints decision=<sha256>; exit 1 and no file when the run cannot be decided

A failure every pull request shares, of the record, the owner's files or the ledger, ends the run.
A failure of one pull request is an `unread` finding of that one, and the others are decided. The
merge reads neither the brake nor the freeze: those stop releases. Compute still reads both, so the
release path reads them from the same decision. Every time is the run's start, so one record gives
the same bytes each time."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from oracle.answers import PAGE, PAGES, body, listed
from oracle.brake import Brake, brake
from oracle.plans import RULING, iterations
from oracle.read import PATCH_LOG, Inputs, compute as oracle_compute
from oracle.signals import Repo
from verify import checks
from verify.checks import Finding
from verify.closure import bytes_of
from verify.compare import compare, lines
from verify.control import CEILING, LEVELS, MODE, Mode, ceiling_of, mode_of, settings, validate_constants, validate_hosts
from verify.decision import Decision, dump
from verify.facts import Facts
from verify.mode import modes as mode_table, open_iteration, read_facts
from verify.pulls import Pull, considered, evidence_commit, folder, kind
from verify.record import Record, read
from verify.records import current, is_host_id, newest, parse_lines
from verify.replay import Replay, listing, manifest, rows

CONSTANTS, HOSTS, SETTINGS = "constants.json", "hosts.json", "authority/settings.json"
CONTROL, LEDGER = "control", "ledger"
HALT = "HALT"
MERGE_LEVEL = "L3"
TAKEN = "this run's merge into the documents is taken"


class _Get:
    """The record as answers to GETs by exact path, for the list helpers."""

    def __init__(self, record: Record):
        self.record = record

    def get(self, path: str):
        return self.record.answer(path)


def _ok(record: Record, path: str):
    answer = record.answer(path)
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    return answer.body


def _ref(record: Record, full: str, branch: str) -> str:
    obj = _ok(record, f"repos/{full}/git/ref/heads/{branch}").get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit" or type(obj.get("sha")) is not str:
        raise ValueError(f"the branch {branch} of {full} names no commit")
    return obj["sha"]


def _json(files: dict, path: str):
    try:
        return json.loads(bytes_of(files, path).decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError(f"{path} of the control branch is not JSON") from None


def _owner_text(files: dict, path: str) -> str | None:
    """An owner's record as text; None when absent, and text no reader accepts when not UTF-8."""
    if path not in files:
        return None
    try:
        return bytes_of(files, path).decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _byte_order(path: str) -> bytes:
    return path.encode("utf-8", "surrogateescape")


@dataclass
class Run:
    """What the record gives once, for every pull request of the run."""
    record: Record
    control: str
    constants: dict
    settings: dict
    hosts: dict
    halt: bool
    ceiling: object                  # verify.control.Ceiling
    mode: Mode
    records: list
    names: dict                      # owner/name -> the repository's key in the constants
    branches: dict                   # owner/name -> its default branch
    tips: dict                       # owner/name -> its default branch's tip
    pulls: list                      # (role, Pull) in the order the record lists them
    plan: str | None = None
    patch_log: str | None = None
    products: list = field(default_factory=list)        # each product's Repo
    replay: Replay | None = None
    trees: dict = field(default_factory=dict)           # (owner/name, commit) -> manifest

    @property
    def docs(self) -> str:
        return self.record.run["repository"]

    def files(self, full: str, commit: str) -> dict:
        if (full, commit) not in self.trees:
            self.trees[(full, commit)] = manifest(self.record, full, commit)
        return self.trees[(full, commit)]


def _halted(record: Record, docs: str, control: str) -> bool:
    """HALT is any entry of that name at the top of the control tree, file or folder alike, the way
    the host's own ls-tree sees it."""
    tree = _ok(record, f"repos/{docs}/git/commits/{control}").get("tree")
    if not isinstance(tree, dict):
        raise ValueError("the control commit names no tree")
    path = f"repos/{docs}/git/trees/{tree.get('sha')}?recursive=1"
    return any(entry[0] == HALT for entry in listing(_ok(record, path), "the control tree"))


def _ledger(record: Record, docs: str) -> list:
    """Every host's records, its files in the order of the bytes of their paths, which is git's
    tree order: a host id that another one starts with comes after it."""
    files = manifest(record, docs, _ref(record, docs, LEDGER))
    found = []
    for path in sorted(files, key=_byte_order):
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == "hosts" and is_host_id(parts[1]) and parts[2] == "records.jsonl":
            found += parse_lines(bytes_of(files, path).decode("utf-8"))
    return found


def read_run(record: Record) -> Run:
    """What the record gives once; ValueError when the run cannot be decided at all."""
    try:
        return _read_run(record)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"the record cannot be read: {type(exc).__name__}: {exc}") from None


def _read_run(record: Record) -> Run:
    if record.run is None or record.skill is None:
        raise ValueError("a record with no run")
    docs = record.run["repository"]
    control = _ref(record, docs, CONTROL)
    files = manifest(record, docs, control)
    if CONSTANTS not in files or HOSTS not in files:
        raise ValueError("the control branch lacks constants.json or hosts.json")
    constants, hosts = _json(files, CONSTANTS), _json(files, HOSTS)
    problems = validate_constants(constants) + validate_hosts(hosts)
    found, reasons = settings(_owner_text(files, SETTINGS))
    if problems or found is None or reasons:
        raise ValueError("the owner's files refuse: " + "; ".join(problems + reasons))
    named = set(constants["repositories"].values())
    skill, products = found["skill"], list(found["products"])
    if found["docs"] != docs or any(r not in named for r in (docs, skill, *products)):
        raise ValueError("the settings name a repository the constants do not, or other documents")
    names = {full: name for name, full in constants["repositories"].items()}
    branches, tips = {}, {}
    for full in (docs, skill, *products):
        branch = _ok(record, f"repos/{full}").get("default_branch")
        if type(branch) is not str:
            raise ValueError(f"{full} has no default branch")
        branches[full], tips[full] = branch, _ref(record, full, branch)
    if tips[docs] != record.run["sha"]:
        raise ValueError("the documents' tip is not the run's commit")
    run = Run(record, control, constants, found, hosts, _halted(record, docs, control),
              ceiling_of(_owner_text(files, CEILING)), mode_of(_owner_text(files, MODE)), _ledger(record, docs),
              names, branches, tips, [])
    machine = hosts["machine_account"]
    order = 0
    for full, role in ((docs, "docs"), (skill, "skill"), *((p, "product") for p in products)):
        path = f"repos/{full}/pulls?state=open&base={branches[full]}&sort=created&direction=asc&"
        for number, head, ref in considered(listed(_Get(record), path), machine, branches[full]):
            run.pulls.append((role, Pull(full, number, head, ref, order)))
            order += 1
    if run.pulls:
        tip_files = run.files(docs, tips[docs])
        run.plan = _document(tip_files, constants["plan"]["plans"])
        run.patch_log = _document(tip_files, PATCH_LOG)
        run.products = [Repo(full.rpartition("/")[2], full, f"refs/heads/{branches[full]}", "refs/tags/", branches[full])
                        for full in products]
        run.replay = Replay(record, run.products)
    return run


def _document(files: dict, path: str) -> str | None:
    """A document of the documents' tip, None when absent or not UTF-8; NotFetched when the record
    lacks bytes the fetch job always reads."""
    if path not in files:
        return None
    try:
        return bytes_of(files, path).decode("utf-8")
    except UnicodeDecodeError:
        return None


# -- the mode and the brake -------------------------------------------------------------------

@dataclass
class _Modes:
    order: list = field(default_factory=list)
    facts: object = None
    modes: dict | None = None        # None: no mode can be computed, so every pull request is A
    schedule: dict | None = None
    open_name: str | None = None
    why: str = ""


def _modes(run: Run) -> _Modes:
    got = _Modes()
    try:
        if run.plan is None:
            raise ValueError("the plan cannot be read")
        got.order = iterations(run.plan)
        now = run.record.run["started"]
        facts = read_facts(run.replay, run.settings["owner"], run.docs, run.settings["products"], got.order)
        table = mode_table(got.order, facts, run.mode, now)
        schedule = mode_table(got.order, facts, Mode("schedule", None, ""), now)
        it = open_iteration(got.order, facts)
        got.facts, got.modes, got.schedule, got.open_name = facts, table, schedule, it.name if it else None
    except ValueError as exc:
        got.why = f"no mode can be computed, so every pull request is A: {exc}"
    return got


def _valid_brake(b: Brake) -> bool:
    return (b.state in ("on", "off") and all(v is None or type(v) is str for v in (b.tripped_at, b.lifts_after))
            and all(type(m) is str for m in b.minors))


def stricter(computed: Brake, ledger: Brake | None) -> Brake:
    """The stricter of the computed brake and the conductors' newest: on over off; of two on, the
    later lift, the earlier trip and the union of the minors. A lift of None never comes."""
    if ledger is None:
        return computed
    if not _valid_brake(computed) or not _valid_brake(ledger):
        raise ValueError("a brake cannot be read")
    on = [b for b in (computed, ledger) if b.state == "on"]
    if not on:
        return computed
    if len(on) == 1:
        return on[0]
    lifts = None if any(b.lifts_after is None for b in on) else max(b.lifts_after for b in on)
    trips = [b.tripped_at for b in on if b.tripped_at is not None]
    return Brake("on", min(trips) if trips else None, lifts, tuple(sorted(set(on[0].minors) | set(on[1].minors))))


def _brake(run: Run) -> tuple[dict | None, str]:
    """The brake for the release path, or None and why it cannot be read."""
    try:
        if run.plan is None or run.patch_log is None:
            raise ValueError("the plan or the patch log cannot be read")
        now = run.record.run["started"]
        reading = oracle_compute(run.replay, Inputs(tuple(run.products), run.plan, run.patch_log, now, None))
        computed = brake(list(reading.defects), now, run.constants["oracle_events_freeze"],
                         run.constants["evidence_soak_attended_s"])
        got = stricter(computed, newest(run.records))
    except Exception as exc:     # any failure gives no brake, which the release path reads as no release
        return None, f"{type(exc).__name__}: {exc}"
    return {"state": got.state, "tripped_at": got.tripped_at, "lifts_after": got.lifts_after, "minors": list(got.minors)}, ""


# -- one pull request -------------------------------------------------------------------------

@dataclass
class Entry:
    """One considered pull request as the selection reads it."""
    pull: Pull
    role: str
    kind: str
    item: str | None
    mode: str
    evidence: dict | None = None     # the commit its evidence is read at, and its evidence pull request
    review_app: int | None = None
    findings: list = field(default_factory=list)
    check: int | None = None         # the id of the review check the review gate judged


def _check_runs(get: _Get, full: str, head: str) -> tuple[list, object]:
    path = f"repos/{full}/commits/{head}/check-runs?"
    runs, total = [], None
    for page in range(1, PAGES + 1):
        some = body(get, f"{path}per_page={PAGE}&page={page}")
        found = some.get("check_runs") if isinstance(some, dict) else None
        if not isinstance(found, list):
            raise ValueError(f"{path} cannot be read")
        if page == 1:
            total = some.get("total_count")
        elif some.get("total_count") != total:
            raise ValueError(f"{path} gives two counts")
        runs += found
        if len(found) < PAGE:
            return runs, total
    raise ValueError(f"{path} has more than {PAGES} pages")


def _errors(record: Record, full: str, tip: str) -> list | None:
    answer = record.answer(f"repos/{full}/codeowners/errors?ref={tip}")
    if answer.status == 404:
        return None
    if answer.status != 200 or not isinstance(answer.body, dict) or not (
            answer.body.get("errors") is None or isinstance(answer.body.get("errors"), list)):
        raise ValueError(f"the code owners errors of {full} cannot be read")
    return answer.body.get("errors")


class _Reader:
    """The gates of each pull request of a run, over values the record gives."""

    def __init__(self, run: Run, modes: _Modes):
        self.run, self.modes, self.get = run, modes, _Get(run.record)
        self.docs_open = [p for role, p in run.pulls if role == "docs"]
        self.product_open = [p for role, p in run.pulls if role == "product"]
        self._rows: dict | None = None

    def every_pull(self) -> dict:
        """Each product's list of every pull request since the ruling, as the mode reads it."""
        if self._rows is None:
            self._rows = {full: listed(self.get, f"repos/{full}/pulls?state=all&sort=created&direction=desc&", until=RULING)
                          for full in self.run.settings["products"]}
        return self._rows

    def entry(self, role: str, p: Pull) -> Entry:
        k = kind(p, role)
        e = Entry(p, role, k[0], k[3] if k[0] in ("item", "patch", "evidence") else None,
                  checks.mode(k, self.modes.modes, self.modes.open_name))
        cut = self.run.record.unfetched.get((p.repo, p.number))
        if cut is not None:
            e.findings = [Finding("fetch", "unread", f"not fetched whole: {cut[0]}, {cut[1]}")]
            return e
        try:
            self.gates(e, k)
        except Exception as exc:     # one pull request's reading fails alone; the next one is read
            e.evidence, e.review_app, e.check = None, None, None
            e.findings = [Finding("read", "unread", f"{type(exc).__name__}: {exc}")]
        return e

    def gates(self, e: Entry, k: tuple) -> None:
        run, p, role = self.run, e.pull, e.role
        what, phase, number, name, _ = k
        full, branch, tip = p.repo, run.branches[p.repo], run.tips[p.repo]
        base, head = run.files(full, tip), run.files(full, p.head)
        found: list = []

        def add(finding) -> None:
            if finding is not None:
                found.append(finding)

        add(checks.branch(role, k))
        add(checks.tip_held(listed(self.get, f"repos/{full}/pulls/{p.number}/commits?"), p.head, tip))
        facts = Facts(run.replay, run.constants["repositories"])
        app = checks.review_app(facts.required(run.names[full], branch))
        runs, total = _check_runs(self.get, full, p.head)
        ci = checks.ci_row(runs, total, app)
        add(ci)

        rec = None
        if name is not None:
            try:
                rec = current(run.records, name)
            except ValueError:
                rec = None                   # the item gate says it cannot be read
        committed, bound_refused = {}, None
        if what in ("item", "patch"):
            got = evidence_commit(p, self.docs_open, run.tips[run.docs])
            if isinstance(got, str):
                bound_refused = Finding("evidence", "refused", got)
            else:
                e.evidence = {"commit": got[0], "pull": got[1]}
                committed = run.files(run.docs, got[0])
        elif what == "evidence":
            committed = head
        evidence = checks.evidence_digest(committed if rec is not None else {}, folder(rec) if rec is not None else "")
        add(checks.review(runs, app, p.head, checks.diff_digest(base, head), evidence))

        if ci is None:
            result = compare(run.names[full], base, head, facts, branch, p.head, run.constants, run.settings["owner"],
                             _errors(run.record, full, tip))
            for line in lines(result):
                said, _, text = line.partition(" ")
                if said != "waived":         # a waived line stops nothing
                    found.append(Finding("compare", said, text))

        if what in ("item", "patch", "design"):
            tags = [t.get("name") for t in listed(self.get, f"repos/{full}/tags?")] if what == "patch" else []
            add(checks.iteration(p, k, self.modes.order, tags, self.modes.open_name))
        if what in ("item", "patch", "evidence"):
            items = checks.item_gates(p, k, run.records, head, rows(run.record, full, p.head) if what != "evidence" else [],
                                      run.hosts, committed, run.settings["products"])
            if bound_refused is not None:
                items = [f for f in items if f.gate != "evidence"] + [bound_refused]
            found += items
        if e.mode == "A":
            add(checks.approval(listed(self.get, f"repos/{full}/pulls/{p.number}/reviews?"), run.settings["owner"], p.head))
        if what in ("item", "patch"):
            add(self.design(phase, number))
        if what == "evidence":
            add(checks.product(p, k, run.records, run.settings["products"], run.hosts["machine_account"],
                               self.product_open, self.every_pull()))
        e.review_app, e.check, e.findings = app, checks.review_check(runs, app, p.head), found

    def design(self, phase: int, number: int) -> Finding | None:
        """In an A iteration, the designs of the item's iteration merged with the owner's approval. The
        branch's iteration decides, not the pull request's mode: a patch takes the open iteration's
        mode, but the designs it is held to are its own iteration's."""
        m, name = self.modes, f"{phase}.{number}"
        if m.modes is not None and m.modes.get(name, "A") != "A":
            return None
        it = next((i for i in m.order if i.name == name), None)
        if it is None:
            return None                      # the iteration gate refuses an iteration the plan lacks
        if m.facts is None:
            return Finding("design", "unread", "the design pull requests cannot be read")
        return checks.design_held(it, m.facts, self.run.mode, m.schedule)


# -- the selection ----------------------------------------------------------------------------

def select(entries: list[Entry], docs: str, halt: bool, level: str) -> list[dict]:
    """The merges, in order, and a `held` finding for each passing pull request that does not merge.
    Every passing pull request outside the documents merges, but a product whose evidence is the head
    of an open evidence pull request merges only with it. One merge goes into the documents, last:
    the first passing lone evidence pull request, else the first such pair's evidence, else the first
    passing design or other documents pull request."""
    passing = [e for e in entries if not e.findings]
    ok = {id(e) for e in passing}

    def hold(e: Entry, text: str) -> None:
        e.findings.append(Finding("merge", "held", text))

    if halt or LEVELS.index(level) < LEVELS.index(MERGE_LEVEL):
        for e in passing:
            if halt:
                hold(e, "HALT")
            if LEVELS.index(level) < LEVELS.index(MERGE_LEVEL):
                hold(e, f"the ceiling is {level}")
        return []
    in_docs = {e.pull.number: e for e in entries if e.pull.repo == docs}
    plain, bound = [], []
    for e in passing:
        if e.pull.repo == docs:
            continue
        number = e.evidence["pull"] if e.evidence is not None and e.kind in ("item", "patch") else None
        if number is None:
            plain.append(e)
        elif number in in_docs and id(in_docs[number]) in ok and in_docs[number].pull.head == e.evidence["commit"]:
            bound.append((e, in_docs[number]))
        else:
            hold(e, f"its evidence pull request #{number} does not pass")

    def products_of(ev: Entry) -> list[Entry]:
        return [e for e in entries if e.role == "product" and e.kind in ("item", "patch") and e.pull.ref == ev.pull.ref]

    lone = [e for e in passing if e.pull.repo == docs and e.kind == "evidence" and not products_of(e)]
    rest = [e for e in passing if e.pull.repo == docs and e.kind in ("design", "other")]
    pair = bound[0] if bound and not lone else None
    slot = lone[0] if lone else pair[1] if pair else rest[0] if rest else None
    for e in lone + rest:
        if e is not slot:
            hold(e, TAKEN)
    for product, ev in bound:
        if (product, ev) != pair:
            hold(product, TAKEN)
    for e in passing:
        if e.pull.repo == docs and e.kind == "evidence" and e is not slot and products_of(e):
            first = products_of(e)[0].pull     # of any product: the item's own may have merged
            hold(e, f"waits for the product pull request {first.repo} #{first.number} open on its branch")
    merging = sorted(plain + ([pair[0]] if pair else []), key=lambda e: e.pull.order)
    merges = [_merge(e, None) for e in merging]
    if slot is not None:
        merges.append(_merge(slot, merging.index(pair[0]) if pair else None))
    return merges


def _merge(e: Entry, after: int | None) -> dict:
    return {"repo": e.pull.repo, "number": e.pull.number, "head": e.pull.head, "review_app": e.review_app, "check": e.check,
            "after": after}


# -- the decision -----------------------------------------------------------------------------

def _pull(e: Entry) -> dict:
    return {"repo": e.pull.repo, "number": e.pull.number, "head": e.pull.head, "branch": e.pull.ref, "kind": e.kind,
            "item": e.item, "mode": e.mode, "evidence": e.evidence,
            "findings": sorted([f.gate, f.kind, f.text] for f in e.findings)}


def decide_run(run: Run) -> Decision:
    record = run.record
    if record.digest is None:
        raise ValueError("a record read under no sha256")
    ceiling = {"level": run.ceiling.level, "frozen": run.ceiling.frozen, "why": run.ceiling.why}
    machine = run.hosts["machine_account"]
    bases = {full: {"branch": run.branches[full], "tip": run.tips[full]} for full in run.branches}
    if not run.pulls:
        return Decision(record.digest, dict(record.run), record.skill, run.control, run.halt, ceiling,
                        {"record": run.mode.mode, "open": None, "why": run.mode.why}, None,
                        "no pull request is considered, so the oracle is not read", [], machine, bases, [], [])
    modes = _modes(run)
    brake_, brake_why = _brake(run)
    reader = _Reader(run, modes)
    entries = [reader.entry(role, p) for role, p in run.pulls]
    merges = select(entries, run.docs, run.halt, run.ceiling.level)
    why = "; ".join(w for w in (run.mode.why, modes.why) if w)
    return Decision(record.digest, dict(record.run), record.skill, run.control, run.halt, ceiling,
                    {"record": run.mode.mode, "open": modes.open_name, "why": why}, brake_, brake_why,
                    [_pull(e) for e in entries], machine, bases, [], merges)


def decide(record: Record) -> Decision:
    """The decision of one record."""
    return decide_run(read_run(record))


def _interpreter() -> str:
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.compute")
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--record", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        args.out.unlink(missing_ok=True)     # a file left from before is no decision of this run
    except OSError as exc:
        print(f"the decision file cannot be removed: {exc}", file=sys.stderr)
        return 1
    try:
        run = read_run(read(args.store, args.record))
        pin = run.constants["python"]
        if _interpreter() != pin:
            raise ValueError(f"the interpreter is {_interpreter()}, not the pinned {pin}")
        data = dump(decide_run(run))
    except Exception as exc:         # no decision: the act job does not run
        print(f"the compute failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    try:
        args.out.write_bytes(data)
    except OSError as exc:
        print(f"the decision cannot be written: {exc}", file=sys.stderr)
        try:
            args.out.unlink()
        except OSError:
            pass
        return 1
    print(f"decision={hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
