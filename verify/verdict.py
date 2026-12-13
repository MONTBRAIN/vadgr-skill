"""The summary of the review check: one canonical JSON object, written by the review and read by
compute, so both read the same schema the same way.

    {"diff": <64 hex>, "evidence": <64 hex>, "manifest": <64 hex>, "model": <text>,
     "on": [] | ["diff"] | ["evidence"] | ["diff", "evidence"], "schema": 2,
     "verdict": "pass" | "fail" | "error"}

`on` says which digest a fail is keyed to, and is empty for any other verdict. `model` is a Fable
model, or "none" for an error: a pass or a fail always names who reviewed.

The keys are sorted, the separators are `,` and `:`, and the text is ASCII. Any other text, even
the same object written another way, is refused, so one verdict has one summary."""

from __future__ import annotations

import json
import re
from typing import NamedTuple

SCHEMA = 2
VERDICTS = ("pass", "fail", "error")
ON = ("diff", "evidence")
NONE = "none"
MODEL = re.compile(r"claude-fable-[a-z0-9-]+")
_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")


class Verdict(NamedTuple):
    verdict: str     # pass, fail or error; the check's conclusion is success exactly for pass
    model: str       # the model that reviewed
    diff: str        # the diff digest it reviewed
    evidence: str    # the evidence digest it reviewed
    manifest: str    # the digest of what it was given; compute does not compare it
    on: tuple = ()   # which digest a fail is keyed to, in the order of ON


def _check(v: Verdict) -> None:
    if type(v.verdict) is not str or v.verdict not in VERDICTS:
        raise ValueError("the verdict is not pass, fail or error")
    if type(v.model) is not str or not (MODEL.fullmatch(v.model) or (v.model == NONE and v.verdict == "error")):
        raise ValueError("the model is not a Fable model, or none for an error")
    if type(v.on) is not tuple or v.on != tuple(on for on in ON if on in v.on) or bool(v.on) != (v.verdict == "fail"):
        raise ValueError("what a fail is on is not one or both digests in their order, or no fail names one")
    for name in ("diff", "evidence", "manifest"):
        value = getattr(v, name)
        if type(value) is not str or not _DIGEST.match(value):
            raise ValueError(f"the {name} digest is not 64 lower-case hexadecimal characters")


def dump(v: Verdict) -> str:
    """The summary of that verdict, in its one canonical form."""
    _check(v)
    return json.dumps({"diff": v.diff, "evidence": v.evidence, "manifest": v.manifest, "model": v.model,
                       "on": list(v.on), "schema": SCHEMA, "verdict": v.verdict}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def read(summary: object) -> Verdict:
    """The verdict of a summary; ValueError when the summary is not exactly the schema."""
    if type(summary) is not str:
        raise ValueError("the summary is not text")
    try:
        obj = json.loads(summary)
    except (ValueError, RecursionError):
        raise ValueError("the summary is not JSON") from None
    if type(obj) is not dict:
        raise ValueError("the summary is not an object")
    v = Verdict(obj.get("verdict"), obj.get("model"), obj.get("diff"), obj.get("evidence"), obj.get("manifest"),
                tuple(obj["on"]) if type(obj.get("on")) is list else None)
    # dump writes each key once, schema 2 and nothing else: a summary with another key, another
    # schema or another form is not what it writes.
    if dump(v) != summary:
        raise ValueError("the summary is not exactly the schema in its canonical form")
    return v
