"""python -m tests.shard K/N: runs shard K of N of the suite, so a slow runner can run it as N jobs.

The discovered modules go to the shards in turn, so every module is in exactly one shard and the
slow modules, which sit together by name, spread over them. 1/1 is the whole suite. A shard that
finds no test fails, so a wrong folder or an N larger than the suite cannot pass."""
import re
import sys
import unittest


def shard_of(text: str) -> tuple[int, int]:
    found = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", text)
    if not found or int(found.group(1)) > int(found.group(2)):
        raise SystemExit(f"shard: {text!r} is not K/N with 1 <= K <= N")
    return int(found.group(1)), int(found.group(2))


def part(suite: unittest.TestSuite, k: int, n: int) -> unittest.TestSuite:
    """The modules that hold a test, in turn; a package's own empty suite takes no turn."""
    modules = [module for module in suite if module.countTestCases()]
    return unittest.TestSuite(module for i, module in enumerate(modules) if i % n == k - 1)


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
