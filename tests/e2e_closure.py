"""Live e2e of the closure of set one: the real trees of the three product repositories, the
documents and this repository, read only with the host's own `gh` through the trees and blobs APIs.
Each cell has a reference of its own: a search of every path of the tree in every executable text,
Python's own finder over the tree written to a folder, git's own pattern engine, and the command
over a real manifest. Nothing is written on GitHub; the trees are in a folder the driver removes.

    python tests/e2e_closure.py --evidence <dir> [--cache <dir>] [--skill-at <commit>]

`--cache` keeps the fetched files by their git object id, which names their content, so a later run
reads them again without asking GitHub. `--skill-at` reads this repository's tree at a commit of this
checkout, through git, in place of its default branch on GitHub: a branch not yet pushed or merged
is checked that way.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.machinery
import json
import modulefinder
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
SKILL = HERE.parents[1]
sys.path.insert(0, str(SKILL))

from commands.clones import remove_tree  # noqa: E402
from tests.pair_world import head  # noqa: E402
from verify.closure import PLACES, Allow, File, closure, covered, lines, roots  # noqa: E402
from verify.closure import _SHADOWS  # noqa: E402
from verify.owners import Owners, matches  # noqa: E402
from verify.workflow_yaml import Refused, load  # noqa: E402
from verify.workflows import Rules, tree  # noqa: E402

REPOS = ["MONTBRAIN/vadgr", "MONTBRAIN/vadgr-computer-use", "MONTBRAIN/vadgr-mobile", "MONTBRAIN/vadgr-docs",
         "MONTBRAIN/vadgr-skill"]
WHOLE = {"vadgr", "vadgr-computer-use", "vadgr-mobile", "vadgr-skill"}    # the documents: too many files
FOLDER = ".github/workflows/"
EXPRESSIONS = ["github.repository", "github.run_id", "github.run_attempt", "runner.temp", "runner.os"]
ACTIONS = ["actions/checkout", "actions/setup-python", "actions/upload-artifact", "actions/download-artifact",
           "actions/create-github-app-token"]
CODE = {"vadgr-skill": ["verify/", "oracle/"]}
PIN = "3.12"
LOGIN = "owner"
_SCRIPT = re.compile(r"""[^\s'"();|&<>=,{}`]+\.(?:py|sh|bash|zsh|ps1|psm1|psd1|js|mjs|cjs|ts|bat|cmd|dart|rb|pl)\b""", re.I)

# Every path of a tree that appears in a real set one file's executable text and is neither in the
# closure nor refused: a file the job reads as data, each with why it is data.
DATA: dict[str, dict[str, str]] = {
    "vadgr": {"packaging/release-trusted-root.jsonl": "the trust root a candidate step reads as input"},
    "vadgr-computer-use": {
        "requirements/windows-broker-build.txt": "the pinned requirements `pip install -r` installs, a build input",
        "pyproject.toml": "the project file `pip install .` builds from, the build residual",
    },
    "vadgr-mobile": {"CHANGELOG.md": "the release notes the release step reads"},
}

# The driver's code owners fixture: forms where git and GitHub agree, so git's engine is a reference.
# `/supervisor/oracle_reading.py` is the host's half of the oracle, the owner's though no set one job
# runs it, so no closure reaches it. E2E-CL3 still asks that every fixture line match a path: until the
# file is on the default branch, that holds only with `--skill-at` at a commit that has it.
PATTERNS = ("/verify/", "oracle/", "/.github/", "/CODEOWNERS", "/docs/CODEOWNERS", "scripts/candidate/", "**/tests",
            "/packaging/**", "/lib/**/widgets", "extension", "/scripts/signing", "README.md", "/.github/*/secret-scan.yml",
            "/supervisor/oracle_reading.py")
# The files the skill repository's own secret-scan.yml runs, outside the folders its code owners give.
SCAN_WORKFLOW = ".github/workflows/secret-scan.yml"
OWNERS_FIXTURE = "".join(f"{p} @{LOGIN}\n" for p in PATTERNS)


class Lazy(dict):
    """A tree whose files are fetched when the closure first reads one."""

    def __init__(self, entries: dict, fetch):
        super().__init__(entries)
        self._fetch = fetch

    def __getitem__(self, path):
        value = dict.__getitem__(self, path)
        if isinstance(value, tuple):
            value = File(value[0], self._fetch(value[1]))
            dict.__setitem__(self, path, value)
        return value


def main(evidence: Path, cache: Path | None = None, skill_at: str | None = None) -> int:
    commit, dirty = head()
    run_id = "closure-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = evidence / run_id
    out.mkdir(parents=True)
    cells: list[dict] = []

    def cell(cell_id: str, expected: str, observed: dict, passed: bool) -> None:
        cells.append({"id": cell_id, "expected": expected, "observed": observed, "result": "pass" if passed else "fail"})
        print(f"{cell_id}: {'pass' if passed else 'FAIL'} {datetime.now():%H:%M:%S}", flush=True)

    work = Path(tempfile.mkdtemp(prefix="vadgr-closure-"))
    blobs = cache or work / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    removed = False

    def gh(path: str):
        r = subprocess.run(["gh", "api", path], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=600, env=env, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"gh api {path}: {r.stderr}")
        return json.loads(r.stdout)

    def local(rev: str) -> tuple[str, dict, object]:
        """This repository's tree at a commit of this checkout, read through git."""
        def run(*a: str, data: bytes | None = None) -> bytes:
            r = subprocess.run(["git", "-C", str(SKILL), *a], capture_output=True, input=data, timeout=600)
            if r.returncode != 0:
                raise RuntimeError(f"git {a}: {r.stderr.decode(errors='replace')}")
            return r.stdout
        sha = run("rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()
        entries = {}
        for row in filter(None, run("ls-tree", "-r", "-z", sha).split(b"\0")):
            meta, _, path = row.partition(b"\t")
            mode, kind, obj = meta.decode().split()
            if kind in ("blob", "commit"):
                entries[path.decode("utf-8")] = (mode, obj)
        return sha, entries, lambda obj: run("cat-file", "blob", obj)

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

    try:
        pins = {a: gh(f"repos/{a}/commits/HEAD")["sha"] for a in ACTIONS}
        constants = {"expression_allow": EXPRESSIONS, "action_allow": pins, "set_two_environments": [],
                     "set_one_workflows": {f.split("/")[1]: [f"{FOLDER}secret-scan.yml"] for f in REPOS},
                     "set_one_code": CODE, "python": PIN,
                     # Empty, as the real repositories have them: the script rule then allows no tool.
                     "script_tools": [], "script_modules": [], "script_expressions": [], "script_env": []}
        rules = Rules.of(constants)
        tips, trees, results = {}, {}, {}
        for full in REPOS:
            repo = full.split("/")[1]
            if repo == "vadgr-skill" and skill_at:
                sha, entries, fetch = local(skill_at)
                tips[repo] = {"branch": f"this checkout at {skill_at}", "commit": sha, "files": len(entries)}
            else:
                branch = gh(f"repos/{full}")["default_branch"]
                sha = gh(f"repos/{full}/commits/{branch}")["sha"]
                listing = gh(f"repos/{full}/git/trees/{sha}?recursive=1")
                if listing.get("truncated"):
                    raise RuntimeError(f"{full}: the tree listing is truncated")
                entries = {e["path"]: (e["mode"], e["sha"]) for e in listing["tree"] if e["type"] in ("blob", "commit")}
                tips[repo] = {"branch": branch, "commit": sha, "files": len(entries)}
                fetch = fetcher(full)
            if repo in WHOLE:
                with ThreadPoolExecutor(8) as pool:
                    list(pool.map(fetch, [s for m, s in entries.values() if m != "160000"]))
            trees[repo] = Lazy(entries, fetch)

        for repo, files in trees.items():
            texts = {p: files[p].data for p in files if p.startswith(FOLDER) and p.endswith((".yml", ".yaml"))}
            workflows = tree(repo, texts, texts, rules)
            docs = {}
            for w in workflows:
                if w.set == 1:
                    try:
                        docs[w.path] = load(texts[w.path].decode("utf-8"))
                    except (Refused, UnicodeDecodeError):
                        pass
            found_roots, root_refusals = roots(files, workflows, CODE.get(repo, []))
            found = closure(files, found_roots, docs, PIN, Allow.of(constants))
            results[repo] = {"workflows": workflows, "docs": docs, "roots": found_roots, "root_refusals": root_refusals,
                             "found": found}

        # CL1: each appearance of a path in a set one file's executable text is listed, refused, on a
        # location whose refusal covers it, or data.
        searched = {}
        for repo, r in results.items():
            files, found = trees[repo], r["found"]
            refused_paths = {p for p, _ in found.refused}
            misses, scripts, script_misses, data_used, by_location = [], set(), [], [], 0
            for path, doc in r["docs"].items():
                said = [why for p, why in found.refused if p == path]
                for text, at, line, step, default in _located(doc):
                    whole = _covered(said, at, step, line, text, default)

                    for word in _SCRIPT.findall(text):
                        scripts.add(word)
                        norm = word.replace("\\", "/").removeprefix("./")
                        if norm not in found.files and norm not in refused_paths and not whole:
                            script_misses.append(f"{path}: {at}{word}")
                    for p in files:
                        if not _appears(p, text):
                            continue
                        if p in found.files or p in refused_paths:
                            continue
                        if whole:
                            by_location += 1
                            continue
                        if p in DATA.get(repo, {}):
                            data_used.append(p)
                            continue
                        misses.append(f"{path}: {at}{p}")
            set_one = sorted(w.path for w in r["workflows"] if w.set == 1)
            searched[repo] = {"set_one_files": sorted(r["docs"]), "set_one_loaded": sorted(r["docs"]) == set_one,
                              "scripts": len(scripts), "closure": len(found.files),
                              "refused": len(found.refused), "covered_by_location": by_location,
                              "misses": misses, "script_misses": script_misses, "data": sorted(set(data_used))}
        cell("E2E-CL1 the scripts of the real set one files",
             "each appearance of a tree path in a real set one file's executable text, compared without case, is listed, "
             "refused, on a line the script rule refuses as a whole or a refused shell value or script, known by the job, "
             "the step and the line its refusal names, or named in the data table above; each word that looks like a "
             "script is covered the same way",
             {"tips": tips, "repos": searched, "data_table": DATA},
             all(not s["misses"] and not s["script_misses"] and s["set_one_loaded"] for s in searched.values())
             and sum(s["scripts"] for s in searched.values()) >= 33)

        # CL2: each closure Python file's imports, by Python's own finder over the tree on disk.
        disk = {}
        for repo in WHOLE:
            root = work / "trees" / repo
            for p in trees[repo]:
                f = trees[repo][p]
                if f.mode in ("120000", "160000"):
                    continue
                (root / p).parent.mkdir(parents=True, exist_ok=True)
                (root / p).write_bytes(f.data)
            disk[repo] = root
        importlib.invalidate_caches()
        compared = {}
        for repo in sorted(WHOLE):
            found = results[repo]["found"]
            places = _places(found, results[repo]["roots"], results[repo]["docs"])
            for path in sorted(found.files):
                if not path.endswith(".py") or path not in places:
                    continue
                verdict = _imports(disk[repo], trees[repo], found, path, places[path])
                compared[f"{repo}/{path}"] = verdict
        cell("E2E-CL2 the imports",
             "per Python file listed: the imports read from its bytecode, located by Python's path finder with that file's "
             "import path, match the files the walk led to from it, unless the walk refused that name",
             {"files": compared},
             len(compared) > 0 and any(v.get("edges") for v in compared.values()) and all(v["same"] for v in compared.values()))

        # CL3: the code owners matcher against git's engine where the two agree, and the real trees with no file.
        repo_git = work / "owners"
        subprocess.run(["git", "init", "-q", str(repo_git)], check=True, env=env)
        fixture = Owners.read({".github/CODEOWNERS": OWNERS_FIXTURE.encode("utf-8")})
        checked, differ, real, used = 0, [], {}, set()
        for repo, r in results.items():
            listed = sorted(set(r["found"].files) | {w.path for w in r["workflows"] if w.set == 1} | set(PLACES))
            every = [p for p in trees[repo] if repo in WHOLE or p.startswith(".github/")]
            paths = sorted(set(listed) | set(every))
            ours = {p: next((ln.number for ln in reversed(fixture.lines) if matches(ln.pattern, p)), None) for p in paths}
            git = _git_lines(repo_git, PATTERNS, paths, env)
            for p in paths:
                checked += 1
                used.add(ours[p])
                if ours[p] != git.get(p):
                    differ.append({"repo": repo, "path": p, "ours": ours[p], "git": git.get(p)})
            paths = listed
            none_file = Owners.read({p: trees[repo][p].data for p in PLACES if p in trees[repo]})
            refusals = covered(paths, none_file, None, LOGIN, "base") + covered(paths, none_file, None, LOGIN, "head")
            real[repo] = {"has_file": none_file.path, "paths": len(paths),
                          "all_refused_on_both_sides": all((p, f"not the owner's on the {s}") in refusals
                                                           for p in paths for s in ("base", "head"))}
        cell("E2E-CL3 the code owners",
             "git's check-ignore picks the same fixture line as the matcher for every path of the trees, each fixture line "
             "matching some path; and as "
             "no real tree has a code owners file yet, both sides refuse each set one file",
             {"fixture": OWNERS_FIXTURE.splitlines(), "checked": checked, "differ": differ, "real": real,
              "lines_unused": sorted(ln.number for ln in fixture.lines if ln.number not in used)},
             checked > 0 and not differ and all(ln.number in used for ln in fixture.lines)
             and all(v["has_file"] is None and v["all_refused_on_both_sides"] for v in real.values()))

        # CL4: the skill repository's own set one code.
        r = results["vadgr-skill"]
        files, found = trees["vadgr-skill"], r["found"]
        under = sorted(p for p in files if p.startswith(("verify/", "oracle/")))
        outside = sorted(p for p in found.files if not p.startswith(("verify/", "oracle/", ".github/")))
        refused_under = sorted({p for p, why in found.refused if p.startswith(("verify/", "oracle/"))})
        cell("E2E-CL4 the skill repository's own set one code",
             "verify/ and oracle/ as roots: all their files are listed, the closure refuses none of them, lists no file "
             "outside verify/, oracle/ and .github/, and its only refusals are lines of the repository's secret-scan.yml "
             "refused as whole lines, so the scan scripts those lines run are not reached",
             {"tree": tips["vadgr-skill"], "under": len(under), "listed_under": sum(p in found.files for p in under),
              "outside": outside, "refused_under": refused_under, "closure_refusals": found.refused},
             _cl4_passes(under, list(found.files), outside, refused_under, found.refused))

        # CL5: the command over each repository's manifest prints the library's lines.
        commands = {}
        store = work / "store"
        store.mkdir()
        (work / "constants.json").write_text(json.dumps(constants), encoding="utf-8")
        (work / "errors.json").write_text("null", encoding="utf-8")
        for repo, files in trees.items():
            keep = [p for p in files if repo in WHOLE or p.startswith(".github/") or p in PLACES]
            sub = {p: files[p] for p in keep}
            manifest = {}
            for p, f in sub.items():
                digest = hashlib.sha256(f.data).hexdigest()
                (store / digest).write_bytes(f.data)
                manifest[p] = {"mode": f.mode, "sha256": digest}
            (work / f"{repo}.json").write_text(json.dumps(manifest), encoding="utf-8")
            texts = {p: f.data for p, f in sub.items() if p.startswith(FOLDER) and p.endswith((".yml", ".yaml"))}
            wfs = tree(repo, texts, texts, rules)
            docs = {}
            for w in wfs:
                if w.set == 1:
                    try:
                        docs[w.path] = load(texts[w.path].decode("utf-8"))
                    except (Refused, UnicodeDecodeError):
                        pass
            rts, rrefused = roots(sub, wfs, CODE.get(repo, []))
            lib = closure(sub, rts, docs, PIN, Allow.of(constants))
            paths = [*lib.files, *(w.path for w in wfs if w.set == 1)]
            own = Owners.read({p: f.data for p, f in sub.items() if p in PLACES})
            refusals = rrefused + covered(paths, own, None, LOGIN, "base") + covered(paths, own, None, LOGIN, "head")
            expected = lines(lib, refusals)
            run = subprocess.run([sys.executable, "-B", "-m", "verify.closure", "--repo", repo, "--manifest",
                                  str(work / f"{repo}.json"), "--store", str(store), "--base-manifest", str(work / f"{repo}.json"),
                                  "--constants", str(work / "constants.json"), "--login", LOGIN,
                                  "--base-errors", str(work / "errors.json")], cwd=SKILL, capture_output=True, timeout=600)
            printed = run.stdout.decode("utf-8").splitlines()
            commands[repo] = {"files": len(sub), "exit": run.returncode, "exit_expected": 1 if (lib.refused or refusals) else 0,
                              "lines": len(printed), "same": printed == expected}
        cell("E2E-CL5 the command on a real tree",
             "given each tree's manifest, the command prints what the library prints, with exit 1 when there is a refusal",
             commands, all(c["same"] and c["exit"] == c["exit_expected"] for c in commands.values()))

        # CL6: every name the standard library imports is a standard name, a shadow of the rule, or __main__.
        library = Path(sysconfig.get_paths()["stdlib"])
        names, unreadable, scanned = set(), [], 0
        for f in sorted(library.rglob("*.py")):
            rel = f.relative_to(library).as_posix()
            if rel.startswith(("site-packages/", "test/")):
                continue
            try:
                code = compile(f.read_bytes(), str(f), "exec")
            except (SyntaxError, ValueError):
                unreadable.append(rel)
                continue
            scanned += 1
            names |= _names(code)
        allowed = set(sys.stdlib_module_names) | _SHADOWS | {"__main__"}
        outside_names = sorted(n for n in names if n and n not in allowed)
        cell("E2E-CL6 the names the standard library imports",
             "the modules imported anywhere in this interpreter's own library, outside site-packages/ and test/, are all "
             "standard names, names the walk treats as shadows, or __main__",
             {"python": sys.version.split()[0], "files": scanned, "names": len(names), "outside": outside_names,
              "unreadable": unreadable},
             sys.version_info[:2] == tuple(int(x) for x in PIN.split(".")) and scanned > 500 and not outside_names)
    finally:
        remove_tree(work)
        removed = not work.exists()
    results_out = {"run": run_id, "skill_head": commit, "dirty": dirty, "cells": cells, "removed": removed}
    (out / "results.json").write_text(json.dumps(results_out, indent=2) + "\n", encoding="utf-8")
    print(f"{run_id} {'removed' if removed else 'NOT removed'}")
    return 0 if len(cells) == 6 and all(c["result"] == "pass" for c in cells) and removed else 1


def _git_blob(data: bytes) -> str:
    """The git object id of a file's bytes, which a cached file must still have."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _appears(path: str, text: str) -> bool:
    """Whether a path of the tree appears in a text as a word, with case ignored and `\\` read as `/`."""
    return bool(re.search(r"(?<![\w./-])(?:\./)?" + re.escape(path) + r"(?![\w./-])", text.replace("\\", "/"), re.I))


# The scan step's refusals E2E-CL4 expects: its env keys, and each line that does not fit with the
# form the grammar stops at.
_SCAN_STEP = "job scan: step 2: "
_SCAN_ENV = ("EVENT", "BASE", "BEFORE", "HEAD_SHA", "DEFAULT")
_SCAN_LINES = {1: "(", 9: "(", 2: "[", 5: "[", 8: "[", 6: "$(", 11: "${ARGS[@]}", 12: "${ARGS[@]}"}


def _cl4_passes(under: list, listed: list, outside: list, refused_under: list, refusals: list) -> bool:
    """E2E-CL4: every file under the owned folders listed and none refused, no file reached outside
    them and `.github/`, and as the refusals exactly the scan step's env keys and lines, each once."""
    if not (set(under) <= set(listed) and not outside and not refused_under):
        return False
    if any(path != SCAN_WORKFLOW for path, _ in refusals):
        return False
    env = sorted(f"{_SCAN_STEP}env {k}: a name script_env does not name, dynamic" for k in _SCAN_ENV)
    whys = [why for _, why in refusals]
    lines = sorted(n for why in whys for n, form in _SCAN_LINES.items()
                   if why.startswith(f"{_SCAN_STEP}line {n}: {form}") and why.endswith("unresolved"))
    return (len(whys) == len(env) + len(_SCAN_LINES) and sorted(w for w in whys if w in env) == env
            and lines == sorted(_SCAN_LINES))


_A_LINE = re.compile(r"line \d+: ")
# The refusals of a step that leave its text unread: of its shell, of its runner's shell, of its working folder.
_UNREAD = re.compile(r"(?:shell |a run step with no shell|working-directory )")


def _covered(said: list, at: str, step: str, line: bool, text: str, default: str | None = None) -> bool:
    """Whether a refusal of the workflow covers the text at `at`, which is a line of the step `step` when
    `line`: the line refused as a whole, its one command refused as a runner or a change of folder, or
    the step refused so that its text is never read, its default shell among it. `default`: where the
    default shell the step runs under is named, "" when the step names its own, None when not known,
    so that the job's and the workflow's both count. A shell value or a script is covered by its own
    refusal."""
    here = [w for w in said if w.startswith(at)]
    if not line:
        return bool(here)
    one = not re.search(r"[;|&]", text)
    if any(w.endswith("unresolved") or (one and ("runs repository files" in w or "changes the folder" in w))
           for w in here):
        return True
    job = step[:step.index("step ")]
    defaults = [f"{job}defaults.run.shell ", "defaults.run.shell "] if default is None else [default] * bool(default)
    return any((w.startswith(step) and not _A_LINE.match(w[len(step):]) and _UNREAD.match(w[len(step):]))
               or any(w.startswith(d) for d in defaults) for w in said)


def _located(doc: dict):
    """Every executable text of a workflow with where a refusal of it names it, whether it is a line
    of a step's `run` text, the step it belongs to, and for a line where the default shell it runs
    under is named: each line of `run`, a step's `shell` and `with.script`, and the default shells."""
    if not isinstance(doc, dict):
        return
    top = ((doc.get("defaults") or {}).get("run") or {}) if isinstance(doc.get("defaults"), dict) else {}
    if isinstance(top.get("shell"), str):
        yield top["shell"], "defaults.run.shell", False, "defaults.run.shell", ""
    for jid, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        mine = ((job.get("defaults") or {}).get("run") or {}) if isinstance(job.get("defaults"), dict) else {}
        if isinstance(mine.get("shell"), str):
            yield mine["shell"], f"job {jid}: defaults.run.shell", False, f"job {jid}: defaults.run.shell", ""
        held = f"job {jid}: defaults.run.shell " if "shell" in mine else "defaults.run.shell " if "shell" in top else ""
        for number, s in enumerate(job.get("steps") or [], start=1):
            if not isinstance(s, dict):
                continue
            at = f"job {jid}: step {number}: "
            if isinstance(s.get("run"), str):
                for k, line in enumerate(s["run"].replace("\r\n", "\n").split("\n"), start=1):
                    yield line, f"{at}line {k}: ", True, at, "" if "shell" in s else held
            if isinstance(s.get("shell"), str):
                yield s["shell"], f"{at}shell", False, at, ""
            if isinstance(s.get("with"), dict) and isinstance(s["with"].get("script"), str):
                yield s["with"]["script"], f"{at}with.script", False, at, ""


def _places(found, found_roots: dict, docs: dict) -> dict:
    """The import path each Python file of the closure was read with: a root by set_one_code reads
    from the root alone, a script a workflow runs by path from its own folder and the root, and a
    file it imports with the path of the file that led to it."""
    places: dict[str, tuple] = {}
    for p in found_roots:
        if p.endswith(".py"):
            places[p] = ("",)
    for p, via in sorted(found.files.items()):
        if via in docs and p.endswith(".py"):
            folder = os.path.dirname(p)
            places[p] = (folder, "") if folder else ("",)
    changed = True
    while changed:
        changed = False
        for src, targets in found.edges.items():
            if src not in places:
                continue
            for t in targets:
                if t.endswith(".py") and t not in places:
                    places[t] = places[src]
                    changed = True
    return places


def _names(code) -> set:
    """The top-level module names a compiled file imports, nested code objects included."""
    finder = modulefinder.ModuleFinder()
    out = set()
    stack = [code]
    while stack:
        c = stack.pop()
        for what, args in finder.scan_opcodes(c):
            if what == "absolute_import":
                out.add(args[1].split(".")[0])
        stack += [k for k in c.co_consts if hasattr(k, "co_code")]
    return out


def _imports(root: Path, files, found, path: str, places: tuple) -> dict:
    finder = modulefinder.ModuleFinder()
    try:
        code = compile(files[path].data, path, "exec")
    except (SyntaxError, ValueError):
        return {"same": any(p == path for p, _ in found.refused), "note": "does not compile"}
    refused = {why.split(":", 1)[0] for p, why in found.refused if p == path}
    dirs = [str(root / p) if p else str(root) for p in places]
    expected, skipped = set(), set()
    stack = [code]
    while stack:
        c = stack.pop()
        for what, args in finder.scan_opcodes(c):
            if what == "absolute_import":
                fromlist, name = args
                level = 0
            elif what == "relative_import":
                level, fromlist, name = args
            else:
                continue
            label = name or ""
            if level:
                folder = os.path.dirname(path)
                for _ in range(level - 1):
                    folder = os.path.dirname(folder)
                search = [str(root / folder) if folder else str(root)]
                parts = name.split(".") if name else []
            else:
                search = dirs
                parts = name.split(".")
            if name in refused or (parts and parts[0] in refused):
                skipped.add(name)
                continue
            spec = None
            for n, part in enumerate(parts):
                spec = importlib.machinery.PathFinder.find_spec(part, search)
                if spec is None:
                    break
                if spec.origin and spec.origin not in ("namespace", "built-in"):
                    expected.add(Path(spec.origin).resolve().relative_to(root.resolve()).as_posix())
                search = list(spec.submodule_search_locations or [])
            if level and not parts:
                search = search
            for item in fromlist or ():
                if item == "*" or not search:
                    continue
                sub = importlib.machinery.PathFinder.find_spec(item, search)
                if sub is not None and sub.origin and sub.origin not in ("namespace", "built-in"):
                    if item in refused:
                        skipped.add(item)
                        continue
                    expected.add(Path(sub.origin).resolve().relative_to(root.resolve()).as_posix())
        stack += [k for k in c.co_consts if hasattr(k, "co_code")]
    edges = set(found.edges.get(path, []))
    return {"same": edges == expected, "edges": sorted(edges), "finder": sorted(expected), "skipped": sorted(skipped)}


def _git_lines(repo: Path, patterns: tuple, paths: list, env: dict) -> dict:
    """The last fixture line git's engine matches for each path, asking it about one pattern at a
    time: with every pattern in one file git stops at a folder an earlier line excludes, which code
    owners do not, since there the last matching line wins for each file."""
    out: dict = {p: None for p in paths}
    for number, pattern in enumerate(patterns, start=1):
        (repo / ".gitignore").write_text(pattern + "\n", encoding="utf-8")
        r = subprocess.run(["git", "-C", str(repo), "-c", "core.ignorecase=false", "check-ignore", "--no-index", "--stdin",
                            "-z"], input="\0".join(paths) + "\0", capture_output=True, text=True, env=env)
        if r.returncode not in (0, 1):
            raise RuntimeError(f"git check-ignore: {r.stderr}")
        for path in r.stdout.split("\0"):
            if path:
                out[path] = number
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--skill-at", help="read this repository's tree at a commit of this checkout")
    args = parser.parse_args()
    sys.exit(main(args.evidence, args.cache, args.skill_at))
