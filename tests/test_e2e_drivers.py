"""No suite runs the live drivers, so a name that one of them takes from another file can go with nobody
noticing before the next live run."""

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ImportTests(unittest.TestCase):
    def test_every_live_driver_imports(self):
        names = sorted(f"tests.{p.stem}" for p in (ROOT / "tests").glob("e2e_*.py"))
        self.assertGreater(len(names), 20)
        code = ("import importlib, sys\nfor name in sys.argv[1:]:\n    try:\n        importlib.import_module(name)\n"
                "    except Exception as exc:\n        print(f'{name}: {type(exc).__name__}: {exc}')\n")
        done = subprocess.run([sys.executable, "-B", "-c", code, *names], cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)


if __name__ == "__main__":
    unittest.main()
