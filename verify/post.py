"""The post job of the review workflow: it posts one `review` check run, with the review app's token
as GH_TOKEN, from the verdict file the validate job wrote. It reads no repository content.

It posts on the run's first attempt only, so a re-run of an old job posts nothing. It does not ask
whether the documents' tip moved: the verifying job takes the check only over the two digests it
derives itself. The check shows fixed words, the model and the hashes, and never a reason.

    python -B -m verify.post --verdict FILE --sha SHA256
        exit 0: posted, or not the run's first attempt; exit 1: the hash, the file or GitHub refused
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Mapping

from verify.api import check_run, limit
from verify.guard import first_attempt
from verify.judge import SCHEMA
from verify.review import CAUSES
from verify.verdict import read

CHECK = re.compile(r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/check-runs")
_KEYS = {"schema", "repositories", "repo", "head", "cause", "summary", "reasons"}


def post(data: bytes, sha256: str, env: Mapping[str, str]) -> str:
    """The check's title once it is posted; ValueError for anything that is not this verdict or that
    GitHub did not take."""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("the verdict file does not have its hash")
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("the verdict file is not JSON") from None
    if type(doc) is not dict or set(doc) != _KEYS or doc["schema"] != SCHEMA:
        raise ValueError("a verdict file of another shape")
    verdict = read(doc["summary"]).verdict
    if doc["cause"] not in (CAUSES if verdict == "error" else (None,)):
        raise ValueError("a cause unlike its verdict")
    title = f"error: {doc['cause']}" if verdict == "error" else verdict
    limit((("POST", CHECK),))
    answer = check_run(lambda: first_attempt(env), doc["repositories"], doc["repo"], doc["head"],
                       "success" if verdict == "pass" else "failure", title, doc["summary"])
    if answer.status != 201:
        raise ValueError(f"the check was not posted: {answer.said}")
    return title


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.post")
    parser.add_argument("--verdict", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    env = {"GITHUB_RUN_ATTEMPT": os.environ.get("GITHUB_RUN_ATTEMPT", "")}
    if not first_attempt(env):
        print("nothing posted: not the run's first attempt", file=sys.stderr)
        return 0
    try:
        print(f"posted: {post(args.verdict.read_bytes(), args.sha, env)}")
    except (OSError, ValueError) as exc:
        print(f"the post job failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
