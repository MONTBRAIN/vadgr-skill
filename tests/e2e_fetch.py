"""Live e2e of the fetch job: one real run of `verify.fetch.fetch` against the real repositories,
GET only, through `verify.api.get` with the token in `GH_TOKEN`. Nothing is written on GitHub. The
store holds private bodies, so it lives in a folder the driver removes, and the evidence keeps only
hashes, counts and sizes.

    VADGR_E2E_FETCH=1 python tests/e2e_fetch.py --evidence <dir> --fixture <file> [--home <dir>]
                      [--unit-requests N] [--units-for-s S]

It does nothing and exits 0 unless `VADGR_E2E_FETCH` is 1 and `GH_TOKEN` is set. `--fixture` is a JSON
file with `files`, the owner's files that the control branch does not hold yet, by their path, each
given in place of the branch's own and served by its git blob id; and optionally `pull`, one real
open pull request as `{"repo": "owner/name", "number": n}`, whose author the driver rewrites, in
that repository's open list only, to the fixture's synthetic machine account, so the full set of
rows runs; and optionally `ledger`, synthetic records files
by their path, which stand in for the ledger branch only while the real one answers 404, under the
ids git computes. The results mark what stood in. A failed run still writes its results, with F1
failed, its reason without the fixture's logins, its request count and its time. `--home` names a host's home with the clones
under `repos/`, for the cells that compare with the host's reading and with git.
`--unit-requests` gives each pull request's unit that budget of requests, and `--units-for-s` sets
the window of the units; either one forces cuts, and the run then also judges E2E-F7.

    E2E-F1 a real run's size and growth        E2E-F2 the oracle equals the host
    E2E-F3 the mode equals the host            E2E-F4 the manifests equal git
    E2E-F5 no process, no socket               E2E-F6 the rule covers the readers
    E2E-F7 a cut does not end the run
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from oracle.plans import iterations  # noqa: E402
from oracle.read import PATCH_LOG, Inputs, compute  # noqa: E402
from oracle.signals import Repo  # noqa: E402
from verify import api  # noqa: E402
from verify import record as record_module  # noqa: E402
from verify.cells import blob as git_blob  # noqa: E402
from verify.cells import qualified  # noqa: E402
from verify import fetch as fetch_module  # noqa: E402
from verify.fetch import CONTROL, LEDGER, SETTINGS, chosen, fetch  # noqa: E402
from verify.mode import read_facts  # noqa: E402
from verify.record import BYTES, REQUESTS, read  # noqa: E402
from verify.replay import Replay, manifest, rows  # noqa: E402

FLAG = "VADGR_E2E_FETCH"
DOCS = "MONTBRAIN/vadgr-docs"
TIME_OUT_S = 25 * 60
MEASURE_BYTES = 64 * 2**30       # a measuring run's byte cap, far above any real total
_PAGE = re.compile(r"(?P<list>.*[?&])per_page=100&page=(?P<page>[0-9]+)\Z")
# The lists of the growth table, by what their paths hold.
GROWTH = {"history": "/commits?sha=", "tags": "/tags?", "releases": "/releases?", "closed": "state=closed",
          "all": "state=all", "files": "/files?", "check runs": "/check-runs?"}
# The chosen blobs and MiB of each tree as the design measured them on 2026-12-08, for E2E-F6.
MEASURED = {"vadgr": [131, 1.89], "vadgr-computer-use": [326, 5.93], "vadgr-mobile": [176, 1.33],
            "vadgr-skill": [305, 2.83], "vadgr-docs": [43, 1.47], "the vadgr head measured": [221, 3.14]}


class Pacer:
    """Spends the token's core budget one request at a time and never lets it cross zero: when
    FLOOR are left it sleeps until the reset and `margin` seconds more. It reads the budget at the
    start, every RESYNC requests and at the floor; with no reader it never waits. Each pause is
    timed, so every time figure can leave it out."""

    FLOOR, RESYNC, TRIES = 100, 250, 3

    def __init__(self, budget=None, sleep=time.sleep, clock=time.time, margin: float = 5.0):
        self.budget, self.sleep, self.clock, self.margin = budget, sleep, clock, margin
        self.remaining: int | None = None
        self.reset = 0.0
        self.made, self.pauses, self.paused, self._since = 0, 0, 0.0, 0

    def _read(self) -> None:
        self.remaining, self.reset = self.budget()
        self._since = 0

    def before(self) -> None:
        if self.budget is not None:
            if self.remaining is None or self._since >= self.RESYNC or self.remaining <= self.FLOOR:
                self._read()
            for _ in range(self.TRIES):
                if self.remaining > self.FLOOR:
                    break
                began = time.monotonic()
                self.sleep(max(0.0, self.reset + self.margin - self.clock()))
                self.paused += time.monotonic() - began
                self.pauses += 1
                self._read()
            else:
                raise RuntimeError("the token's budget did not come back after its reset")
            self.remaining -= 1
            self._since += 1
        self.made += 1


class Paced:
    """An answers object whose every get waits for the pacer first."""

    def __init__(self, answers, pacer: Pacer):
        self.answers, self.pacer = answers, pacer

    def get(self, path: str):
        self.pacer.before()
        return self.answers.get(path)


def gh_budget() -> tuple[int, float]:
    """The token's remaining core requests and the time of their reset; this asks no core request."""
    out = subprocess.run(["gh", "api", "rate_limit", "--jq", ".resources.core.remaining, .resources.core.reset"],
                         check=True, capture_output=True, text=True).stdout.split()
    return int(out[0]), float(out[1])


STAND_IN_NAME, STAND_IN_EMAIL = "stand-in", "stand-in@example.invalid"
STAND_IN_MESSAGE = "the e2e driver's stand-in ledger"


def _tree(node: dict, prefix: str, listed: list) -> str:
    """The git tree id of a folder of files, as git computes it; its entries, subtrees first in
    path order, go to `listed` as GitHub's recursive listing gives them."""
    entries = []
    for name, value in node.items():
        if isinstance(value, dict):
            entries.append((name + "/", b"40000 " + name.encode() + b"\0", value, None))
        else:
            entries.append((name, b"100644 " + name.encode() + b"\0", None, value))
    data = b""
    for key, head, sub, blob in sorted(entries, key=lambda e: e[0].encode()):
        name = key.rstrip("/")
        if sub is not None:
            at = len(listed)
            listed.append(None)
            sha = _tree(sub, f"{prefix}{name}/", listed)
            listed[at] = {"path": prefix + name, "mode": "040000", "type": "tree", "sha": sha}
        else:
            sha = git_blob(blob)
            listed.append({"path": prefix + name, "mode": "100644", "type": "blob", "sha": sha, "size": len(blob)})
        data += head + bytes.fromhex(sha)
    return hashlib.sha1(b"tree %d\0" % len(data) + data).hexdigest()


def stand_in_ledger(docs: str, files: dict[str, bytes]) -> dict:
    """The answers of a ledger branch that holds those files and nothing else, by (path, media
    type): the ref, its commit, its recursive tree and each blob, under the ids git computes."""
    root: dict = {}
    for path, data in files.items():
        *folders, name = path.split("/")
        node = root
        for folder in folders:
            node = node.setdefault(folder, {})
        node[name] = data
    listed: list = []
    tree = _tree(root, "", listed)
    person = f"{STAND_IN_NAME} <{STAND_IN_EMAIL}> 0 +0000"
    text = f"tree {tree}\nauthor {person}\ncommitter {person}\n\n{STAND_IN_MESSAGE}\n".encode()
    commit = hashlib.sha1(b"commit %d\0" % len(text) + text).hexdigest()
    said = "the fixture's stand-in ledger"
    out = {(f"repos/{docs}/git/ref/heads/{LEDGER}", api.JSON):
           api.Answer(200, {"ref": f"refs/heads/{LEDGER}", "object": {"type": "commit", "sha": commit}}, said),
           (f"repos/{docs}/git/commits/{commit}", api.JSON):
           api.Answer(200, {"sha": commit, "tree": {"sha": tree}, "parents": [], "message": STAND_IN_MESSAGE}, said),
           (f"repos/{docs}/git/trees/{tree}?recursive=1", api.JSON):
           api.Answer(200, {"sha": tree, "truncated": False, "tree": listed}, said)}
    for data in files.values():
        out[(f"repos/{docs}/git/blobs/{git_blob(data)}", api.RAW)] = api.Answer(200, data, said)
    return out


class Overlay:
    """`verify.api.get` with the fixture's owner's files put into the control branch's tree listing
    and served by their blob ids; it counts every request, every body byte and every repeat. When
    the real ledger ref answers 404 and the fixture has a ledger, the ledger's ref, commit, tree and
    blobs are answered from it, and no other path."""

    def __init__(self, docs: str, files: dict[str, bytes], ledger: dict[str, bytes] | None = None,
                 pacer: Pacer | None = None, pull: dict | None = None):
        self.docs, self.files, self.pacer = docs, files, pacer or Pacer()
        self.by_blob = {git_blob(data): data for data in files.values()}
        self.control_commit = self.control_tree = None
        self.requests, self.bytes, self.seen = 0, 0, {}
        self.ledger = stand_in_ledger(docs, ledger) if ledger is not None else None
        self.ledger_on = False
        self.log: list[tuple[str, str, int, float, bool]] = []   # row, repository, bytes, seconds, a retry
        self._read_trees: set[str] = set()
        self._history = False
        self.unit: str | None = None                     # the unit being read, by its name
        self.units: dict[str, dict] = {}
        self.served: dict[str, tuple[str, list[int]]] = {}    # each unit's repository and numbers, kept out of the results
        self.named = (pull["repo"], int(pull["number"])) if pull else None
        self.machine = json.loads(files["hosts.json"])["machine_account"] if pull and "hosts.json" in files else None
        self.pull_author = False

    def _authored(self, row):
        """The named pull request's row with the synthetic machine account as its author; any
        other row as it is."""
        if isinstance(row, dict) and row.get("number") == self.named[1]:
            self.pull_author = True
            return {**row, "user": {**(row.get("user") or {}), "login": self.machine}}
        return row

    def row_of(self, path: str) -> str:
        """The row of the question table a request belongs to. A tree is row 5 when a commit read
        by row 4 named it, else row 21; a pull request's commits are row 11 inside a unit, row 18
        after the first history list outside one; a list of every repository is row 13 there. The
        commit of a pull request's head is row 4 by its path."""
        m = re.fullmatch(r"repos/([^/]+/[^/?]+)(.*)", path)
        if m is None:
            return "other"
        full, rest = m.groups()
        if rest == "":
            return "1 docs repository" if full == self.docs else "7 repository"
        if rest.startswith("/git/ref/heads/"):
            name = rest[len("/git/ref/heads/"):]
            return {CONTROL: "3 control ref", LEDGER: "9 ledger ref"}.get(
                name, "2 docs tip" if full == self.docs else "8 tip")
        later = self._history and self.unit is None
        rules = ((r"/git/commits/[0-9a-f]{40}", "4 commit"), (r"/git/blobs/[0-9a-f]{40}", "6 blob"),
                 (r"/pulls\?state=open&.*", "10 open pull requests"),
                 (r"/pulls\?state=closed&.*", "17 closed pull requests" if later else "13 closed pull requests of every repository"),
                 (r"/pulls\?state=all&.*", "25 all pull requests"),
                 (r"/pulls/[0-9]+/commits\?.*", "18 a merged pull's commits" if later else "11 a considered pull's commits"),
                 (r"/pulls/[0-9]+/files\?.*", "19 files"), (r"/pulls/[0-9]+/reviews\?.*", "26 reviews" if later else "27 a considered pull's reviews"),
                 (r"/codeowners/errors\?.*", "12 code owners"), (r"/rules/branches/.*", "13 rules"),
                 (r"/commits/[0-9a-f]{40}/check-runs\?.*", "13 check runs"), (r"/commits\?sha=.*", "14 history"),
                 (r"/commits/[0-9a-f]{40}/pulls", "20 pull requests of a commit"),
                 (r"/tags\?.*", "15 tags" if later else "13 tags of every repository"),
                 (r"/releases\?.*", "16 releases" if later else "13 releases of every repository"),
                 (r"/actions/runs/[0-9]+/attempts/1", "24 first attempt"), (r"/actions/runs\?branch=.*", "22 runs of a tag"),
                 (r"/actions/workflows/candidate\.yml/runs\?.*", "23 candidate runs"),
                 (r"/pulls/[0-9]+", "29 the tip's pull request"), (r"/actions/runs\?head_sha=.*", "30 runs on a head"),
                 (r"/actions/runs/[0-9]+/artifacts\?.*", "31 artifacts of a keyed run"))
        tree = re.fullmatch(r"/git/trees/([0-9a-f]{40})\?recursive=1", rest)
        if tree:
            return "5 tree of a read commit" if tree.group(1) in self._read_trees else "21 tree of a line commit"
        for pattern, label in rules:
            if re.fullmatch(pattern, rest):
                if label == "14 history":
                    self._history = True
                return label
        return "other"

    def open_unit(self, part: str, full: str, numbers: list[int]) -> None:
        """A unit starts: a base by its repository's name, a pull request by its order there."""
        repo = full.rpartition("/")[2]
        if part == "base":
            name = f"{repo} base"
        else:
            name = f"{repo} pull {sum(1 for n in self.units if n.startswith(repo + ' pull ')) + 1}"
        self.unit = name
        self.units[name] = {"requests": 0, "bytes": 0, "seconds": 0.0, "rows": {}, "cut": None}
        self.served[name] = (full, list(numbers))

    def _count_unit(self, row: str, size: int, seconds: float) -> None:
        one = self.units[self.unit]
        one["requests"] += 1
        one["bytes"] += size
        one["seconds"] += seconds
        by_row = one["rows"].setdefault(row, {"requests": 0, "bytes": 0})
        by_row["requests"] += 1
        by_row["bytes"] += size

    def cuts(self, record) -> None:
        """Each unit's limit from the record, when it stopped."""
        for name, (full, numbers) in self.served.items():
            got = record.unfetched.get((full, numbers[0])) if numbers else None
            part = "base" if name.endswith(" base") else "head"
            self.units[name]["cut"] = got[1] if got and got[0] == part else None
            self.units[name]["seconds"] = float(round(self.units[name]["seconds"], 2))

    def table(self) -> dict:
        """Requests, bytes, retries and seconds by row, and each row's bytes by repository name."""
        out: dict[str, dict] = {}
        for row, repo, size, seconds, retry in self.log:
            one = out.setdefault(row, {"requests": 0, "bytes": 0, "retries": 0, "seconds": 0.0, "by_repository": {}})
            one["requests"] += 1
            one["bytes"] += size
            one["retries"] += retry
            one["seconds"] += seconds
            one["by_repository"][repo] = one["by_repository"].get(repo, 0) + size
        for one in out.values():
            one["seconds"] = float(round(one["seconds"], 2))
        return dict(sorted(out.items(), key=lambda item: (int(item[0].split()[0]) if item[0][0].isdigit() else 99, item[0])))

    def largest(self, n: int = 10) -> list[list]:
        """The n largest answers, by row and size alone."""
        return [[row, size] for row, _, size, _, _ in sorted(self.log, key=lambda e: -e[2])[:n]]

    def stand_in_ids(self) -> tuple[str, str, list[str]]:
        """The stand-in ledger's commit, tree and blob ids."""
        ref = self.ledger[(f"repos/{self.docs}/git/ref/heads/{LEDGER}", api.JSON)].body["object"]["sha"]
        tree = self.ledger[(f"repos/{self.docs}/git/commits/{ref}", api.JSON)].body["tree"]["sha"]
        return ref, tree, [p.rpartition("/")[2] for p, accept in self.ledger if accept == api.RAW]

    def __call__(self, path: str, accept: str = api.JSON, most: int = api.MOST):
        ref = f"repos/{self.docs}/git/ref/heads/{LEDGER}"
        if self.ledger_on and path != ref and (path, accept) in self.ledger:
            return self.ledger[(path, accept)]
        blob = path.rpartition("/")[2]
        if path == f"repos/{self.docs}/git/blobs/{blob}" and blob in self.by_blob and accept == api.RAW:
            return api.Answer(200, self.by_blob[blob], "the fixture's file")
        self.pacer.before()
        self.requests += 1
        self.seen[path] = self.seen.get(path, 0) + 1
        row = self.row_of(path)
        began = time.monotonic()
        answer = api.get(path, accept, most)
        body = answer.body
        size = len(body) if isinstance(body, bytes) else 0 if body is None else len(
            json.dumps(body, separators=(",", ":"), ensure_ascii=True))
        self.bytes += size
        seconds = time.monotonic() - began
        self.log.append((row, path.split("/")[2], size, seconds, self.seen[path] > 1))
        if self.unit is not None:
            self._count_unit(row, size, seconds)
        if answer.status == 200 and row == "4 commit" and isinstance(body, dict) and isinstance(body.get("tree"), dict):
            self._read_trees.add(body["tree"].get("sha"))
        if (self.named and self.machine and answer.status == 200 and isinstance(body, list)
                and path.startswith(f"repos/{self.named[0]}/pulls?state=open&")):
            body = [self._authored(row) for row in body]
            answer = api.Answer(200, body, answer.said)
        if path == ref and answer.status == 404 and self.ledger is not None and accept == api.JSON:
            self.ledger_on = True
            return self.ledger[(ref, api.JSON)]
        if answer.status == 200 and path == f"repos/{self.docs}/git/ref/heads/{CONTROL}":
            self.control_commit = body["object"]["sha"]
        elif answer.status == 200 and path == f"repos/{self.docs}/git/commits/{self.control_commit}":
            self.control_tree = body["tree"]["sha"]
        elif answer.status == 200 and path == f"repos/{self.docs}/git/trees/{self.control_tree}?recursive=1":
            kept = [e for e in body["tree"] if e.get("path") not in self.files]
            body = {**body, "tree": kept + [{"path": p, "mode": "100644", "type": "blob", "sha": git_blob(d), "size": len(d)}
                                            for p, d in sorted(self.files.items())]}
            answer = api.Answer(200, body, answer.said)
        return answer


def owner_files(fixture: dict) -> dict[str, bytes]:
    out = {}
    for path, value in fixture.get("files", {}).items():
        out[path] = (value if isinstance(value, str) else json.dumps(value, indent=1) + "\n").encode("utf-8")
    return out


def figures(record, overlay: Overlay, docs: str) -> dict:
    """What the growth table's triggers read: the requests, the highest page of each list, the
    documents' tree and the largest records file."""
    highest: dict[str, int] = {}
    for row in record.rows:
        m = _PAGE.fullmatch(row.path)
        if m:
            name = next((n for n, key in GROWTH.items() if key in m["list"]), "other")
            highest[name] = max(highest.get(name, 0), int(m["page"]))
    tip = record.answer(f"repos/{docs}/git/ref/heads/{record.answer(f'repos/{docs}').body['default_branch']}").body["object"]["sha"]
    tree = record.answer(f"repos/{docs}/git/commits/{tip}") if any(r.path == f"repos/{docs}/git/commits/{tip}" for r in record.rows) else None
    listing = None
    if tree is not None:
        path = f"repos/{docs}/git/trees/{tree.body['tree']['sha']}?recursive=1"
        row = next(r for r in record.rows if r.path == path)
        listing = {"entries": len(record.answer(path).body["tree"]), "bytes": row.size}
    ledger = record.answer(f"repos/{docs}/git/ref/heads/{LEDGER}").body["object"]["sha"]
    files = manifest(record, docs, ledger)
    largest = max((len(f.data) for p, f in files.items() if p.endswith("/records.jsonl") and f.data is not None), default=0)
    return {"requests": overlay.requests, "repeated": sum(1 for n in overlay.seen.values() if n > 1),
            "bytes": overlay.bytes, "rows": len(record.rows), "highest_page": highest, "docs_tree": listing,
            "largest_records_jsonl": largest}


def _byte_order(row: str) -> bytes:
    return row.partition("\t")[2].encode("utf-8", "surrogateescape")


def compare_trees(record, home: Path, overlay: Overlay) -> dict:
    """Each tree of the record whose commit a clone under the home holds, against git ls-tree -r of
    that commit. A tree the overlay changed, the control commit's, is expected to be git's rows with
    exactly the overlay's entries replaced or added; any other is expected to be git's rows. Counts
    alone: the trees compared each way, the overlaid paths and the trees that differ each way."""
    out = {"plain": 0, "overlaid": 0, "overlaid_paths": 0, "differ": {"plain": 0, "overlaid": 0}}
    for row in record.rows:
        m = re.fullmatch(r"repos/([^/]+/([^/]+))/git/commits/([0-9a-f]{40})", row.path)
        clone = home / "repos" / m.group(2) if m else None
        if m is None or not clone.exists() or subprocess.run(
                ["git", "-C", str(clone), "cat-file", "-e", f"{m.group(3)}^{{commit}}"], capture_output=True).returncode:
            continue
        listed = subprocess.run(["git", "-C", str(clone), "ls-tree", "-r", "-z", m.group(3)], capture_output=True,
                                check=True).stdout.decode("utf-8", "surrogateescape")
        expected = [r for r in listed.split("\0") if r]
        kind = "plain"
        if m.group(1) == overlay.docs and m.group(3) == overlay.control_commit and overlay.files:
            kind = "overlaid"
            by_path = {r.partition("\t")[2]: r for r in expected}
            for path, data in overlay.files.items():
                by_path[path] = f"100644 blob {git_blob(data)}\t{path}"
            expected = sorted(by_path.values(), key=_byte_order)
            out["overlaid_paths"] += len(overlay.files)
        out[kind] += 1
        got = rows(record, m.group(1), m.group(3))
        if got != expected or qualified(got) != qualified(expected):
            out["differ"][kind] += 1
    return out


def considered_pulls(record, docs: str) -> list[tuple[str, int, str]]:
    """The open pull requests the fetch considered, in its order: the machine account's, case
    ignored, to the default branch; each as its repository, number and head."""
    control = record.answer(f"repos/{docs}/git/ref/heads/{CONTROL}").body["object"]["sha"]
    files = manifest(record, docs, control)
    machine = json.loads(files["hosts.json"].data)["machine_account"].casefold()
    settings = json.loads(files[SETTINGS].data)
    out = []
    for full in (docs, settings["skill"], *settings["products"]):
        base = record.answer(f"repos/{full}").body["default_branch"]
        page = 1
        while True:
            rows = record.answer(f"repos/{full}/pulls?state=open&base={base}&sort=created&direction=asc&per_page=100&page={page}").body
            out += [(full, r["number"], r["head"]["sha"]) for r in rows if isinstance(r, dict) and isinstance(r.get("user"), dict)
                    and str(r["user"].get("login", "")).casefold() == machine
                    and isinstance(r.get("base"), dict) and r["base"].get("ref") == base]
            if len(rows) < 100:
                break
            page += 1
    return out


def considered(record, docs: str) -> dict[str, int]:
    """How many open pull requests of each repository the fetch considered; counts alone."""
    control = record.answer(f"repos/{docs}/git/ref/heads/{CONTROL}").body["object"]["sha"]
    settings = json.loads(manifest(record, docs, control)[SETTINGS].data)
    pulls = considered_pulls(record, docs)
    return {full.rpartition("/")[2]: sum(1 for f, _, _ in pulls if f == full)
            for full in (docs, settings["skill"], *settings["products"])}


@contextlib.contextmanager
def counted_units(overlay: Overlay, unit_requests: int | None):
    """Each unit of the fetch opened and closed on the overlay; with `unit_requests`, each pull
    request's unit has that budget of requests, and a base keeps its own."""
    original = fetch_module._Job.read_unit

    def read_unit(job, part, full, numbers, body):
        overlay.open_unit(part, full, numbers)
        budget = record_module.UNIT_REQUESTS
        if unit_requests is not None and part == "head":
            record_module.UNIT_REQUESTS = unit_requests
        try:
            return original(job, part, full, numbers, body)
        finally:
            record_module.UNIT_REQUESTS = budget
            overlay.unit = None
    with mock.patch.object(fetch_module._Job, "read_unit", read_unit):
        yield


def unit_figures(record, overlay: Overlay) -> dict:
    """Each unit's requests, bytes, time and cut, every cut by repository, part and limit, and the
    figures of the two triggers of the units."""
    units = {name: {k: one[k] for k in ("requests", "bytes", "seconds", "cut")} for name, one in overlay.units.items()}
    cut = sorted([full.rpartition("/")[2], part, limit] for (full, _), (part, limit) in record.unfetched.items())
    return {"units": units, "unfetched": cut, "triggers": {
        "largest_unit_requests": max((u["requests"] for u in units.values()), default=0),
        "largest_unit_bytes": max((u["bytes"] for u in units.values()), default=0),
        "a_unit_past_half": any(u["requests"] > record_module.UNIT_REQUESTS // 2 or u["bytes"] > record_module.UNIT_BYTES // 2
                                for u in units.values()),
        "cut_by_time_or_run": any(limit in ("time", "run") for _, _, limit in cut)}}


class NoFacts:
    """Facts that say nothing: E2E-F6 asks which bytes the readers read, and no fact decides that."""

    def required(self, repo, branch):
        return []

    def ran(self, repo, sha):
        return set()

    def released(self, repo, version):
        return False

    def newest(self, repo):
        return None

    def merged(self, full, number):
        return False


def coverage(record, docs: str) -> dict:
    """For each base and each head a unit read whole, `check` and `compare` over the replayed
    manifests with files that note each read: the chosen blobs and MiB of the tree, the files read,
    those the rule did not choose, whether a reading met a file not fetched, and the chosen blobs of
    the tree no reader read, by count and bytes."""
    from tests.test_verify_chosen import watched
    from verify.closure import check
    from verify.compare import compare
    from verify.record import NotFetched
    control = record.answer(f"repos/{docs}/git/ref/heads/{CONTROL}").body["object"]["sha"]
    control_files = manifest(record, docs, control)
    constants = json.loads(control_files["constants.json"].data)
    owner = json.loads(control_files[SETTINGS].data)["owner"]
    names = {full: name for name, full in constants["repositories"].items()}
    pairs, seen = [], {}
    for full, number, head in considered_pulls(record, docs):
        repo = full.rpartition("/")[2]
        branch = record.answer(f"repos/{full}").body["default_branch"]
        tip = record.answer(f"repos/{full}/git/ref/heads/{branch}").body["object"]["sha"]
        cut = record.unfetched.get((full, number))
        if cut is not None and cut[0] == "base":
            continue
        if full not in seen:
            seen[full] = 0
            pairs.append((f"{repo} base", full, branch, tip, tip))
        seen[full] += 1
        if cut is None:
            pairs.append((f"{repo} pull {seen[full]}", full, branch, tip, head))
    trees = {}
    for label, full, branch, tip, head in pairs:
        name = names[full]
        errors = record.answer(f"repos/{full}/codeowners/errors?ref={tip}")
        errors = errors.body.get("errors") if errors.status == 200 and isinstance(errors.body, dict) else None
        reads = {"base": set(), "head": set()}
        base_files, head_files = manifest(record, full, tip), manifest(record, full, head)
        old, new = watched(base_files, reads["base"]), watched(head_files, reads["head"])
        missed = 0
        try:
            check(name, new, old, constants, owner, errors)
            compare(name, old, new, NoFacts(), branch, head, constants, owner, errors)
        except NotFetched:
            missed = 1
        picked = {p: f for p, f in head_files.items() if f.data is not None and chosen(name, p, f.mode, constants)}
        unread = [f for p, f in picked.items() if p not in reads["head"]]
        outside = [p for side, files in (("base", base_files), ("head", head_files)) for p in reads[side]
                   if not chosen(name, p, files[p].mode, constants)]
        trees[label] = {"chosen": len(picked), "mib": round(sum(len(f.data) for f in picked.values()) / 2**20, 2),
                        "reads": len(reads["base"] | reads["head"]), "outside": len(outside), "not_fetched": missed,
                        "unread": {"count": len(unread), "bytes": sum(len(f.data) for f in unread)}}
    return trees


def forced(record, overlay: Overlay, unit_requests: int | None, units_for_s: int | None, products: list) -> tuple[dict, bool]:
    """What E2E-F7 judges: every pull request's unit cut from its listing after its commit and tree
    with a small budget, or every unit cut by a window of 0; the record written and holding the
    oracle and the mode either way."""
    rows = {r.path for r in record.rows}
    oracle_and_mode = all(any(p.startswith(f"repos/{r.full}/commits?sha=") for p in rows) for r in products) and \
        any("pulls?state=all&" in p for p in rows)
    pull_units = {name: sorted(one["rows"]) for name, one in overlay.units.items() if not name.endswith(" base")}
    cut = sorted([full.rpartition("/")[2], part, limit] for (full, _), (part, limit) in record.unfetched.items())
    observed = {"record": True, "oracle_and_mode": oracle_and_mode, "unfetched": cut, "pull_units": pull_units}
    if units_for_s is not None:
        passed = len(cut) == len(considered_pulls(record, record.run["repository"])) > 0 and all(
            limit == "time" for _, _, limit in cut)
    else:
        passed = bool(pull_units) and all(set(rows_) <= {"4 commit", "5 tree of a read commit"}
                                          and overlay.units[n]["cut"] == "requests" for n, rows_ in pull_units.items())
    return observed, passed and oracle_and_mode


def gh_clone(full: str, dest: Path) -> None:
    """A clone with no checkout, through gh's own credential; nothing it prints is kept."""
    subprocess.run(["gh", "repo", "clone", full, str(dest), "--", "-q", "--no-checkout"], check=True, capture_output=True)


def products_of(record, docs: str) -> tuple[dict, list[Repo], str, str]:
    control = record.answer(f"repos/{docs}/git/ref/heads/{CONTROL}").body["object"]["sha"]
    settings = json.loads(manifest(record, docs, control)[SETTINGS].data)
    repos = []
    for full in settings["products"]:
        base = record.answer(f"repos/{full}").body["default_branch"]
        repos.append(Repo(full.rpartition("/")[2], full, f"refs/heads/{base}", "refs/tags/", base))
    tip = record.answer(f"repos/{docs}/git/ref/heads/{record.answer(f'repos/{docs}').body['default_branch']}").body["object"]["sha"]
    files = manifest(record, docs, tip)
    plans = json.loads(manifest(record, docs, control)["constants.json"].data)["plan"]["plans"]
    return settings, repos, files[plans].data.decode("utf-8"), files[PATCH_LOG].data.decode("utf-8")


def reading_of(reading) -> dict:
    return {"defects": [[d.key, d.weight, d.at] for d in reading.defects], "untimed": [list(u) for u in reading.untimed]}


def logins(files: dict[str, bytes]) -> list[str]:
    """The logins the fixture's owner's files name: the owner and the machine account."""
    found = []
    for path, key in (("authority/settings.json", "owner"), ("hosts.json", "machine_account")):
        if path in files:
            value = json.loads(files[path]).get(key)
            if isinstance(value, str) and value.strip():
                found.append(value)
    return found


def unnamed(text: str, names: list[str]) -> str:
    """The text with each of those logins replaced, case ignored."""
    for name in names:
        text = re.sub(re.escape(name), "<login>", text, flags=re.IGNORECASE)
    return text


def main(evidence: Path, fixture: dict, home: Path | None, measure: bool = False, build_home: bool = False,
         clone=None, host_api=None, pacer: Pacer | None = None, unit_requests: int | None = None,
         units_for_s: int | None = None) -> int:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool | None) -> None:
        cells.append({"cell": cell_id, "expected": expected, "observed": observed,
                      "result": "not run" if passed is None else "pass" if passed else "fail"})

    docs = fixture.get("docs", DOCS)
    files = owner_files(fixture)
    ledger = {p: t.encode("utf-8") for p, t in fixture["ledger"].items()} if "ledger" in fixture else None
    pacer = pacer or Pacer()
    overlay = Overlay(docs, files, ledger, pacer, fixture.get("pull"))
    work = Path(tempfile.mkdtemp(prefix="vadgr-e2e-fetch-"))
    started, paused, digest, counted = time.monotonic(), pacer.paused, None, None
    try:
        try:
            about = api.get(f"repos/{docs}")
            tip = api.get(f"repos/{docs}/git/ref/heads/{about.body['default_branch']}").body["object"]["sha"]
            env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": docs, "GITHUB_SHA": tip, "GITHUB_RUN_ID": "1"}
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store = work / "store"
            started, paused = time.monotonic(), pacer.paused
            lifted = mock.patch.object(record_module, "BYTES", MEASURE_BYTES) if measure else contextlib.nullcontext()
            window = (mock.patch.object(fetch_module, "UNITS_FOR_S", units_for_s) if units_for_s is not None
                      else contextlib.nullcontext())
            with lifted, window, counted_units(overlay, unit_requests):
                digest = fetch(env, store, now, get=overlay)
        except Exception as exc:     # a failed run still leaves its results, with no login in them
            cell("E2E-F1 a real run's size and growth", "a real run ends with a record",
                 {"reason": unnamed(f"{type(exc).__name__}: {exc}", logins(files)), "requests": overlay.requests,
                  "seconds": round(time.monotonic() - started - (pacer.paused - paused), 1),
                  "seconds_with_pauses": round(time.monotonic() - started, 1)}, False)
        if digest is not None:
            with_pauses = time.monotonic() - started
            elapsed = with_pauses - (pacer.paused - paused)
            record = read(store, digest)
            overlay.cuts(record)
            shown = figures(record, overlay, docs)
            cell("E2E-F1 a real run's size and growth",
                 "a real run ends with a record, under 5,000 requests, 500 MB of bodies and the 25 minute time-out, and "
                 "gives the figure of each growth trigger, each unit's requests, bytes and time, and each cut",
                 {"record_sha256": digest, "seconds": round(elapsed, 1), "seconds_with_pauses": round(with_pauses, 1),
                  **shown, **unit_figures(record, overlay)},
                 shown["requests"] <= REQUESTS and shown["bytes"] <= BYTES and elapsed < TIME_OUT_S)

            settings, products, plan, log = products_of(record, docs)
            order = iterations(plan)
            replayed = compute(Replay(record, products), Inputs(tuple(products), plan, log, now, None))
            facts = read_facts(Replay(record, products), settings["owner"], docs, settings["products"], order)
            counted = considered(record, docs)
            built = None
            if home is None and build_home:
                try:
                    for full in (docs, settings["skill"], *settings["products"]):
                        (clone or gh_clone)(full, work / "home" / "repos" / full.rpartition("/")[2])
                    home = work / "home"
                except (OSError, subprocess.CalledProcessError) as exc:
                    built = f"the home could not be built: {type(exc).__name__}"
            if home is None:
                cell("E2E-F2 the oracle equals the host", built or "needs --home", {}, None)
                cell("E2E-F4 the manifests equal git", built or "needs --home", {}, None)
            else:
                from commands.probes import run_tool
                from commands.protections import Api
                from supervisor.oracle_reading import HostAnswers
                from supervisor.oracle_reading import read as host_read
                host = host_read(home, settings, HostAnswers(home, Paced(host_api or Api(run_tool), pacer)), None, now)
                cell("E2E-F2 the oracle equals the host",
                     "compute over the replay equals the host's reading with no regression, defects and untimed tags alike",
                     {"replayed": len(replayed.defects), "host": len(host.defects)}, reading_of(replayed) == reading_of(host))
                trees = compare_trees(record, home, overlay)
                cell("E2E-F4 the manifests equal git",
                     "for each tree of the record whose commit a local clone holds, the rows equal git ls-tree -r, with the "
                     "overlay's own entries replaced or added in a tree the driver changed, and give the same qualified hash",
                     trees, trees["plain"] + trees["overlaid"] > 0 and not any(trees["differ"].values()))
            cell("E2E-F3 the mode equals the host", "read_facts over the replay equals read_facts over the API",
                 {"pulls": len(facts.pulls), "releases": len(facts.releases)},
                 facts == read_facts(Paced(api, pacer), settings["owner"], docs, settings["products"], order))

            child = subprocess.run([sys.executable, "-I", "-B", "-c", _CHILD, str(SKILL), str(store), digest, now,
                                    json.dumps([[p.name, p.full, p.head, p.tags, p.base] for p in products]),
                                    json.dumps([settings["owner"], docs, settings["products"]])],
                                   capture_output=True, text=True, cwd=str(work),
                                   env={"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {})
            got = json.loads(child.stdout) if child.returncode == 0 else {"stderr": child.stderr[-2000:]}
            cell("E2E-F5 no process, no socket",
                 "a child Python whose audit hook refuses every process and connection replays the record and gives the same "
                 "reading and the same mode facts",
                 {"exit": child.returncode, "hook_refuses": got.get("hook_refuses"), "host_modules": got.get("host_modules")},
                 child.returncode == 0 and got.get("reading") == reading_of(replayed) and got.get("pulls") == len(facts.pulls)
                 and got.get("hook_refuses") == {"subprocess.Popen": True, "socket.connect": True} and got.get("host_modules") == [])

            trees = coverage(record, docs)
            cell("E2E-F6 the rule covers the readers",
                 "for each base and head a unit read whole, check and compare over the replayed manifests read no file the "
                 "rule did not choose and meet no file not fetched; the chosen counts beside the measured ones, and "
                 "the chosen blobs no reader read",
                 {"trees": trees, "measured": MEASURED},
                 all(t["outside"] == 0 and t["not_fetched"] == 0 for t in trees.values()) if trees else None)
            if unit_requests is not None or units_for_s is not None:
                observed, passed = forced(record, overlay, unit_requests, units_for_s, products)
                cell("E2E-F7 a cut does not end the run",
                     "with a small unit budget each pull request is cut from its listing as head, requests after its commit "
                     "and tree; with a window of 0 every unit is cut as time; the record is written with the oracle and "
                     "the mode", observed, passed)
    finally:
        remove_tree(work)
        removed = not work.exists()
    stand_ins = {"owner_files": sorted(files), "ledger": overlay.ledger_on, "pull_author": overlay.pull_author}
    results = {"run": run_id, "measure": measure, "cells": cells, "stand_ins": stand_ins, "considered": counted,
               "rows": overlay.table(), "units": overlay.units, "largest": overlay.largest(),
               "pauses": {"count": pacer.pauses, "seconds": round(pacer.paused, 1)}, "removed": removed}
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if cells and all(c["result"] == "pass" for c in cells) and removed else 1


# The child of E2E-F5: its audit hook comes before every import, so nothing it loads can start a
# process or open a connection; it proves the hook refuses both, then replays the record.
_CHILD = '''import sys

REFUSED = {"subprocess.Popen", "_winapi.CreateProcess", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
           "os.forkpty", "os.startfile", "socket.connect"}


class Refused(Exception):
    pass


def hook(event, args):
    if event in REFUSED:
        raise Refused(event)


sys.addaudithook(hook)
sys.path.insert(0, sys.argv[1])
import json
import socket
import subprocess
from pathlib import Path

refuses = {}
try:
    subprocess.Popen([sys.executable, "-c", "pass"])
    refuses["subprocess.Popen"] = False
except Refused:
    refuses["subprocess.Popen"] = True
try:
    socket.create_connection(("127.0.0.1", 9), timeout=1)
    refuses["socket.connect"] = False
except Refused:
    refuses["socket.connect"] = True
except OSError:
    refuses["socket.connect"] = False

from oracle.plans import iterations
from oracle.read import PATCH_LOG, Inputs, compute
from oracle.signals import Repo
from verify.mode import read_facts
from verify.record import read
from verify.replay import Replay, manifest

record = read(Path(sys.argv[2]), sys.argv[3])
products = [Repo(*p) for p in json.loads(sys.argv[5])]
owner, docs, fulls = json.loads(sys.argv[6])
answer = lambda path: record.answer(path).body
control = answer(f"repos/{docs}/git/ref/heads/control")["object"]["sha"]
tip = answer(f"repos/{docs}/git/ref/heads/{answer(f'repos/{docs}')['default_branch']}")["object"]["sha"]
owner_files, files = manifest(record, docs, control), manifest(record, docs, tip)
plan = files[json.loads(owner_files["constants.json"].data)["plan"]["plans"]].data.decode("utf-8")
reading = compute(Replay(record, products), Inputs(tuple(products), plan, files[PATCH_LOG].data.decode("utf-8"), sys.argv[4], None))
facts = read_facts(Replay(record, products), owner, docs, fulls, iterations(plan))
host = sorted({name.split(".")[0] for name in sys.modules} & {"gates", "ledger", "commands", "supervisor"})
print(json.dumps({"hook_refuses": refuses, "host_modules": host, "pulls": len(facts.pulls),
                  "reading": {"defects": [[d.key, d.weight, d.at] for d in reading.defects],
                              "untimed": [list(u) for u in reading.untimed]}}))
'''


if __name__ == "__main__":
    if os.environ.get(FLAG) != "1" or not os.environ.get("GH_TOKEN"):
        print(f"skipped: set {FLAG}=1 and GH_TOKEN to run the live fetch")
        sys.exit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="the owner's files the control branch lacks")
    parser.add_argument("--home", type=Path, help="a host's home with the clones under repos/")
    parser.add_argument("--build-home", action="store_true", help="clone a home into the work folder, removed after")
    parser.add_argument("--measure", action="store_true", help="lift the byte cap; F1 is still judged by the real caps")
    parser.add_argument("--unit-requests", type=int, help="each pull request's unit budget of requests, to force a cut")
    parser.add_argument("--units-for-s", type=int, help="the window of the units in seconds, 0 to cut every unit")
    args = parser.parse_args()
    sys.exit(main(args.evidence, json.loads(args.fixture.read_bytes().decode("utf-8")), args.home, measure=args.measure,
                  build_home=args.build_home, pacer=Pacer(gh_budget), unit_requests=args.unit_requests,
                  units_for_s=args.units_for_s))
