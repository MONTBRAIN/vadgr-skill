"""python -m tests.shard K/N: runs shard K of N of the suite, so a slow runner can run it as N jobs.

Every module is in exactly one shard. The modules go to the shards by their time, the slowest first,
each to the shard that has the least so far, so no shard ends far after the others: CI gives every
job of one system the same time limit. tests/shard_times.json holds each module's time, in seconds,
run alone with `python -m unittest <module>` on Windows; a module that it does not name weighs the
median of those it names. With equal weights the modules go in turn. 1/1 is the whole suite. A
shard that finds no test fails, so a wrong folder or an N larger than the suite cannot pass."""
import json
import re
import statistics
import sys
import unittest
from pathlib import Path

TIMES = Path(__file__).resolve().with_name("shard_times.json")


def shard_of(text: str) -> tuple[int, int]:
    found = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", text)
    if not found or int(found.group(1)) > int(found.group(2)):
        raise SystemExit(f"shard: {text!r} is not K/N with 1 <= K <= N")
    return int(found.group(1)), int(found.group(2))


def times() -> dict[str, float]:
    return json.loads(TIMES.read_text(encoding="utf-8"))


def _module(suite: unittest.TestSuite) -> str:
    """The name of a discovered module: that of its first test's class, or "" for one with none."""
    for test in _tests(suite):
        return type(test).__module__
    return ""


def _tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _tests(item)
        else:
            yield item


def _shards(names: list[str], n: int, weights: dict[str, float]) -> list[int]:
    """The shard of each module: the slowest first, each to the shard with the least so far."""
    middle = statistics.median(weights.values()) if weights else 1
    weight = [weights.get(name, middle) for name in names]
    loads, shard = [0.0] * n, [0] * len(names)
    for i in sorted(range(len(names)), key=lambda i: (-weight[i], i)):
        shard[i] = loads.index(min(loads))
        loads[shard[i]] += weight[i]
    return shard


def part(suite: unittest.TestSuite, k: int, n: int, weights: dict[str, float] | None = None) -> unittest.TestSuite:
    modules = list(suite)
    shard = _shards([_module(m) for m in modules], n, times() if weights is None else weights)
    return unittest.TestSuite(m for i, m in enumerate(modules) if shard[i] == k - 1)


def run(k: int, n: int, start: str = "tests", top: str = ".", stream=sys.stderr) -> int:
    suite = part(unittest.TestLoader().discover(start, top_level_dir=top), k, n)
    if suite.countTestCases() == 0:
        stream.write(f"shard {k}/{n}: no test found\n")
        return 1
    return 0 if unittest.TextTestRunner(stream=stream).run(suite).wasSuccessful() else 1


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        raise SystemExit("usage: python -m tests.shard K/N")
    return run(*shard_of(argv[1]))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
