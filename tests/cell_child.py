"""Start a child that keeps touching a file, then wait: the timeout test proves
that ending this process also ends the child."""

import subprocess
import sys
import time

if len(sys.argv) > 2:
    while True:
        with open(sys.argv[1], "a", encoding="utf-8") as fh:
            fh.write("x")
        time.sleep(0.05)

subprocess.Popen([sys.executable, __file__, sys.argv[1], "child"])
print("1 passed", flush=True)
time.sleep(120)
