"""The decision file of the verifying workflow: what the compute job decided, in one fixed schema.
The act job loads it with `load` and reads nothing else of compute, so it parses no repository
content and a change of a rule leaves it untouched.

    {"schema": 2, "record": <64 hex>, "run": {...}, "skill": <40 hex>, "control": <40 hex>,
     "halt": bool, "ceiling": {"level", "frozen", "why"}, "mode": {"record", "open", "why"},
     "brake": {"state", "tripped_at", "lifts_after", "minors"} | null, "brake_why": text,
     "pulls": [{"repo", "number", "head", "branch", "kind", "item", "mode", "evidence", "findings"}],
     "machine": text, "bases": {<owner/name>: {"branch", "tip"}}, "records": [],
     "merges": [{"repo", "number", "head", "review_app", "check", "after"}]}

`machine`, `bases` and each merge's `check` are what the act job compares with GitHub again before
it writes, since it cannot derive them without reading repository content. `records` stays empty
until the mode record has a format of its own.

The bytes are canonical JSON: sorted keys, separators `,` and `:`, ASCII only. `load` refuses any
other bytes and any other shape, so a substitute writer must give exactly what `dump` gives."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

SCHEMA = 2
_SHA256 = re.compile(r"\A[0-9a-f]{64}\Z")
_OBJECT = re.compile(r"\A[0-9a-f]{40}\Z")
_TIME = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
_REPOSITORY = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_ITERATION = re.compile(r"\A[0-9]+\.[0-9]+\Z")
_BRANCH = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
_LEVELS = ("L0", "L1", "L2", "L3", "L4")
_MERGE_LEVEL = "L3"         # the lowest ceiling at which anything merges
_MODES = ("A", "B", "schedule")
_KINDS = ("item", "patch", "design", "evidence", "other")
_FINDINGS = ("wait", "refused", "lost", "owner", "unread", "held")
_KEYS = ("schema", "record", "run", "skill", "control", "halt", "ceiling", "mode", "brake", "brake_why", "pulls",
         "machine", "bases", "records", "merges")


@dataclass(frozen=True)
class Decision:
    record: str          # the record's sha256
    run: dict            # the record's run, unchanged
    skill: str
    control: str
    halt: bool
    ceiling: dict        # level, frozen, why
    mode: dict           # record, open, why
    brake: dict | None   # state, tripped_at, lifts_after, minors; None when it cannot be read
    brake_why: str
    pulls: list          # each considered pull request, in the order the record lists them
    machine: str         # the machine account, whose pull requests alone are considered
    bases: dict          # owner/name -> {"branch", "tip"}: each repository's default branch and its tip
    records: list        # always empty: the mode record has no format yet
    merges: list         # in the order the act job merges them; one into the documents at most, last


def _refuse(text: str) -> None:
    raise ValueError(f"the decision has another shape: {text}")


def _keys(obj: Any, keys: tuple, what: str) -> dict:
    if type(obj) is not dict or set(obj) != set(keys):
        _refuse(f"{what} has not exactly the keys {', '.join(keys)}")
    return obj


def _text(value: Any, pattern: re.Pattern | None = None) -> bool:
    return type(value) is str and (pattern is None or pattern.match(value) is not None)


def _whole(value: Any, least: int = 1) -> bool:
    return type(value) is int and value >= least


def _check(obj: dict) -> None:
    _keys(obj, _KEYS, "the decision")
    if type(obj["schema"]) is not int or obj["schema"] != SCHEMA:
        _refuse(f"a schema other than {SCHEMA}")
    if not _text(obj["record"], _SHA256):
        _refuse("a record that is not a sha256")
    run = _keys(obj["run"], ("repository", "id", "attempt", "sha", "started"), "the run")
    if not (_text(run["repository"], _REPOSITORY) and _whole(run["id"], 0) and type(run["attempt"]) is int
            and run["attempt"] == 1 and _text(run["sha"], _OBJECT) and _text(run["started"], _TIME)):
        _refuse("a run of another shape")
    if not (_text(obj["skill"], _OBJECT) and _text(obj["control"], _OBJECT)):
        _refuse("a skill or control commit that is not an object id")
    if type(obj["halt"]) is not bool:
        _refuse("a halt that is not true or false")
    ceiling = _keys(obj["ceiling"], ("level", "frozen", "why"), "the ceiling")
    if ceiling["level"] not in _LEVELS or type(ceiling["frozen"]) is not bool or not _text(ceiling["why"]):
        _refuse("a ceiling of another shape")
    mode = _keys(obj["mode"], ("record", "open", "why"), "the mode")
    if (not _text(mode["record"]) or mode["record"] not in _MODES or not (mode["open"] is None or _text(mode["open"], _ITERATION))
            or not _text(mode["why"])):
        _refuse("a mode of another shape")
    brake = obj["brake"]
    if brake is not None:
        _keys(brake, ("state", "tripped_at", "lifts_after", "minors"), "the brake")
        if (brake["state"] not in ("on", "off") or not all(v is None or _text(v) for v in (brake["tripped_at"], brake["lifts_after"]))
                or type(brake["minors"]) is not list or not all(_text(m) for m in brake["minors"])):
            _refuse("a brake of another shape")
    if not _text(obj["brake_why"]):
        _refuse("a brake_why that is not text")
    if type(obj["machine"]) is not str or not obj["machine"].strip():
        _refuse("a machine account that is not text")
    _bases(obj["bases"])
    if type(obj["records"]) is not list or obj["records"]:
        _refuse("a mode record, which has no format yet")
    _pulls(obj["pulls"], obj["bases"])
    _merges(obj["merges"], obj["pulls"], run["repository"])
    if obj["merges"] and (obj["halt"] or _LEVELS.index(ceiling["level"]) < _LEVELS.index(_MERGE_LEVEL)):
        _refuse("a merge under HALT or a ceiling below L3")


def _bases(bases: Any) -> None:
    if type(bases) is not dict:
        _refuse("bases that are not an object")
    for full, base in bases.items():
        _keys(base, ("branch", "tip"), "a base")
        if not (_text(full, _REPOSITORY) and _text(base["branch"], _BRANCH) and ".." not in base["branch"]
                and _text(base["tip"], _OBJECT)):
            _refuse("a base of another shape")


def _pulls(pulls: Any, bases: dict) -> None:
    if type(pulls) is not list:
        _refuse("pulls that are not a list")
    seen = set()
    for p in pulls:
        _keys(p, ("repo", "number", "head", "branch", "kind", "item", "mode", "evidence", "findings"), "a pull request")
        if not (_text(p["repo"], _REPOSITORY) and _whole(p["number"]) and _text(p["head"], _OBJECT) and _text(p["branch"])
                and p["kind"] in _KINDS and (p["item"] is None or _text(p["item"])) and p["mode"] in ("A", "B")):
            _refuse("a pull request of another shape")
        if p["repo"] not in bases:
            _refuse(f"{p['repo']} #{p['number']} is of a repository bases do not name")
        if (p["repo"], p["number"]) in seen:
            _refuse(f"{p['repo']} #{p['number']} is listed twice")
        seen.add((p["repo"], p["number"]))
        evidence = p["evidence"]
        if evidence is not None:
            _keys(evidence, ("commit", "pull"), "an evidence commit")
            if not _text(evidence["commit"], _OBJECT) or not (evidence["pull"] is None or _whole(evidence["pull"])):
                _refuse("an evidence commit of another shape")
        findings = p["findings"]
        if type(findings) is not list or not all(
                type(f) is list and len(f) == 3 and all(_text(x) for x in f) and f[1] in _FINDINGS for f in findings):
            _refuse("findings of another shape")
        if findings != sorted(findings):
            _refuse("findings that are not sorted")


def _merges(merges: Any, pulls: list, docs: str) -> None:
    if type(merges) is not list:
        _refuse("merges that are not a list")
    listed = {(p["repo"], p["number"]): p for p in pulls}
    seen = set()
    for n, m in enumerate(merges):
        _keys(m, ("repo", "number", "head", "review_app", "check", "after"), "a merge")
        if not (_text(m["repo"], _REPOSITORY) and _whole(m["number"]) and _text(m["head"], _OBJECT) and _whole(m["review_app"])
                and _whole(m["check"]) and (m["after"] is None or _whole(m["after"], 0))):
            _refuse("a merge of another shape")
        if m["after"] is not None and m["after"] >= n:
            _refuse("a merge whose after names no earlier merge")
        pull = listed.get((m["repo"], m["number"]))
        if pull is None or pull["head"] != m["head"]:
            _refuse("a merge of no pull request listed on that head")
        if pull["findings"]:
            _refuse("a merge of a pull request with a finding")
        if (m["repo"], m["number"]) in seen:
            _refuse("a pull request merged twice")
        seen.add((m["repo"], m["number"]))
        if m["repo"] == docs and n != len(merges) - 1:
            _refuse("a merge into the documents that is not the last")


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def dump(d: Decision) -> bytes:
    """The decision's one canonical form; ValueError when it is not exactly the schema."""
    obj = {"schema": SCHEMA, "record": d.record, "run": d.run, "skill": d.skill, "control": d.control, "halt": d.halt,
           "ceiling": d.ceiling, "mode": d.mode, "brake": d.brake, "brake_why": d.brake_why, "pulls": d.pulls,
           "machine": d.machine, "bases": d.bases, "records": d.records, "merges": d.merges}
    _check(obj)
    return _canonical(obj)


def load(data: bytes) -> Decision:
    """The decision those bytes hold; ValueError for any other shape or any other form."""
    if type(data) is not bytes:
        _refuse("the bytes are not bytes")
    try:
        obj = json.loads(data.decode("ascii"))
    except (ValueError, RecursionError):
        _refuse("not ASCII JSON")
    if type(obj) is not dict:
        _refuse("not an object")
    _check(obj)
    if _canonical(obj) != data:
        _refuse("not in the canonical form")
    return Decision(obj["record"], obj["run"], obj["skill"], obj["control"], obj["halt"], obj["ceiling"], obj["mode"],
                    obj["brake"], obj["brake_why"], obj["pulls"], obj["machine"], obj["bases"], obj["records"], obj["merges"])
