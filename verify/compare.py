"""What a pull request's head loses of its base, and who decides each finding.

Each side is a tree read with the rules of the workflow enumerator and the set one closure, so the
comparison reads a side exactly as those commands print it. Every check a side enforces is an
identifier, a JSON list; what the base enforces and the head does not is lost. A refusal is the
change's to fix, an `owner` line waits for the owner, and a `waived` line stops nothing."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from verify import runbooks
from verify.closure import Closure, _manifest, bytes_of, check
from verify.documents import Unreadable, compare_plan, compare_progress, kept, lines as split, part, text
from verify.facts import Facts, Stored
from verify.owners import PLACES
from verify.registries import TABLE, derive
from verify.workflows import Rules, _canon, is_workflow, tree



@dataclass
class Side:
    files: dict                     # {path: File}
    workflows: list                 # [Workflow]
    closure: Closure
    refused: list = field(default_factory=list)     # [(path, reason)] of the closure's check


def side(repo: str, files: dict, base: dict, constants: dict, login: str, errors) -> Side:
    """One tree read with the workflow enumerator and the closure, the sets of its workflows read
    from `base`, and the base's code owners errors."""
    def flows(of: dict) -> dict:
        return {p: bytes_of(of, p) for p in of if is_workflow(p)}

    workflows = tree(repo, flows(files), flows(base), Rules.of(constants))
    found, refused = check(repo, files, base, constants, login, errors)
    return Side(files, workflows, found, refused)


def enforced(side: Side, required: list, ran: set | None) -> set:
    """The workflow and required identifiers of one side: each check of its workflows, and each
    required status check, which the base has and the head has when a run of that name, and of that
    app when one is named, exists. `ran` is None for the base."""
    out = {_canon(["workflow", *json.loads(c)]) for w in side.workflows for c in w.checks}
    for context, app in required:
        if ran is None or any(name == context and (app is None or ran_app == app) for name, ran_app in ran):
            out.add(_canon(["required", context, app]))
    return out


@dataclass
class Result:
    lost: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    owner: list = field(default_factory=list)
    waived: list = field(default_factory=list)


def lines(result: Result) -> list:
    """Each finding as its kind, a space and canonical JSON in ASCII, sorted."""
    return sorted(f"{kind} {_canon(item)}" for kind in ("lost", "refused", "owner", "waived")
                  for item in getattr(result, kind))


def _text(files: dict, path: str) -> str | None:
    """The text of a file of the tree, or None when the tree lacks it; Unreadable when it is not UTF-8,
    NotFetched when its bytes were not read."""
    return text(bytes_of(files, path)) if path in files else None


def compare(repo: str, base: dict, head: dict, facts, branch: str, head_sha: str, constants: dict, login: str,
            errors) -> Result:
    lost: set = set()
    refused: set = set()
    owner: set = set()
    waived: set = set()

    def ids(items) -> set:
        """Identifiers as canonical JSON, since they hold lists and mappings."""
        return {_canon(list(x)) for x in items}

    def base_cannot(path: str, reason: str) -> None:
        owner.add((path, f"base: {reason}"))

    old, new = side(repo, base, base, constants, login, errors), side(repo, head, base, constants, login, errors)
    differs = {p for p in set(base) | set(head) if p not in base or p not in head or base[p] != head[p]}

    # The set one paths, from both sides. Each set one workflow of a side is a root of its closure.
    set_one = set(PLACES) | set(old.closure.files) | set(new.closure.files)
    owner |= {(p, "changes a set one path") for p in differs & set_one}

    # The closure's refusals: the base's are the owner's, the head's own are the change's.
    before = set(old.refused) | set(old.closure.refused)
    owner |= {(p, f"base: {why}") for p, why in before}
    # Only the owner changes the base, so a refusal that the base's code owners cause is the owner's.
    # Such a refusal comes from the check of the code owners, whose reasons end with fixed text; a
    # reason of the closure can end with any path of the head, so it never decides this.
    for p, why in set(new.refused) - before:
        if why.endswith("on the base"):
            owner.add((p, f"base: {why}"))
        else:
            refused.add((p, why))
    refused |= set(new.closure.refused) - before

    # The workflow enumerator's refusals, by the migration rule.
    flows_before = {w.path: w for w in old.workflows}
    entries = constants["workflow_migration"].get(repo, [])
    unspent = [p for p in entries if p in flows_before and flows_before[p].refused]
    for w in new.workflows:
        for why in w.refused:
            (refused if w.path in differs or not unspent else waived).add((w.path, why))
    for path in differs:
        w = flows_before.get(path)
        if w is not None and not w.checks:
            base_cannot(path, w.refused[0])

    # The gate checks.
    gates_before: set = set()
    gates_after: set = set()
    if repo == constants["gate_repository"]:
        for path in TABLE:
            try:
                was = _text(base, path)
                gates_before |= ids(derive(path, was)) if was is not None else set()
            except Unreadable as e:
                base_cannot(path, str(e))
            try:
                now = _text(head, path)
                gates_after |= ids(derive(path, now)) if now is not None else set()
            except Unreadable as e:
                refused.add((path, str(e)))
    lost |= gates_before - gates_after

    # The workflow and required checks.
    required = facts.required(repo, branch)
    lost |= enforced(old, required, None) - enforced(new, required, facts.ran(repo, head_sha))

    # The policy documents and the part of a document under a heading, by lines.
    documents = [(p, None) for p in constants["policy_documents"].get(repo, [])]
    register = constants["decision_register"]
    if repo == register["repo"]:
        documents.append((register["path"], register["heading"]))
    for path, heading in documents:
        try:
            was = _text(base, path)
            if was is None:
                continue
            start, before_lines = part(was, heading)
        except Unreadable as e:
            base_cannot(path, str(e))
            continue
        try:
            now = _text(head, path)
            if now is None or (heading is not None and heading not in split(now)):
                after_lines = []
            else:
                after_lines = part(now, heading)[1]
        except Unreadable as e:
            refused.add((path, str(e)))
            after_lines = []
        at = kept(before_lines, after_lines)
        if at is not None:
            lost.add(_canon(["line", path, start + at, before_lines[at]]))

    # The runbooks.
    for path in sorted(p for p in set(base) | set(head) if runbooks.PATH.fullmatch(p)):
        try:
            was = _text(base, path)
            if was is not None:
                runbooks.read(was)
        except Unreadable as e:
            base_cannot(path, str(e))
            continue
        try:
            now = _text(head, path)
            if now is not None and now != was:
                refused |= {(path, why) for why in [*runbooks.complete(runbooks.read(now), now), *runbooks.doubled(was, now)]}
                # What its cells owed before is not known, so nothing says what a repair takes away.
                if was is not None and (why := runbooks.for_gates(was)) is not None and runbooks.for_gates(now) is None:
                    base_cannot(path, why)
        except Unreadable as e:
            refused.add((path, str(e)))
            now = None
        lost |= ids(runbooks.compare(path, was, now))

    # The plan and the tracker.
    plan = constants["plan"]
    if repo == plan["repo"]:
        repositories = constants["repositories"]
        for path, read in ((plan["plans"], "plan"), (plan["progress"], "progress")):
            try:
                was = _text(base, path)
            except Unreadable as e:
                base_cannot(path, str(e))
                continue
            try:
                now = _text(head, path)
            except Unreadable as e:
                refused.add((path, str(e)))
                now = None
            try:
                if read == "plan":
                    more_lost, more_refused = compare_plan(path, was, now, facts, repositories)
                    lost |= ids(more_lost)
                else:
                    more_refused = compare_progress(path, was, now, facts, repositories)
                refused |= set(more_refused)
            except Unreadable as e:
                base_cannot(path, str(e))

    def ordered(items: set) -> list:
        return sorted((list(x) for x in items), key=_canon)

    return Result([json.loads(x) for x in sorted(lost)], ordered(refused), ordered(owner), ordered(waived))


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m verify.compare")
    for flag in ("--repo", "--branch", "--head", "--manifest", "--base-manifest", "--store", "--constants", "--login",
                 "--base-errors", "--answers"):
        parser.add_argument(flag, required=True)
    args = parser.parse_args(argv)
    try:
        constants = json.loads(Path(args.constants).read_text(encoding="utf-8"))
        pin = constants["python"]
        if f"{sys.version_info[0]}.{sys.version_info[1]}" != pin:
            print(f"the interpreter is {sys.version_info[0]}.{sys.version_info[1]}, not the pinned {pin}", file=sys.stderr)
            return 2
        head = _manifest(Path(args.manifest), Path(args.store))
        base = _manifest(Path(args.base_manifest), Path(args.store))
        errors = json.loads(Path(args.base_errors).read_text(encoding="utf-8"))
        if isinstance(errors, dict):
            errors = errors.get("errors")
        if errors is not None and not isinstance(errors, list):
            raise ValueError("the errors file holds neither a list nor null")
        facts = Facts(Stored(json.loads(Path(args.answers).read_text(encoding="utf-8"))), constants["repositories"])
        result = compare(args.repo, base, head, facts, args.branch, args.head, constants, args.login, errors)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"an input cannot be read: {exc}", file=sys.stderr)
        return 2
    out = lines(result)
    if out:
        sys.stdout.write("\n".join(out) + "\n")    # canonical JSON in ASCII: no value breaks a line
    return 1 if result.lost or result.refused or result.owner else 0


if __name__ == "__main__":
    sys.exit(main())
