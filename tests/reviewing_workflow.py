"""The check of the reviewing workflow's file. The file has one form, `CONTRACT`, with the owner's pins:
the check reads both with the enumerator's own reader and names each place where they differ, so a
comment is free and nothing else is. It also reads the file as the owner's gates do, as set one.

A test module, not set one: no job runs it. The offline tests, the live driver and a reviewer run
this one definition.

    python tests/reviewing_workflow.py --folder DIR     prints check(); exit 0, or 1 when it names anything
    python tests/reviewing_workflow.py --write FILE --pins FILE    writes the file, the pins being the
                                                                   constants' action_allow as JSON

DIR is a repository's root: the files read are DIR/.github/workflows/*.yml and *.yaml.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
if str(HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[1]))

from tests.verifying_workflow import EXPRESSIONS, LIVE, REPO  # noqa: E402
from verify.cells import blob  # noqa: E402
from verify.closure import ROOT, Allow, File, closure  # noqa: E402
from verify.workflow_yaml import Refused, load  # noqa: E402
from verify.workflows import Rules, fold, read  # noqa: E402

PATH = ".github/workflows/review.yml"
OWN = ("review", "review-post")          # the environments no other file may name
# What the file needs in the constants, beyond the live ones and those of verify.yml.
ENTRIES = {"script_tools": ["claude"], "script_env": ["ARTIFACT_SHA", "ANSWER_SHA", "CLAUDE_CODE_OAUTH_TOKEN"],
           "script_modules": ["verify.review_fetch", "verify.ask", "verify.judge", "verify.post"]}

_START = """      - uses: actions/checkout@actions/checkout@
        with:
          repository: MONTBRAIN/vadgr-skill
          ref: ${{ needs.fetch.outputs.skill }}
          persist-credentials: false
      - uses: actions/setup-python@actions/setup-python@
        with:
          python-version: "3.12"
"""


def _token(app: str) -> str:
    return f"""      - id: token
        uses: actions/create-github-app-token@actions/create-github-app-token@
        with:
          client-id: ${{{{ vars.{app}_APP_CLIENT_ID }}}}
          private-key: ${{{{ secrets.{app}_APP_KEY }}}}
          owner: MONTBRAIN
"""


def _download(name: str, to: str, when: str = "") -> str:
    head = f"      - if: {when}\n        uses:" if when else "      - uses:"
    return f"""{head} actions/download-artifact@actions/download-artifact@
        with:
          name: {name}
          path: ${{{{ runner.temp }}}}/{to}
"""


def _upload(name: str, path: str, days: int, when: str = "") -> str:
    head = f"      - if: {when}\n        uses:" if when else "      - uses:"
    return f"""{head} actions/upload-artifact@actions/upload-artifact@
        with:
          name: {name}
          path: ${{{{ runner.temp }}}}/{path}
          retention-days: {days}
          if-no-files-found: error
"""


CONTRACT = f"""name: review
on:
  schedule:
    - cron: "*/30 * * * *"
  workflow_dispatch:
permissions: {{}}
concurrency:
  group: review
  cancel-in-progress: false
jobs:
  fetch:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    environment: read
    outputs:
      manifest: ${{{{ steps.fetch.outputs.manifest }}}}
      skill: ${{{{ steps.fetch.outputs.skill }}}}
    steps:
{_START.replace("          ref: ${{ needs.fetch.outputs.skill }}" + chr(10), "")}{_token("READER")}      - id: fetch
        shell: bash
        env:
          GH_TOKEN: ${{{{ steps.token.outputs.token }}}}
        run: python -B -m verify.review_fetch --store "$RUNNER_TEMP/store" >> "$GITHUB_OUTPUT"
{_upload("review-input", "store", 1, "steps.fetch.outputs.manifest != ''")}  review:
    needs: fetch
    if: needs.fetch.outputs.manifest != ''
    runs-on: ubuntu-24.04
    timeout-minutes: 35
    environment: review
    outputs:
      answer: ${{{{ steps.review.outputs.answer }}}}
    steps:
{_START}{_download("review-input", "store")}      - id: review
        shell: bash
        timeout-minutes: 30
        env:
          ARTIFACT_SHA: ${{{{ needs.fetch.outputs.manifest }}}}
          CLAUDE_CODE_OAUTH_TOKEN: ${{{{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}}}
        run: python -B -m verify.ask --store "$RUNNER_TEMP/store" --manifest "$ARTIFACT_SHA" --out "$RUNNER_TEMP/answer.json" >> "$GITHUB_OUTPUT"
{_upload("answer", "answer.json", 1)}  validate:
    needs: [fetch, review]
    if: "!cancelled() && needs.fetch.outputs.manifest != ''"
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    outputs:
      verdict: ${{{{ steps.validate.outputs.verdict }}}}
    steps:
{_START}{_download("review-input", "store")}{_download("answer", "answer", "needs.review.outputs.answer != ''")}      - id: validate
        shell: bash
        env:
          ARTIFACT_SHA: ${{{{ needs.fetch.outputs.manifest }}}}
          ANSWER_SHA: ${{{{ needs.review.outputs.answer }}}}
        run: python -B -m verify.judge --store "$RUNNER_TEMP/store" --manifest "$ARTIFACT_SHA" --answer "$RUNNER_TEMP/answer/answer.json" --sha "$ANSWER_SHA" --out "$RUNNER_TEMP/verdict.json" >> "$GITHUB_OUTPUT"
{_upload("verdict", "verdict.json", 7)}  post:
    needs: [fetch, validate]
    if: "!cancelled() && needs.validate.outputs.verdict != ''"
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    environment: review-post
    steps:
{_START}{_download("verdict", "verdict")}{_token("REVIEW")}      - id: post
        shell: bash
        env:
          GH_TOKEN: ${{{{ steps.token.outputs.token }}}}
          ARTIFACT_SHA: ${{{{ needs.validate.outputs.verdict }}}}
        run: python -B -m verify.post --verdict "$RUNNER_TEMP/verdict/verdict.json" --sha "$ARTIFACT_SHA"
"""


def contract(pins: dict) -> str:
    """The file's text with each action at the commit the constants allow."""
    return re.sub(r"@(actions/[a-z-]+)@", lambda m: "@" + pins.get(m[1], "0" * 40), CONTRACT)


def _places(want, got, where: str = "") -> list:
    if isinstance(want, dict) and isinstance(got, dict):
        return [p for k in [*want, *(k for k in got if k not in want)]
                for p in (_places(want[k], got[k], f"{where}/{k}") if k in want and k in got
                          else [f"{where}/{k} is {'missing' if k in want else 'not of the contract'}"])]
    if isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        return [p for n, (w, g) in enumerate(zip(want, got)) for p in _places(w, g, f"{where}/{n}")]
    return [] if want == got and type(want) is type(got) else [f"{where} is {json.dumps(got)[:200]}"]


def _set_one(text: str, doc: dict, constants: dict) -> list:
    w = read(REPO, PATH, text, None, Rules.of(constants))
    data = text.encode("utf-8")
    found = closure({PATH: File("100644", data, blob(data))}, {PATH: ROOT}, {PATH: doc}, constants["python"], Allow.of(constants))
    return ([f"set-one: the enumerator reads the file as set {w.set}"] if w.set != 1 else []) \
        + [f"set-one: {r}" for r in w.refused] + [f"set-one: {path}: {why}" for path, why in found.refused]


def own_constants(pins: dict) -> dict:
    """The constants when none are given: the live script constants with this file's entries."""
    live = json.loads(LIVE.read_text(encoding="utf-8"))
    return {**live, "expression_allow": EXPRESSIONS, "action_allow": pins, "set_two_environments": [],
            "set_one_workflows": {REPO: [PATH]}, **{k: live.get(k, []) + v for k, v in ENTRIES.items()}}


def pins_of(text: str) -> dict:
    """The one commit the file names for each action, so a file with no constants checks itself."""
    out: dict = {}
    for name, pin in re.findall(r"uses: (actions/[a-z-]+)@([0-9a-f]{40})\b", text):
        out.setdefault(name, pin)
    return out


def _others(files: dict) -> list:
    out = []
    for path, text in sorted(files.items()):
        if path == PATH:
            continue
        try:
            jobs = load(text).get("jobs")
        except (Refused, RecursionError, MemoryError) as e:
            out.append(f"{path} cannot be read, so it may name an environment of the review: {e}")
            continue
        for j, job in (jobs if isinstance(jobs, dict) else {}).items():
            env = job.get("environment") if isinstance(job, dict) else None
            name = env.get("name") if isinstance(env, dict) else env
            if env is not None and (not isinstance(name, str) or fold(name).strip() in OWN or "${{" in name):
                out.append(f"{path} job {j} names the environment {json.dumps(name)}")
    return out


def check(files: dict, constants: dict | None = None) -> list:
    """Every workflow file of the repository, {path: text or bytes}: one line per problem, [] passes."""
    files = {path: data.decode("utf-8", "replace") if isinstance(data, bytes) else data for path, data in files.items()}
    others = _others(files)
    if PATH not in files:
        return [f"no {PATH}", *others]
    text = files[PATH]
    constants = own_constants(pins_of(text)) if constants is None else constants
    try:
        doc = load(text)
    except (Refused, RecursionError, MemoryError) as e:
        return [f"{PATH} cannot be read: {e}", *others]
    return _places(load(contract(constants["action_allow"])), doc) + _set_one(text, doc, constants) + others


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tests/reviewing_workflow.py")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--folder", type=Path, help="a repository's root")
    what.add_argument("--write", type=Path, help="write the file here")
    parser.add_argument("--pins", type=Path, help="the constants' action_allow, as JSON")
    args = parser.parse_args(argv)
    if args.write:
        if args.pins is None:
            parser.error("--write needs --pins")
        args.write.write_bytes(contract(json.loads(args.pins.read_text(encoding="utf-8"))).encode("utf-8"))
        return 0
    folder = args.folder / ".github" / "workflows"
    files = {f".github/workflows/{f.name}": f.read_bytes() for f in sorted(folder.iterdir())
             if f.is_file() and f.suffix in (".yml", ".yaml")} if folder.is_dir() else {}
    problems = check(files)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
