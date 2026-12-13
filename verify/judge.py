"""The validate job of the review workflow: it judges the review job's answer over the manifest and
writes the verdict the post job posts. It holds no token and no credential, and it trusts neither
the review job nor the model.

    python -B -m verify.judge --store DIR --manifest SHA256 --answer FILE --sha SHA256 --out FILE
        prints verdict=<sha256 of FILE>; an empty --sha says that the review job gave no answer;
        exit 1 when the manifest cannot be read
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

from verify import review
from verify.review import CAUSES, Manifest, Outcome
from verify.verdict import dump

SCHEMA = 1


def answer(data: bytes, sha256: str, digest: str) -> tuple[str | None, str | None]:
    """(cause, output) of an answer file; the cause is none when it is not this manifest's answer."""
    try:
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError("another hash")
        doc = json.loads(data)
    except (ValueError, RecursionError):
        return "none", None
    if (type(doc) is not dict or set(doc) != {"schema", "manifest", "cause", "out"} or doc["schema"] != SCHEMA
            or doc["manifest"] != digest or not (
                (doc["cause"] is None and type(doc["out"]) is str) or (doc["cause"] in CAUSES and doc["out"] is None))):
        return "none", None
    return doc["cause"], doc["out"]


def cost(out: str | None) -> float | None:
    """What the tool says the call cost, also when its answer was no review."""
    try:
        usd = json.loads(out or "")["total_cost_usd"]
        return usd if type(usd) in (int, float) and math.isfinite(usd) and usd >= 0 else None
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None


def verdict_file(m: Manifest, outcome: Outcome, usd: float | None) -> bytes:
    """What the post job needs, the reasons for the assignee, and the cost for the hosts."""
    doc = {"schema": SCHEMA, "repositories": m.repositories, "repo": m.repo, "head": m.head, "cause": outcome.cause,
           "summary": dump(outcome.verdict), "reasons": [list(r) for r in outcome.reasons], "usd": usd}
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m verify.judge")
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--answer", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        m = review.read((args.store / args.manifest).read_bytes(), args.manifest)
    except (OSError, ValueError) as exc:
        print(f"the validate job failed: {exc}", file=sys.stderr)
        return 1
    try:
        cause, out = answer(args.answer.read_bytes(), args.sha, args.manifest)
    except OSError:
        cause, out = "none", None
    outcome = review.judge(m, args.manifest, cause, out)
    data = verdict_file(m, outcome, cost(out))
    args.out.write_bytes(data)
    print(f"{outcome.verdict.verdict}{f': {outcome.cause}' if outcome.cause else ''}", file=sys.stderr)
    print(f"verdict={hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
