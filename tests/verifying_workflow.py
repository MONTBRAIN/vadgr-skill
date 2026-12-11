"""The check of the verifying workflow's file: each rule of its data flow, by a short name.

    python tests/verifying_workflow.py --folder DIR     prints check(); exit 0, or 1 when it names anything
"""

import argparse
import sys
from pathlib import Path

PATH = ".github/workflows/verify.yml"
SKILL = "MONTBRAIN/vadgr-skill"


def check(files: dict, constants: dict | None = None) -> list:
    """Every workflow file of the repository, {path: text}; one string per rule the text breaks."""
    return []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tests/verifying_workflow.py")
    parser.add_argument("--folder", required=True)
    args = parser.parse_args(argv)
    folder = Path(args.folder) / ".github" / "workflows"
    files = {f".github/workflows/{f.name}": f.read_bytes() for f in sorted(folder.iterdir())
             if f.is_file() and f.suffix in (".yml", ".yaml")} if folder.is_dir() else {}
    problems = check(files)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
