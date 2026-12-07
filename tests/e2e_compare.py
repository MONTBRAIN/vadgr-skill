"""Live e2e of the comparison of two trees: the real trees of the five repositories, read only with
the host's own `gh` through the trees and blobs APIs, and the answers the comparison asks fetched by
the paths `verify.facts.wanted` names. Each cell has a reference of its own: the driver's own
patterns over the text, the workflow enumerator and the closure over one tree, planted changes on
copies of the real trees, the merged history, and the command over real manifests. Nothing is
written on GitHub.

    python tests/e2e_compare.py --evidence <dir> --fixture <file> [--cache <dir>] [--skill-at <commit>]
        [--history <n>]

`--fixture` is a JSON file that states the owner's constants which name documents and file lists:
`policy_documents`, `decision_register`, `plan` and `workflow_migration`. `--cache` keeps the fetched
files by their git object id. `--skill-at` reads this repository's tip at a commit of this checkout,
through git, in place of its default branch on GitHub. `--history` is the number of merged pull
requests read for each repository, 20 unless given.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from oracle.answers import PAGE, PAGES  # noqa: E402
from oracle.plans import _IN_PHASE, iterations, rows  # noqa: E402
from tests.e2e_closure import ACTIONS, EXPRESSIONS, _git_blob  # noqa: E402
from tests.pair_world import head  # noqa: E402
from verify import runbooks  # noqa: E402
from verify.closure import File, check  # noqa: E402
from verify.compare import compare, lines  # noqa: E402
from verify.documents import Unreadable, compare_plan, fenced, tables, text  # noqa: E402
from verify.documents import lines as split  # noqa: E402
from verify.facts import Facts, Stored, wanted  # noqa: E402
from verify.registries import TABLE, derive  # noqa: E402
from verify.workflows import Rules, tree  # noqa: E402

OWNER = "MONTBRAIN"
NAMES = ["vadgr", "vadgr-computer-use", "vadgr-mobile", "vadgr-docs", "vadgr-skill"]
PRODUCTS = ["vadgr", "vadgr-computer-use", "vadgr-mobile"]
DOCS, SKILL_REPO = "vadgr-docs", "vadgr-skill"
FOLDER = ".github/workflows/"
PIN = "3.12"
LOGIN = "owner"
# What the real runbooks are known to hold.
NO_CELL = {("vadgr-computer-use", v) for v in ("0.4.0", "0.4.1", "0.5.0", "0.6.0", "0.6.1", "0.7.0")}
RECORD_ONLY = {("vadgr", "0.4.5"), ("vadgr-computer-use", "0.6.6")}
WHY = {("vadgr", "0.4.3"): "starts **Cell and is not the start of a cell", ("vadgr", "0.4.5"): "holds no cell with expected text",
       ("vadgr", "0.4.7"): "is not a table of cells", ("vadgr", "0.4.8"): "make no table",
       ("vadgr-computer-use", "0.6.6"): "holds no cell with expected text", ("vadgr-computer-use", "0.7.6"): "make no table",
       ("vadgr-mobile", "0.4.1"): "cell 15 (1) has no expected text", ("vadgr-mobile", "0.4.5"): "cell I4 (1) has no expected text",
       **{k: "holds no cell with expected text" for k in NO_CELL}}

_FENCE = re.compile(r" {0,3}```")
_DELIM = re.compile(r"\|?(\s*:?-+:?\s*\|)*\s*:?-+:?\s*\|?")
_BLOCK = re.compile(r"\*\*Cell ([A-Za-z0-9][A-Za-z0-9._-]*) - ")
_HEAD = re.compile(r"(#{1,6}) ([A-Za-z][A-Za-z0-9._-]*): ")
_HEADING = re.compile(r"(#{1,6}) ")
_KIND = re.compile(r" *(\*\*)?(Expected|Machine|Oracle|Verdict)( [A-Za-z0-9]+){0,5}(:\*\*|\*\*:|:)")


class Blob:
    """A file of a tree whose bytes are fetched when first read. Two are equal when their mode and
    git id are, so comparing two trees fetches nothing."""

    __slots__ = ("mode", "sha", "_fetch", "_data")
    __hash__ = None

    def __init__(self, mode: str, sha: str, fetch) -> None:
        self.mode, self.sha, self._fetch, self._data = mode, sha, fetch, None

    @property
    def data(self) -> bytes:
        if self._data is None:
            self._data = self._fetch(self.sha)
        return self._data

    def __eq__(self, other) -> bool:
        if isinstance(other, Blob):
            return (self.mode, self.sha) == (other.mode, other.sha)
        if isinstance(other, File):
            return self.mode == other.mode and self.data == other.data
        return NotImplemented

    def __ne__(self, other) -> bool:
        same = self.__eq__(other)
        return same if same is NotImplemented else not same


def _cells(lines_: list[str]) -> list[str]:
    parts = re.split(r"(?<!\\)\|", lines_.strip())
    if parts and parts[0].strip() == "":
        parts = parts[1:]
    if parts and parts[-1].strip() == "":
        parts = parts[:-1]
    return [p.strip() for p in parts]


def count_cells(body: str) -> list[str]:
    """The ids of a runbook's cells, by the driver's own patterns: rows of tables headed # or id, cell
    blocks, and id headings that hold an expected or oracle paragraph."""
    every = body.replace("\r\n", "\n").split("\n")
    inside, fence = False, []
    for line in every:
        f = _FENCE.match(line) is not None
        fence.append(inside or f)
        inside = inside != f
    ids, k = [], 0
    starts = []
    while k < len(every):
        line = every[k]
        if fence[k]:
            k += 1
            continue
        if line.lstrip(" ").startswith("|"):
            end = k
            while end < len(every) and not fence[end] and every[end].lstrip(" ").startswith("|"):
                end += 1
            header = _cells(line)
            if end - k >= 2 and header and len(_cells(every[k + 1])) == len(header) and _DELIM.fullmatch(every[k + 1].strip()) \
                    and all("-" in c for c in _cells(every[k + 1])) and (header[0] == "#" or header[0].lower() == "id"):
                for n in range(k + 2, end):
                    ids.append(_cells(every[n])[0] if _cells(every[n]) else "")
                    starts.append(n)
            k = end
            continue
        m = _BLOCK.match(line)
        if m:
            ids.append(m.group(1))
            starts.append(k)
        k += 1
    # id headings, each a cell only when an expected or oracle paragraph lies in it
    for k, line in enumerate(every):
        m = _HEAD.match(line)
        if fence[k] or not m or not re.search(r"\d", m.group(2)):
            continue
        level = len(m.group(1))
        n, found = k + 1, False
        while n < len(every):
            h = _HEADING.match(every[n])
            if not fence[n] and (h and len(h.group(1)) <= level or _BLOCK.match(every[n]) or n in starts
                                 or (h and _HEAD.match(every[n]))):
                break
            if not fence[n] and _KIND.match(every[n]) and (n == k + 1 or every[n - 1].strip() == ""
                                                             or _HEADING.match(every[n - 1]) or fence[n - 1]
                                                             or every[n - 1].lstrip(" ").startswith("|")):
                found = True
            n += 1
        if found:
            ids.append(m.group(2))
    return sorted(ids)


def main(evidence: Path, fixture: dict, cache: Path | None, skill_at: str | None, history: int) -> int:
    commit, dirty = head()
    run_id = "compare-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    cells: list[dict] = []
    calls = {"api": 0}

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)
        if not passed:
            print(json.dumps(observed, default=str)[:4000], flush=True)

    work = Path(tempfile.mkdtemp(prefix="vadgr-compare-"))
    blobs = cache or work / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    removed = False
    tips: dict = {}

    def api(path: str):
        """GitHub's status and body for one GET."""
        calls["api"] += 1
        r = subprocess.run(["gh", "api", path], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=600, env=env, stdin=subprocess.DEVNULL)
        if r.returncode == 0:
            return 200, json.loads(r.stdout) if r.stdout.strip() else None
        status = re.search(r"HTTP (\d{3})", r.stderr)
        if status is None:
            raise RuntimeError(f"gh api {path}: {r.stderr.strip()[:300]}")
        try:
            body = json.loads(r.stdout)
        except ValueError:
            body = None
        return int(status.group(1)), body

    def gh(path: str):
        status, body = api(path)
        if status != 200:
            raise RuntimeError(f"gh api {path}: {status}")
        return body

    def fetcher(full: str):
        def fetch(sha: str) -> bytes:
            cached = blobs / sha
            if cached.exists() and _git_blob(cached.read_bytes()) != sha:
                cached.unlink()
            if not cached.exists():
                body = gh(f"repos/{full}/git/blobs/{sha}")
                if body.get("encoding") != "base64":
                    raise RuntimeError(f"blob {sha}: encoding {body.get('encoding')}")
                cached.write_bytes(base64.b64decode(body["content"]))
            return cached.read_bytes()
        return fetch

    def git(*a: str) -> bytes:
        r = subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"git {a}: {r.stderr.decode(errors='replace')}")
        return r.stdout

    def local(rev: str) -> tuple[str, dict]:
        """This repository's tree at a commit of this checkout, read through git."""
        sha = git("rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()
        entries = {}
        for row in filter(None, git("ls-tree", "-r", "-z", sha).split(b"\0")):
            meta, _, path = row.partition(b"\t")
            mode, kind, obj = meta.decode().split()
            if kind in ("blob", "commit"):
                entries[path.decode("utf-8")] = Blob(mode, obj, lambda o: git("cat-file", "blob", o))
        return sha, entries

    trees_seen: dict = {}

    def tree_at(full: str, sha: str) -> dict:
        """Every file of a commit's tree, fetched when first read."""
        if (full, sha) not in trees_seen:
            listing = gh(f"repos/{full}/git/trees/{sha}?recursive=1")
            if listing.get("truncated"):
                raise RuntimeError(f"{full}: the tree listing is truncated")
            fetch = fetcher(full)
            trees_seen[(full, sha)] = {e["path"]: Blob(e["mode"], e["sha"], fetch) for e in listing["tree"]
                                       if e["type"] in ("blob", "commit")}
        return dict(trees_seen[(full, sha)])

    lists: dict = {}

    def every_row(path: str) -> list:
        """A list read page by page, down to a short page or page 20."""
        if path not in lists:
            got = []
            for page in range(1, PAGES + 1):
                status, body = api(f"{path}per_page={PAGE}&page={page}")
                if status != 200 or not isinstance(body, list):
                    raise RuntimeError(f"{path}: {status}")
                got += body
                if len(body) < PAGE:
                    break
            lists[path] = got
        return lists[path]

    def paged(path: str, rows_: list, stored: dict) -> None:
        """Store a list as GitHub pages it: 100 rows a page, a short last page, at most 20 pages."""
        for page in range(1, PAGES + 1):
            chunk = rows_[(page - 1) * PAGE: page * PAGE]
            stored[f"{path}per_page={PAGE}&page={page}"] = {"status": 200, "body": chunk}
            if len(chunk) < PAGE:
                return

    singles: dict = {}

    def answers(repo: str, branch: str, sha: str, until: str | None = None) -> dict:
        """The stored answers the comparison of one head asks, the cut lists limited to what was
        published or closed by `until` when given."""
        stored = {}
        for path, kind in wanted(repositories, repo, branch, sha, repo == DOCS):
            if kind is None:
                if path not in singles:
                    status, body = api(path)
                    singles[path] = {"status": status, "body": body}
                stored[path] = singles[path]
            elif kind == "check_runs":
                for page in range(1, PAGES + 1):
                    key = f"{path}per_page={PAGE}&page={page}"
                    if key not in singles:
                        status, body = api(key)
                        singles[key] = {"status": status, "body": body}
                    stored[key] = singles[key]
                    body = singles[key]["body"]
                    if singles[key]["status"] != 200 or not isinstance(body, dict) or len(body.get("check_runs") or []) < PAGE:
                        break
            else:
                got = every_row(path)
                if until is not None:
                    if "/releases?" in path:
                        got = [r for r in got if (r.get("published_at") or r.get("created_at") or "") <= until]
                    elif "/pulls?" in path:
                        got = [p for p in got if (p.get("closed_at") or "") <= until]
                paged(path, got, stored)
        return stored

    repositories = {n: f"{OWNER}/{n}" for n in NAMES}
    budget: dict = {}
    try:
        pins = {a: gh(f"repos/{a}/commits/HEAD")["sha"] for a in ACTIONS}
        constants = {"expression_allow": EXPRESSIONS, "action_allow": pins, "set_two_environments": [],
                     "set_one_workflows": {n: [f"{FOLDER}secret-scan.yml"] for n in NAMES},
                     "set_one_code": {SKILL_REPO: ["verify/", "oracle/"]}, "python": PIN,
                     "script_tools": [], "script_modules": [], "script_expressions": [], "script_env": [],
                     "repositories": repositories, "gate_repository": SKILL_REPO, **fixture}
        plans_path, progress_path = constants["plan"]["plans"], constants["plan"]["progress"]
        rules = Rules.of(constants)
        trees: dict = {}
        for name in NAMES:
            full = repositories[name]
            branch = gh(f"repos/{full}")["default_branch"]
            if name == SKILL_REPO and skill_at:
                sha, files = local(skill_at)
                # GitHub knows no check run of a local commit: its facts are asked at the default branch's tip.
                tips[name] = {"branch": branch, "commit": sha, "read": f"this checkout at {skill_at}", "files": len(files),
                              "facts_at": gh(f"repos/{full}/commits/{branch}")["sha"]}
            else:
                sha = gh(f"repos/{full}/commits/{branch}")["sha"]
                files = tree_at(full, sha)
                tips[name] = {"branch": branch, "commit": sha, "files": len(files)}
            trees[name] = files
        plan_text = text(trees[DOCS][plans_path].data)
        for n in NAMES:
            tips[n].setdefault("facts_at", tips[n]["commit"])
        facts_at = {n: Facts(Stored(answers(n, tips[n]["branch"], tips[n]["facts_at"])), repositories) for n in NAMES}

        # GC1: the real documents read.
        books, mismatched, no_cell, record_only, reasons, matrices, unreadable, empty_matrix = {}, [], set(), set(), {}, {}, [], []
        for name in PRODUCTS:
            for path in sorted(p for p in trees[name] if runbooks.PATH.fullmatch(p)):
                version = path.split("/")[1]
                body = text(trees[name][path].data)
                try:
                    book = runbooks.read(body)
                except Unreadable as e:
                    unreadable.append(f"{name} {version}: {e}")
                    continue
                read_ids = sorted(i for i, _ in book.cells)
                counted = count_cells(body)
                if read_ids != counted:
                    mismatched.append({"runbook": f"{name} {version}", "read": len(read_ids), "counted": len(counted),
                                       "only_read": sorted(set(read_ids) - set(counted))[:10],
                                       "only_counted": sorted(set(counted) - set(read_ids))[:10]})
                if not book.cells:
                    no_cell.add((name, version))
                elif all(not t for t in book.cells.values()):
                    record_only.add((name, version))
                why = runbooks.complete(book, body)
                if why:
                    reasons[(name, version)] = why
                matrices[f"{name} {version}"] = sorted({k[3] for k in book.matrix})
                if any(re.match(r"#{1,6} .*results", line, re.I) for line in body.split("\n")) and not book.matrix:
                    empty_matrix.append(f"{name} {version}")
                books[(name, version)] = len(book.cells)
        progress = text(trees[DOCS][progress_path].data)
        every = split(progress)
        found_tables = tables(every, fenced(every))
        shipped = [t for t in found_tables if [h.lower() for h in t.header[:2]] == ["repo", "released"]]
        states = [t for t in found_tables if [h.lower() for h in t.header[:2]] == ["#", "iteration"]
                  and t.header[-1].lower() == "state"]
        register_found = True
        try:
            compare_plan(plans_path, plan_text, plan_text, facts_at[DOCS], repositories)
        except Unreadable:
            register_found = False
        own_iterations = sum(1 for r in rows(plan_text) if r.cells and r.cells[0].isdigit())
        gate_refusals = {}
        for path in TABLE:
            try:
                derive(path, text(trees[SKILL_REPO][path].data))
            except (Unreadable, KeyError) as e:
                gate_refusals[path] = str(e)
        reason_ok = {f"{n} {v}": any(WHY[(n, v)] in r for r in why) for (n, v), why in reasons.items() if (n, v) in WHY}
        cell("E2E-GC1 the real documents read",
             "every real runbook reads; its cells equal the driver's own count; the runbooks with no cell and with record "
             "cells only are the known ones; exactly the known fourteen give complete reasons, each the known one; the "
             "register and the tracker's tables are found; the plan's rows give its iterations; the gate scripts derive",
             {"runbooks": len(books), "cells": sum(books.values()), "unreadable": unreadable, "mismatched": mismatched,
              "no_cell": sorted(" ".join(k) for k in no_cell), "record_only": sorted(" ".join(k) for k in record_only),
              "incomplete": sorted(" ".join(k) for k in reasons), "reason_named": reason_ok, "matrix_columns": matrices,
              "results_heading_with_no_matrix": empty_matrix,
              "register_found": register_found, "shipped_tables": len(shipped), "state_tables": len(states),
              "iterations": len(iterations(plan_text)), "own_iteration_rows": own_iterations, "gate_refusals": gate_refusals},
             len(books) == 28 and not unreadable and not mismatched and not empty_matrix and no_cell == NO_CELL and record_only == RECORD_ONLY
             and set(reasons) == set(WHY) and all(reason_ok.values()) and register_found and shipped and states
             and len(iterations(plan_text)) == own_iterations and not gate_refusals)

        # GC2: each tree against itself.
        selves, results = {}, {}
        for name in NAMES:
            files = trees[name]
            result = compare(name, files, files, facts_at[name], tips[name]["branch"], tips[name]["facts_at"], constants, LOGIN, None)
            results[name] = result
            flows = {p: f.data for p, f in files.items() if p.startswith(FOLDER) and p.endswith((".yml", ".yaml"))}
            alone = {(w.path, why) for w in tree(name, flows, flows, rules) for why in w.refused}
            found, refusals = check(name, files, files, constants, LOGIN, None)
            closure_alone = set(refusals) | set(found.refused)
            selves[name] = {"lost": len(result.lost), "refused": len(result.refused), "waived": len(result.waived),
                            "owner": len(result.owner),
                            "refused_or_waived_not_5b1": [x for x in result.refused + result.waived if tuple(x) not in alone],
                            "owner_not_5b2": [o for o in result.owner
                                              if not (o[1].startswith("base: ") and (o[0], o[1][6:]) in closure_alone)],
                            "lost_lines": result.lost[:5]}
        cell("E2E-GC2 each tree against itself",
             "each default branch against itself prints no lost line; each refused or waived line is a refusal the "
             "workflow enumerator prints for that tree alone, and each owner line one the closure prints",
             selves, all(not s["lost"] and not s["refused_or_waived_not_5b1"] and not s["owner_not_5b2"] for s in selves.values()))

        # GC3: planted changes on copies of the real trees.
        planted = {}

        def plant(name: str, edits: dict):
            files = dict(trees[name])
            for path, value in edits.items():
                if value is None:
                    files.pop(path, None)
                else:
                    mode = files[path].mode if path in files else "100644"
                    files[path] = File(mode, value.encode("utf-8"))
            return compare(name, trees[name], files, facts_at[name], tips[name]["branch"], tips[name]["facts_at"],
                           constants, LOGIN, None)

        def lost_new(name: str, result) -> list:
            return [x for x in result.lost if x not in results[name].lost]

        def refused_new(name: str, result) -> list:
            return [x for x in result.refused if x not in results[name].refused]

        def edit(name: str, path: str, old: str, new: str) -> str:
            body = text(trees[name][path].data)
            if body.count(old) != 1:
                raise RuntimeError(f"{name} {path}: {old!r} found {body.count(old)} times")
            return body.replace(old, new)

        items = "gates/items.py"
        repo_gates = "gates/repo.py"
        got = plant(SKILL_REPO, {items: edit(SKILL_REPO, items, '"suites", "lint", ', '"suites", ')})
        planted["a gate removed from REQUIRED"] = (lost_new(SKILL_REPO, got), any(x[:3] == ["gate", items, "move"] and "lint" in x
                                                                                 for x in lost_new(SKILL_REPO, got)))
        got = plant(SKILL_REPO, {repo_gates: edit(SKILL_REPO, repo_gates, "NONE = {", 'NONE = {("lint", "vadgr"): "planted",\n        ')})
        planted["NONE given an entry"] = (lost_new(SKILL_REPO, got), ["gate", repo_gates, "not-exempt", "lint", "vadgr"]
                                          in lost_new(SKILL_REPO, got))
        got = plant(SKILL_REPO, {items: edit(SKILL_REPO, items, '"suites", "lint", ', '"suites", "lint", "planted-gate", ')})
        planted["a gate added to REQUIRED"] = (lost_new(SKILL_REPO, got), not lost_new(SKILL_REPO, got))

        ci = FOLDER + "ci.yml"
        body = text(trees["vadgr"][ci].data)
        job_lines = [k for k, line in enumerate(split(body)) if re.fullmatch(r"  [A-Za-z0-9_-]+:\s*", line)]
        doc_lines = split(body)
        jobs_at = next(k for k, line in enumerate(doc_lines) if line.rstrip() == "jobs:")
        names_after = [k for k in job_lines if k > jobs_at]
        last = names_after[-1]
        job = doc_lines[last].strip().rstrip(":")
        cut = "\n".join(doc_lines[:last]) + "\n"
        got = plant("vadgr", {ci: cut})
        planted["a CI job removed from a set two workflow"] = (lost_new("vadgr", got)[:6],
                                                               ["workflow", ci, "job", job] in lost_new("vadgr", got))
        base_flow = ("on: push\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n"
                     "      - run: echo planted\n")
        for label, flow in (("checks: write", base_flow.replace("  contents: read\n", "  checks: write\n")),
                            ("statuses: write", base_flow.replace("  contents: read\n", "  statuses: write\n")),
                            ("no permissions block", base_flow.replace("permissions:\n  contents: read\n", ""))):
            got = plant("vadgr", {FOLDER + "planted.yml": flow})
            hits = [r for r in refused_new("vadgr", got) if r[0] == FOLDER + "planted.yml"]
            planted[f"a set two workflow with {label}"] = (hits, bool(hits))

        # Runbook plants: a row of a table of cells, and an oracle paragraph, each in a complete runbook.
        complete_books = [(n, p) for n in PRODUCTS for p in sorted((q for q in trees[n] if runbooks.PATH.fullmatch(q)), reverse=True)
                          if (n, p.split("/")[1]) not in reasons]
        chosen = None
        for name, path in complete_books:
            body = text(trees[name][path].data)
            every_line = split(body)
            for t in tables(every_line, fenced(every_line)):
                if t.header[0] in ("#", "id") or t.header[0].lower() == "id":
                    if t.rows and any(("expected" in h.lower()) for h in t.header):
                        chosen = (name, path, body, t)
                        break
            if chosen:
                break
        name, path, body, t = chosen
        every_line = split(body)
        row_at, row = t.rows[0]
        ident = row[0]
        removed_row = list(every_line)
        del removed_row[row_at]
        got = plant(name, {path: "\n".join(removed_row) + "\n"})
        planted["a runbook cell removed"] = ({"runbook": path, "lost": lost_new(name, got)[:4]},
                                             ["cell", path, ident, 1] in lost_new(name, got))
        book = runbooks.read(body)
        target = next((k for k, v in book.matrix.items() if not v.replace("*", "").replace("`", "").lstrip(" ").startswith("Not-Needed")), None)
        made = None
        if target is not None:
            for t2 in tables(every_line, fenced(every_line)):
                if t2.header[0] != target[0] or target[3] not in t2.names:
                    continue
                j = t2.names.index(target[3])
                for n, r in t2.rows:
                    if r[0] == target[1]:
                        cells_ = _cells(every_line[n])
                        cells_[j] = "Not-Needed: planted"
                        changed = list(every_line)
                        changed[n] = "| " + " | ".join(cells_) + " |"
                        made = "\n".join(changed) + "\n"
                        break
                if made:
                    break
        got = plant(name, {path: made}) if made else None
        planted["a platform made Not-Needed"] = ({"runbook": path, "entry": target, "lost": lost_new(name, got) if got else None},
                                                 bool(got) and any(x[0] == "matrix" for x in lost_new(name, got)))

        # An oracle paragraph that is its cell's whole oracle run: a label of the oracle kind, its lines up
        # to a blank line, then a blank line and another label, a heading, a cell block or the end.
        label = re.compile(r" *(\*\*)?[A-Za-z][A-Za-z0-9]*( [A-Za-z0-9]+){0,5}(:\*\*|\*\*:|:)")
        oracle_label = re.compile(r" *(\*\*)?(Machine|Oracle|Verdict)( [A-Za-z0-9]+){0,5}(:\*\*|\*\*:|:)")
        spot = None
        for name, path in complete_books:
            body = text(trees[name][path].data)
            every_line = split(body)
            fence = fenced(every_line)
            for k, line in enumerate(every_line):
                if fence[k] or not oracle_label.match(line) or (k and every_line[k - 1].strip()):
                    continue
                e = k
                while e + 1 < len(every_line) and every_line[e + 1].strip() and not fence[e + 1]:
                    e += 1
                after = next((x for x in every_line[e + 1:] if x.strip()), None)
                if every_line[e].rstrip().endswith(".") and (after is None or label.match(after) or after.startswith(("#", "**Cell "))):
                    spot = (name, path, body, every_line, k, e)
                    break
            if spot:
                break
        name, path, body, every_line, k, e = spot
        m = oracle_label.match(every_line[k])
        reworded = list(every_line)
        reworded[k] = every_line[k][:m.end()] + " planted" + every_line[k][m.end():]
        got = plant(name, {path: "\n".join(reworded) + "\n"})
        planted["an oracle reworded"] = ({"runbook": path, "line": k + 1, "lost": lost_new(name, got)},
                                         any(x[0] == "cell" and x[1] == path and x[-1] == "oracle" for x in lost_new(name, got)))
        added = list(every_line)
        added[e] = every_line[e].rstrip() + " A planted sentence."
        got = plant(name, {path: "\n".join(added) + "\n"})
        planted["a sentence added to an oracle"] = ({"runbook": path, "line": e + 1, "lost": lost_new(name, got)},
                                                    not lost_new(name, got))

        policy = constants["policy_documents"][DOCS][0]
        engineering = text(trees[DOCS][policy].data)
        eng_lines = split(engineering)
        drop = next(k for k, line in enumerate(eng_lines) if line.strip() and k > 5 and eng_lines.count(line) == 1)
        got = plant(DOCS, {policy: "\n".join(eng_lines[:drop] + eng_lines[drop + 1:]) + "\n"})
        planted["a line of a policy document deleted"] = (lost_new(DOCS, got),
                                                          ["line", policy, drop + 1, eng_lines[drop]] in lost_new(DOCS, got))
        got = plant(DOCS, {policy: engineering + "A planted line.\n"})
        planted["a line added"] = (lost_new(DOCS, got), not lost_new(DOCS, got))

        plan_lines = split(plan_text)
        first_row = next(r for r in rows(plan_text) if r.cells and r.cells[0].isdigit())
        row_line = next(k for k, line in enumerate(plan_lines) if line.startswith("|") and _cells(line) == list(first_row.cells))
        row_cells = _cells(plan_lines[row_line])
        row_cells[2] = (row_cells[2] + ", `9.9.9`") if row_cells[2] not in ("-", "") else "`9.9.9`"
        changed = list(plan_lines)
        changed[row_line] = "| " + " | ".join(row_cells) + " |"
        got = plant(DOCS, {plans_path: "\n".join(changed) + "\n"})
        planted["a minor added to an iteration row"] = (lost_new(DOCS, got)[:3], any(x[0] == "plan" for x in lost_new(DOCS, got)))

        where = next(k for k, line in enumerate(plan_lines) if line == "## Where each repo is now")
        released_at = next(k for k in range(where, len(plan_lines)) if plan_lines[k].startswith("| Released"))
        header_at = next(k for k in range(where, released_at) if plan_lines[k].startswith("| Status"))
        header = _cells(plan_lines[header_at])
        newest = {}
        for col in header[1:]:
            repo_name = col.replace("`", "").strip()
            newest[repo_name] = facts_at[DOCS].newest(repo_name) if repo_name in repositories else None
        fresh = ["Released"] + [f"`{newest[c.replace('`', '').strip()]}`" if newest[c.replace("`", "").strip()] else "-"
                                for c in header[1:]]
        changed = list(plan_lines)
        changed[released_at] = "| " + " | ".join(fresh) + " |"
        got = plant(DOCS, {plans_path: "\n".join(changed) + "\n"})
        register_refusals = [r for r in got.refused if "version register" in r[1]]
        planted["Released set to each newest tag"] = ({"cells": fresh, "refused": register_refusals}, not register_refusals)
        wrong = list(fresh)
        wrong[1] = "`0.99.0`"
        changed[released_at] = "| " + " | ".join(wrong) + " |"
        got = plant(DOCS, {plans_path: "\n".join(changed) + "\n"})
        register_refusals = [r for r in got.refused if "version register" in r[1]]
        planted["Released set to 0.99.0"] = (register_refusals, any("`0.99.0`" in r[1] for r in register_refusals))
        cell("E2E-GC3 the planted changes",
             "each planted weakening is lost, each planted addition loses nothing, each planted workflow breaking its set's "
             "rules is refused, the register set to each newest release passes and to 0.99.0 is refused",
             {k: {"observed": v[0], "as_expected": v[1]} for k, v in planted.items()},
             len(planted) == 16 and all(v[1] for v in planted.values()))

        # GC4: the merged history.
        histories, failures = {}, []

        def iteration_lines(body: str) -> list:
            """The driver's own reading of the plan's iteration rows: each line that starts with | under
            an iterations heading, outside a code fence, with the heading it lies under."""
            out_, inside, under, fence_ = [], False, None, False
            for line in body.split("\n"):
                if _FENCE.match(line):
                    fence_ = not fence_
                    continue
                if fence_:
                    continue
                if line.startswith("#"):
                    inside = line.strip() == _IN_PHASE
                    under = line if line.startswith("## ") else under
                elif inside and line.startswith("|"):
                    out_.append((under, line.strip()))
            return out_

        def released_lines(body: str) -> list:
            return [line.strip() for line in body.split("\n") if line.startswith("| Released")]

        def one_pr(name: str, full: str, number, sha: str, merged_at: str, parent: str | None = None) -> dict:
            parent = parent or gh(f"repos/{full}/commits/{sha}")["parents"][0]["sha"]
            before, after = tree_at(full, parent), tree_at(full, sha)
            facts = Facts(Stored(answers(name, tips[name]["branch"], sha, until=merged_at)), repositories)
            result = compare(name, before, after, facts, tips[name]["branch"], sha, constants, LOGIN, None)
            entry = {"number": number, "lost": len(result.lost), "refused": len(result.refused),
                     "owner": len(result.owner), "waived": len(result.waived)}
            if name == DOCS and plans_path in before and plans_path in after and before[plans_path] != after[plans_path]:
                was, now = text(before[plans_path].data), text(after[plans_path].data)
                entry["iteration_rows_changed"] = iteration_lines(was) != iteration_lines(now)
                entry["plan_lost"] = any(x[0] == "plan" for x in result.lost)
                entry["released_changed"] = released_lines(was) != released_lines(now)
                entry["register_refused"] = [r for r in result.refused if "version register" in r[1]]
                # A base plan the comparison cannot read is the owner's, and nothing of it is compared.
                entry["plan_base_unreadable"] = [o[1] for o in result.owner if o[0] == plans_path and o[1].startswith("base: ")]
            return entry

        for name in [DOCS, SKILL_REPO, *PRODUCTS]:
            full = repositories[name]
            closed = gh(f"repos/{full}/pulls?state=closed&sort=updated&direction=desc&per_page=100")
            merged = sorted((p for p in closed if p.get("merged_at") and p.get("merge_commit_sha")),
                            key=lambda p: p["merged_at"], reverse=True)[:history]
            seen = []
            for pr in merged:
                try:
                    seen.append(one_pr(name, full, pr["number"], pr["merge_commit_sha"], pr["merged_at"]))
                except Exception as e:  # noqa: BLE001 - the driver records every failure as observed
                    failures.append(f"{name} #{pr['number']}: {type(e).__name__}: {e}"[:300])
            histories[name] = {"merged_read": len(merged), "compared": len(seen), "results": seen}

        # Further back in the documents: commits of the default branch that change the plan, newest first,
        # until three change an iteration row and three change Released, or 1500 calls are spent.
        full = repositories[DOCS]
        deeper: dict = {"examined": 0, "rows": [], "released": [], "unreadable_base": [], "ended": None}
        recent = {e["number"] for e in histories[DOCS]["results"]}
        spent_from = calls["api"]

        def plan_at(sha: str) -> str | None:
            """The plan's text at a commit, or None before the plan existed."""
            status, body = api(f"repos/{full}/contents/{plans_path}?ref={sha}")
            if status == 404:
                return None
            if status != 200:
                raise RuntimeError(f"the plan at {sha}: {status}")
            cached = blobs / body["sha"]
            if not cached.exists() and body.get("encoding") == "base64" and body.get("content"):
                cached.write_bytes(base64.b64decode(body["content"]))
            return text(fetcher(full)(body["sha"]))

        page = 1
        while deeper["ended"] is None:
            listing = gh(f"repos/{full}/commits?path={plans_path}&sha={tips[DOCS]['branch']}&per_page=100&page={page}")
            if not listing:
                deeper["ended"] = "no older commit changes the plan"
                break
            for c in listing:
                if len(deeper["rows"]) >= 3 and len(deeper["released"]) >= 3:
                    deeper["ended"] = "three of each found"
                    break
                if calls["api"] - spent_from >= 1500:
                    deeper["ended"] = "the budget of 1500 calls is spent"
                    break
                number = re.search(r"\(#(\d+)\)\s*$", c["commit"]["message"].split("\n")[0])
                number = int(number.group(1)) if number else None
                if number in recent or not c["parents"]:
                    continue
                deeper["examined"] += 1
                parent = c["parents"][0]["sha"]
                was, now = plan_at(parent), plan_at(c["sha"])
                if was is None or now is None:
                    continue
                rows_changed = iteration_lines(was) != iteration_lines(now)
                released_changed = released_lines(was) != released_lines(now)
                if not ((rows_changed and len(deeper["rows"]) < 3) or (released_changed and len(deeper["released"]) < 3)):
                    continue
                try:
                    entry = one_pr(DOCS, full, number, c["sha"], c["commit"]["committer"]["date"], parent)
                except Exception as e:  # noqa: BLE001 - the driver records every failure as observed
                    failures.append(f"{DOCS} #{number}: {type(e).__name__}: {e}"[:300])
                    continue
                if entry.get("plan_base_unreadable"):
                    deeper["unreadable_base"].append(entry)
                    continue
                if entry.get("iteration_rows_changed") and len(deeper["rows"]) < 3:
                    deeper["rows"].append(entry)
                if entry.get("released_changed") and len(deeper["released"]) < 3:
                    deeper["released"].append(entry)
            page += 1
        deeper["calls"] = calls["api"] - spent_from
        deeper["found"] = {"iteration_rows": [e["number"] for e in deeper["rows"]],
                           "released": [e["number"] for e in deeper["released"]],
                           "unreadable_base": [e["number"] for e in deeper["unreadable_base"]]}
        every_entry = [e for h in histories.values() for e in h["results"]] + deeper["rows"] + deeper["released"]
        readable = [e for e in every_entry if not e.get("plan_base_unreadable")]
        plan_ok = all(e.get("plan_lost") for e in readable if e.get("iteration_rows_changed"))
        register_ok = all(not e.get("register_refused") for e in readable if e.get("released_changed"))
        deeper["found_enough"] = len(deeper["rows"]) >= 3 and len(deeper["released"]) >= 3
        cell("E2E-GC4 the merged history",
             f"the last {history} merged pull requests of the documents, this repository and each product, and older pull "
             "requests of the documents up to three that change an iteration row and three that change Released, each "
             "compared base to merge commit with the facts limited to that time; on a base plan the comparison reads, "
             "every change of an iteration row is lost, and every change of Released to a published release is not "
             "refused; a base plan it cannot read is an owner line",
             {"history": histories, "deeper": deeper, "failures": failures, "plan_rows_ok": plan_ok, "register_ok": register_ok},
             not failures and plan_ok and register_ok and all(h["compared"] == min(history, h["merged_read"]) for h in histories.values()))

        # GC5: the required checks.
        required = {}
        for name in NAMES:
            need = facts_at[name].required(name, tips[name]["branch"])
            ran = facts_at[name].ran(name, tips[name]["facts_at"])
            required[name] = {"contexts": len(need), "apps": sorted({str(a) for _, a in need}),
                              "without_run": [c for c, a in need if not any(n == c and (a is None or x == a) for n, x in ran)]}
        cell("E2E-GC5 the required checks",
             "vadgr requires 15 contexts with app 15368, each with a check run on its tip; the four others require none",
             required, required["vadgr"]["contexts"] == 15 and required["vadgr"]["apps"] == ["15368"]
             and not required["vadgr"]["without_run"] and all(required[n]["contexts"] == 0 for n in NAMES if n != "vadgr"))

        # GC6: the command on a real pair, this repository's newest merged pull request.
        full = repositories[SKILL_REPO]
        newest_pr = next(p for p in gh(f"repos/{full}/pulls?state=closed&sort=updated&direction=desc&per_page=30")
                         if p.get("merged_at"))
        sha = newest_pr["merge_commit_sha"]
        parent = gh(f"repos/{full}/commits/{sha}")["parents"][0]["sha"]
        before, after = tree_at(full, parent), tree_at(full, sha)
        stored = answers(SKILL_REPO, tips[SKILL_REPO]["branch"], sha)
        library = compare(SKILL_REPO, before, after, Facts(Stored(stored), repositories), tips[SKILL_REPO]["branch"], sha,
                          constants, LOGIN, None)
        store = work / "store"
        store.mkdir()
        for label, files in (("base", before), ("head", after)):
            manifest = {}
            for p, f in files.items():
                if f.mode == "160000":
                    continue
                digest = hashlib.sha256(f.data).hexdigest()
                (store / digest).write_bytes(f.data)
                manifest[p] = {"mode": f.mode, "sha256": digest}
            (work / f"{label}.json").write_bytes(json.dumps(manifest).encode("utf-8"))
        (work / "constants.json").write_bytes(json.dumps(constants).encode("utf-8"))
        (work / "errors.json").write_bytes(b"null")
        (work / "answers.json").write_bytes(json.dumps(stored).encode("utf-8"))
        run = subprocess.run([sys.executable, "-B", "-m", "verify.compare", "--repo", SKILL_REPO, "--branch", tips[SKILL_REPO]["branch"],
                              "--head", sha, "--manifest", str(work / "head.json"), "--base-manifest", str(work / "base.json"),
                              "--store", str(store), "--constants", str(work / "constants.json"), "--login", LOGIN,
                              "--base-errors", str(work / "errors.json"), "--answers", str(work / "answers.json")],
                             cwd=SKILL, capture_output=True, timeout=1800)
        printed = run.stdout.decode("utf-8").splitlines()
        expected = lines(library)
        exit_expected = 1 if library.lost or library.refused or library.owner else 0
        cell("E2E-GC6 the command on a real pair",
             "the command over the manifests of a real pull request's base and head prints the library's lines and exits "
             "as they say",
             {"pull_request": newest_pr["number"], "lines": len(printed), "same": printed == expected, "exit": run.returncode,
              "exit_expected": exit_expected, "stderr": run.stderr.decode("utf-8", "replace")[-300:]},
             printed == expected and run.returncode == exit_expected)
        budget = gh("rate_limit")["resources"]["core"]
    finally:
        remove_tree(work)
        removed = not work.exists()
        results_out = {"run": run_id, "skill_head": commit, "dirty": dirty, "tips": tips, "api_calls": calls["api"],
                       "api_remaining": budget.get("remaining"), "cells": cells, "removed": removed}
        (out / "cells.json").write_bytes((json.dumps(results_out, indent=2, default=str) + "\n").encode("utf-8"))
    print(f"{run_id} {'removed' if removed else 'NOT removed'} api {calls['api']}")
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and removed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="the owner's constants that name documents")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--skill-at", help="read this repository's tip at a commit of this checkout")
    parser.add_argument("--history", type=int, default=20)
    args = parser.parse_args()
    owner = json.loads(args.fixture.read_bytes().decode("utf-8"))
    missing = {"policy_documents", "decision_register", "plan", "workflow_migration"} - set(owner)
    if missing:
        sys.exit(f"the fixture lacks {sorted(missing)}")
    sys.exit(main(args.evidence, owner, args.cache, args.skill_at, args.history))
