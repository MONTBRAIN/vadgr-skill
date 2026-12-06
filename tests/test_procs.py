import subprocess
import sys
import unittest

from tests import support  # noqa: F401  puts the skill on the path

from commands.procs import Tree


class EndTests(unittest.TestCase):
    def test_end_never_raises_for_a_process_that_will_not_end(self):
        # On POSIX a sudo child cannot be killed by its user; end is called
        # from a finally, where a raise would crash setup.
        tree = Tree([sys.executable, "-c", "import time; time.sleep(30)"])
        real = tree.process.wait

        def stuck(timeout=None):
            raise subprocess.TimeoutExpired("stuck", timeout)

        tree.process.wait = stuck
        try:
            tree.end()
        finally:
            tree.process.wait = real
            tree.process.kill()
            tree.process.wait(timeout=30)


if __name__ == "__main__":
    unittest.main()
