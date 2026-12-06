import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
PACKAGES = ("commands", "ledger", "supervisor", "effects", "owner", "revival", "gates", "obligations", "fleet", "phone", "oracle", "verify")


class ModuleTests(unittest.TestCase):
    def test_each_module_can_be_the_first_one_that_a_process_imports(self):
        names = [f"{p}.{f.stem}" for p in PACKAGES for f in sorted((SKILL / p).glob("*.py"))]
        self.assertGreater(len(names), 50)

        def alone(name: str) -> str:
            r = subprocess.run([sys.executable, "-B", "-c", f"import {name}"], cwd=SKILL, capture_output=True, text=True, timeout=60)
            return "" if r.returncode == 0 else f"{name}: {r.stderr.strip().splitlines()[-1]}"

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual([said for said in pool.map(alone, names) if said], [])


if __name__ == "__main__":
    unittest.main()
