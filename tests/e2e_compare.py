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
from verify.cells import blob  # noqa: E402
from verify.closure import File, check  # noqa: E402
from verify.compare import compare, lines  # noqa: E402
from verify.documents import Unreadable, compare_plan, fenced, tables, text  # noqa: E402
from verify.documents import lines as split  # noqa: E402
from verify.facts import Facts, Stored, wanted  # noqa: E402
from verify.registries import TABLE, derive  # noqa: E402
from verify.workflows import Rules, tree  # noqa: E402
from verify.workflows import read as read_workflow  # noqa: E402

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
            return (self.mode, self.sha) == (other.mode, other.blob)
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


_PLATFORMS = {"wsl", "linux", "windows", "macos", "android", "ios", "windows native", "native windows", "native linux"}


def _fences(every: list[str]) -> list[bool]:
    inside, fence = False, []
    for line in every:
        f = _FENCE.match(line) is not None
        fence.append(inside or f)
        inside = inside != f
    return fence


def _own_tables(every: list[str], fence: list[bool]) -> list[tuple[int, list[str], list[tuple[int, list[str]]]]]:
    """Each table by the driver's own patterns: its header line, its header cells, and each row with
    its cells fitted to the header."""
    out, k = [], 0
    while k < len(every):
        if fence[k] or not every[k].lstrip(" ").startswith("|"):
            k += 1
            continue
        end = k
        while end < len(every) and not fence[end] and every[end].lstrip(" ").startswith("|"):
            end += 1
        header = _cells(every[k])
        if end - k >= 2 and header and len(_cells(every[k + 1])) == len(header) and _DELIM.fullmatch(every[k + 1].strip()) \
                and all("-" in c for c in _cells(every[k + 1])):
            fitted = [(n, (_cells(every[n]) + [""] * len(header))[:len(header)]) for n in range(k + 2, end)]
            out.append((k, header, fitted))
        k = end
    return out


def _headed_by_id(header: list[str]) -> bool:
    return header[0] == "#" or header[0].lower() == "id"


def own_cells(body: str) -> tuple[list, set]:
    """A runbook's cells by the driver's own patterns, in file order: (id, n, form) for each, n counting
    earlier cells of the same id; and the keys of the record cells, rows of tables headed # or id with
    no expected, oracle or verdict column."""
    every = body.replace("\r\n", "\n").split("\n")
    fence = _fences(every)
    found, starts, record_rows = [], set(), set()
    for k, header, rows_ in _own_tables(every, fence):
        if _headed_by_id(header):
            kinds = any(w in h.lower() for h in header for w in ("expected", "oracle", "verdict"))
            for n, row in rows_:
                found.append((n, row[0], "row"))
                starts.add(n)
                if not kinds:
                    record_rows.add(n)
    for k, line in enumerate(every):
        m = _BLOCK.match(line)
        if not fence[k] and m:
            found.append((k, m.group(1), "block"))
            starts.add(k)
    for k, line in enumerate(every):
        m = _HEAD.match(line)
        if fence[k] or not m or not re.search(r"\d", m.group(2)):
            continue
        starts.add(k)
    for k, line in enumerate(every):
        m = _HEAD.match(line)
        if fence[k] or not m or not re.search(r"\d", m.group(2)):
            continue
        level, n, kind = len(m.group(1)), k + 1, False
        while n < len(every):
            h = _HEADING.match(every[n])
            if not fence[n] and (n in starts or (h and len(h.group(1)) <= level)):
                break
            if not fence[n] and _KIND.match(every[n]) and (n == k + 1 or every[n - 1].strip() == ""
                                                             or _HEADING.match(every[n - 1]) or fence[n - 1]
                                                             or every[n - 1].lstrip(" ").startswith("|")):
                kind = True
            n += 1
        if kind:
            found.append((k, m.group(2), "heading"))
    seen, cells_, records = {}, [], set()
    for line, ident, form in sorted(found):
        seen[ident] = seen.get(ident, 0) + 1
        cells_.append((ident, seen[ident], form))
        if line in record_rows:
            records.add((ident, seen[ident]))
    return cells_, records


def own_matrix(body: str) -> set:
    """The platform entries by the driver's own patterns, as (table, row, column): every column after the
    first of each table in a results section that is not headed # or id, and each platform column of a
    table headed # or id."""
    every = body.replace("\r\n", "\n").split("\n")
    fence = _fences(every)
    levels = {k: len(m.group(1)) for k, line in enumerate(every) if not fence[k] and (m := _HEADING.match(line))}
    inside = [False] * len(every)
    for k, level in levels.items():
        if "results" in every[k].lower():
            end = next((j for j in sorted(levels) if j > k and levels[j] <= level), len(every))
            for j in range(k, end):
                inside[j] = True
    out = set()
    for k, header, rows_ in _own_tables(every, fence):
        if _headed_by_id(header):
            for j, h in enumerate(header):
                if h.replace("*", "").replace("`", "").strip().lower() in _PLATFORMS:
                    out |= {(header[0], row[0], h) for _, row in rows_}
        elif inside[k]:
            out |= {(header[0], row[0], h) for _, row in rows_ for h in header[1:]}
    return out


def iteration_lines(body: str) -> list:
    """The plan's iteration rows by the driver's own patterns: each line that starts with | under an
    iterations heading, outside a code fence, with the second-level heading it lies under."""
    out, inside, under, fence = [], False, None, False
    for line in body.replace("\r\n", "\n").split("\n"):
        if _FENCE.match(line):
            fence = not fence
            continue
        if fence:
            continue
        if line.startswith("#"):
            inside = line.strip() == _IN_PHASE
            under = line if line.startswith("## ") else under
        elif inside and line.startswith("|"):
            out.append((under, line.strip()))
    return out


def own_register_missing(body: str) -> bool:
    """Whether a plan lacks the version register, by the driver's own reading: no section from the line
    `## Where each repo is now` to the next line that starts `## ` or `# `, outside a code fence, holding
    a table whose header's first cell is `Status`."""
    every = body.replace("\r\n", "\n").split("\n")
    fence = _fences(every)
    start = next((k for k, line in enumerate(every) if not fence[k] and line == "## Where each repo is now"), None)
    if start is None:
        return True
    end = next((k for k in range(start + 1, len(every)) if not fence[k] and every[k].startswith(("## ", "# "))), len(every))
    return not any(k > start and header[0] == "Status" for k, header, _ in _own_tables(every[:end], fence[:end]))


def released_lines(body: str) -> list:
    return [line.strip() for line in body.replace("\r\n", "\n").split("\n") if line.startswith("| Released")]


def _version(tag: str):
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(int(x) for x in m.groups()) if m else None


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

    def own_newest(repo: str, until: str | None = None) -> str | None:
        """The newest release by the driver's own reading: the greatest version, by number, of a tag that
        has a release which is neither a draft nor a prerelease, published by `until` when given."""
        full = repositories[repo]
        releases, tags = every_row(f"repos/{full}/releases?"), every_row(f"repos/{full}/tags?")
        if len(releases) >= PAGE * PAGES or len(tags) >= PAGE * PAGES:
            raise RuntimeError(f"{repo}: a list longer than the pages read")
        named = {t_.get("name") for t_ in tags}
        found = [_version(r.get("tag_name")) for r in releases
                 if r.get("draft") is False and r.get("prerelease") is False and r.get("tag_name") in named
                 and _version(r.get("tag_name")) and (until is None or (r.get("published_at") or "") <= until)]
        return ".".join(map(str, max(found))) if found else None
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
        books, mismatched, no_cell, record_only, reasons, matrices, unreadable, matrix_differs = {}, [], set(), set(), {}, {}, [], []
        paths_read = [(n, p) for n in PRODUCTS for p in sorted(q for q in trees[n] if runbooks.PATH.fullmatch(q))]
        for name, path in paths_read:
            version = path.split("/")[1]
            body = text(trees[name][path].data)
            try:
                book = runbooks.read(body)
            except Unreadable as e:
                unreadable.append(f"{name} {version}: {e}")
                continue
            own, own_records = own_cells(body)
            # A record cell has no text of either kind; every other row of a table of cells has one.
            read_records = {key for key in book.cells if key in own_records and book.cells[key] == {}}
            rows_without_kind = [(i, n) for i, n, form in own if form == "row" and (i, n) not in own_records
                                 and not book.cells.get((i, n))]
            if sorted(book.cells) != sorted((i, n) for i, n, _ in own) or read_records != own_records or rows_without_kind:
                mismatched.append({"runbook": f"{name} {version}", "read": len(book.cells), "counted": len(own),
                                   "only_read": sorted(set(book.cells) - {(i, n) for i, n, _ in own})[:10],
                                   "only_counted": sorted({(i, n) for i, n, _ in own} - set(book.cells))[:10],
                                   "records_read": len(read_records), "records_counted": len(own_records),
                                   "rows_without_kind": rows_without_kind[:5]})
            forms = {}
            for _, _, form in own:
                forms[form] = forms.get(form, 0) + 1
            if not book.cells:
                no_cell.add((name, version))
            elif set(book.cells) == own_records:
                record_only.add((name, version))
            why = runbooks.complete(book, body)
            if why:
                reasons[(name, version)] = why
            read_matrix = {(k[0], k[1], re.sub(r" \(\d+\)$", "", k[3])) for k in book.matrix}
            mine = own_matrix(body)
            if read_matrix != mine:
                matrix_differs.append({"runbook": f"{name} {version}", "only_read": sorted(read_matrix - mine)[:5],
                                       "only_counted": sorted(mine - read_matrix)[:5]})
            matrices[f"{name} {version}"] = {"entries": len(book.matrix), "columns": sorted({k[3] for k in book.matrix})}
            books[(name, version)] = {"cells": len(book.cells), "forms": forms, "records": len(own_records)}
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
        own_iterations = sum(1 for _, line in iteration_lines(plan_text) if _cells(line) and _cells(line)[0].isdigit())
        gate_refusals = {}
        for path in TABLE:
            try:
                derive(path, text(trees[SKILL_REPO][path].data))
            except (Unreadable, KeyError) as e:
                gate_refusals[path] = str(e)
        reason_ok = {f"{n} {v}": any(WHY[(n, v)] in r for r in why) for (n, v), why in reasons.items() if (n, v) in WHY}
        cell("E2E-GC1 the real documents read",
             "every real runbook reads; its cells by id, number and record equal the driver's own count; its matrix "
             "equals the driver's own parse of its results and platform columns; the runbooks with no cell and with "
             "record cells only are the known ones; exactly the known fourteen give complete reasons, each the known "
             "one; the register and the tracker's tables are found; the plan's iterations equal the driver's own rows; "
             "the gate scripts derive",
             {"runbooks_in_trees": len(paths_read), "runbooks": len(books), "cells": sum(b["cells"] for b in books.values()),
              "per_runbook": {" ".join(k): v for k, v in books.items()}, "unreadable": unreadable, "mismatched": mismatched,
              "matrix_differs": matrix_differs, "no_cell": sorted(" ".join(k) for k in no_cell),
              "record_only": sorted(" ".join(k) for k in record_only), "incomplete": sorted(" ".join(k) for k in reasons),
              "reason_named": reason_ok, "matrix": matrices, "register_found": register_found,
              "shipped_tables": len(shipped), "state_tables": len(states), "iterations": len(iterations(plan_text)),
              "own_iteration_rows": own_iterations, "gate_refusals": gate_refusals},
             len(paths_read) > 0 and len(books) == len(paths_read) and not unreadable and not mismatched and not matrix_differs
             and no_cell == NO_CELL and record_only == RECORD_ONLY and set(reasons) == set(WHY) and all(reason_ok.values())
             and register_found and shipped and states and len(iterations(plan_text)) == own_iterations and not gate_refusals)

        # GC2: each tree against itself.
        selves, results = {}, {}
        for name in NAMES:
            files = trees[name]
            result = compare(name, files, files, facts_at[name], tips[name]["branch"], tips[name]["facts_at"], constants, LOGIN, None)
            results[name] = result
            flows = {p: f.data for p, f in files.items() if p.startswith(FOLDER) and p.endswith((".yml", ".yaml"))}
            workflows = tree(name, flows, flows, rules)
            refused_files = {w.path for w in workflows if w.refused}
            # The migration rule, by the driver: an untouched refused file waits while an entry of the repository
            # names a file of the tree that is refused.
            unspent = [e for e in constants["workflow_migration"].get(name, []) if e in refused_files]
            expect_refused = set() if unspent else {(w.path, why) for w in workflows for why in w.refused}
            expect_waived = {(w.path, why) for w in workflows for why in w.refused} if unspent else set()
            found, refusals = check(name, files, files, constants, LOGIN, None)
            expect_owner = {(p, f"base: {why}") for p, why in set(refusals) | set(found.refused)}
            printed_owner = {tuple(o) for o in result.owner}
            printed_refused, printed_waived = {tuple(x) for x in result.refused}, {tuple(x) for x in result.waived}
            selves[name] = {"lost": len(result.lost), "refused": len(result.refused), "waived": len(result.waived),
                            "owner": len(result.owner), "unspent_entries": unspent,
                            "refused_differs": sorted(printed_refused ^ expect_refused)[:5],
                            "waived_differs": sorted(printed_waived ^ expect_waived)[:5],
                            "owner_differs": sorted(printed_owner ^ expect_owner)[:5], "lost_lines": result.lost[:5]}
        cell("E2E-GC2 each tree against itself",
             "each default branch against itself prints no lost line; its refused and waived lines equal the workflow "
             "enumerator's refusals of that tree split by the migration rule, and its owner lines equal the closure's "
             "refusals of that tree",
             selves, all(not s["lost"] and not s["refused_differs"] and not s["waived_differs"] and not s["owner_differs"]
                         for s in selves.values()))

        # GC3: planted changes on copies of the real trees.
        planted = {}

        def edited(name: str, edits: dict) -> dict:
            files = dict(trees[name])
            for path, value in edits.items():
                if value is None:
                    files.pop(path, None)
                else:
                    mode = files[path].mode if path in files else "100644"
                    files[path] = File(mode, value.encode("utf-8"), blob(value.encode("utf-8")))
            return files

        def plant(name: str, edits: dict, base_edits: dict | None = None):
            return compare(name, edited(name, base_edits or {}), edited(name, edits), facts_at[name], tips[name]["branch"],
                           tips[name]["facts_at"], constants, LOGIN, None)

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
        planted_path = FOLDER + "planted.yml"
        got = plant("vadgr", {planted_path: base_flow})
        control = [r for r in refused_new("vadgr", got) if r[0] == planted_path]
        planted["the planted workflow unchanged, refused for nothing, and set two"] = (
            {"refused": control, "set": read_workflow("vadgr", planted_path, base_flow, None, rules).set},
            not control and read_workflow("vadgr", planted_path, base_flow, None, rules).set == 2)
        for label, flow in (("checks: write", base_flow.replace("  contents: read\n", "  checks: write\n")),
                            ("statuses: write", base_flow.replace("  contents: read\n", "  statuses: write\n")),
                            ("no permissions block", base_flow.replace("permissions:\n  contents: read\n", ""))):
            got = plant("vadgr", {planted_path: flow})
            hits = [r for r in refused_new("vadgr", got) if r[0] == planted_path]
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

        for policy in sorted(p for p in constants["policy_documents"].get(DOCS, []) if p in trees[DOCS]):
            document = text(trees[DOCS][policy].data)
            document_lines = split(document)
            drop = next(k for k, line in enumerate(document_lines) if line.strip() and document_lines.count(line) == 1)
            got = plant(DOCS, {policy: "\n".join(document_lines[:drop] + document_lines[drop + 1:]) + "\n"})
            planted[f"a line of {policy} deleted"] = (lost_new(DOCS, got),
                                                      ["line", policy, drop + 1, document_lines[drop]] in lost_new(DOCS, got))
            got = plant(DOCS, {policy: document + "A planted line.\n"})
            planted[f"a line added to {policy}"] = (lost_new(DOCS, got), not lost_new(DOCS, got))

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
        columns = [c.replace("`", "").strip() for c in header[1:]]
        newest = {c: own_newest(c) for c in columns if c in repositories}
        older = ["Released"] + ["-" for _ in columns]
        fresh = ["Released"] + [f"`{newest[c]}`" if newest.get(c) else "-" for c in columns]

        def with_released(cells_: list) -> str:
            changed_ = list(plan_lines)
            changed_[released_at] = "| " + " | ".join(cells_) + " |"
            return "\n".join(changed_) + "\n"

        real = _cells(plan_lines[released_at])
        got = plant(DOCS, {plans_path: with_released(fresh)}, {plans_path: with_released(older)})
        register_refusals = [r for r in got.refused if "version register" in r[1]]
        changed_columns = [c for c, a, b in zip(columns, older[1:], fresh[1:]) if a != b]
        planted["Released moved from older to each newest release"] = (
            {"base": older, "head": fresh, "real": real, "changed": changed_columns, "newest": newest,
             "refused": register_refusals, "lost": got.lost},
            bool(changed_columns) and fresh != older and not register_refusals and not got.lost)
        wrong = list(fresh)
        wrong[1 + columns.index("vadgr")] = "`0.99.0`"
        got = plant(DOCS, {plans_path: with_released(wrong)}, {plans_path: with_released(older)})
        register_refusals = [r for r in got.refused if "version register" in r[1]]
        expected_refusal = [plans_path, f"the version register names `0.99.0` for vadgr, and its newest release is {newest['vadgr']}"]
        planted["Released moved to 0.99.0"] = ({"refused": register_refusals, "expected": expected_refusal},
                                               expected_refusal in register_refusals)
        cell("E2E-GC3 the planted changes",
             "each planted weakening is lost, each planted addition loses nothing, each planted workflow breaking its set's "
             "rules is refused, the register set to each newest release passes and to 0.99.0 is refused",
             {k: {"observed": v[0], "as_expected": v[1]} for k, v in planted.items()},
             len(planted) >= 16 and all(v[1] for v in planted.values()))

        # GC4: the merged history.
        histories, failures = {}, []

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
                entry["own_register_missing"] = own_register_missing(was)
                entry["verdict_matches"] = entry["own_register_missing"] == bool(entry["plan_base_unreadable"])
                if entry["released_changed"] and not entry["plan_base_unreadable"]:
                    # The driver's own expectation: each changed cell of a repository names its newest release
                    # published by the merge, or `-` when it has none, and any other column holds `-`.
                    old_row, new_row = (_cells(released_lines(b)[0]) if released_lines(b) else [] for b in (was, now))
                    head_line = next((line for line in now.split("\n") if line.startswith("| Status")), "")
                    cols = [c.replace("`", "").strip() for c in _cells(head_line)[1:]]
                    wrong = []
                    for j, col in enumerate(cols, start=1):
                        cell_ = new_row[j] if j < len(new_row) else ""
                        if j < len(old_row) and old_row[j] == cell_:
                            continue
                        want = own_newest(col, merged_at) if col in repositories else None
                        if cell_ != (f"`{want}`" if want else "-"):
                            wrong.append({"column": col, "cell": cell_, "newest": want})
                    entry["register_expected_refused"] = wrong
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

        # The whole documents history: every commit of the default branch that changes the plan, newest first,
        # back to the commit that creates it, within 1500 calls.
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

        page, created = 1, None
        while deeper["ended"] is None:
            listing = gh(f"repos/{full}/commits?path={plans_path}&sha={tips[DOCS]['branch']}&per_page=100&page={page}")
            if not listing:
                deeper["ended"] = "the history ended before a commit that creates the plan"
                break
            for c in listing:
                if calls["api"] - spent_from >= 1500:
                    deeper["ended"] = "the budget of 1500 calls is spent"
                    break
                number = re.search(r"\(#(\d+)\)\s*$", c["commit"]["message"].split("\n")[0])
                number = int(number.group(1)) if number else None
                if number in recent:
                    continue
                deeper["examined"] += 1
                parent = c["parents"][0]["sha"] if c["parents"] else None
                was, now = (plan_at(parent) if parent else None), plan_at(c["sha"])
                if now is None:
                    continue        # a commit that deletes the plan
                if was is None:
                    created = {"sha": c["sha"], "number": number}
                    deeper["ended"] = "the commit that creates the plan was reached"
                    break
                if iteration_lines(was) == iteration_lines(now) and released_lines(was) == released_lines(now):
                    continue
                try:
                    entry = one_pr(DOCS, full, number, c["sha"], c["commit"]["committer"]["date"], parent)
                except Exception as e:  # noqa: BLE001 - the driver records every failure as observed
                    failures.append(f"{DOCS} #{number}: {type(e).__name__}: {e}"[:300])
                    continue
                if entry.get("plan_base_unreadable"):
                    deeper["unreadable_base"].append(entry)
                    continue
                if entry.get("iteration_rows_changed"):
                    deeper["rows"].append(entry)
                if entry.get("released_changed"):
                    deeper["released"].append(entry)
            page += 1
        deeper["calls"] = calls["api"] - spent_from
        deeper["created_by"] = created
        deeper["found"] = {"iteration_rows": [e["number"] for e in deeper["rows"]],
                           "released": [e["number"] for e in deeper["released"]],
                           "unreadable_base": [e["number"] for e in deeper["unreadable_base"]]}
        every_entry = [e for h in histories.values() for e in h["results"]] + deeper["rows"] + deeper["released"]
        every_entry += deeper["unreadable_base"]
        plan_changes = [e for e in every_entry if "own_register_missing" in e]
        verdict_mismatches = [e["number"] for e in plan_changes if not e["verdict_matches"]]
        readable = [e for e in every_entry if not e.get("plan_base_unreadable")]
        plan_ok = all(e.get("plan_lost") for e in readable if e.get("iteration_rows_changed"))
        register_ok = all(bool(e.get("register_refused")) == bool(e.get("register_expected_refused"))
                          for e in readable if e.get("released_changed"))
        unreadable_ok = not verdict_mismatches and all(e["own_register_missing"] for e in deeper["unreadable_base"])
        reached = deeper["ended"] == "the commit that creates the plan was reached"
        cell("E2E-GC4 the merged history",
             f"the last {history} merged pull requests of the documents, this repository and each product, and every "
             "commit that changes the plan back to the one that creates it, each compared base to merge commit with "
             "the facts limited to that time; on a base plan the comparison reads, every change of an iteration row is "
             "lost, and a change of Released is refused exactly when the driver's own newest release disagrees; a base "
             "plan it cannot read, by the driver's own reading of each base, is exactly an owner line",
             {"history": histories, "deeper": deeper, "failures": failures, "plan_rows_ok": plan_ok,
              "register_ok": register_ok, "unreadable_ok": unreadable_ok, "reached_the_start": reached,
              "plan_changes": len(plan_changes), "own_unreadable": sum(1 for e in plan_changes if e["own_register_missing"]),
              "verdict_mismatches": verdict_mismatches},
             not failures and plan_ok and register_ok and unreadable_ok and reached and deeper["rows"] and deeper["released"]
             and all(h["compared"] == min(history, h["merged_read"]) for h in histories.values()))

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
